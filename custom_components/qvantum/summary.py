"""Opt-in summary export: facts about the plant and the identified rules.

The payload is built by **whitelist**: every field is picked explicitly and
coerced to a number, a boolean or a short string from a fixed set. Nothing is
copied from the values payload as free text, so an entity id, a friendly name or
a coordinate cannot leak by accident — a test asserts exactly that.

What goes in (the rule questions the pool can answer):

* device metadata: manufacturer, model, firmware version;
* the loop configuration: ``sensor_mode``, ``room_comp_factor``, curve type,
  heating offset, tap-water start/stop, the pump's own supply limits;
* the climate the installation has been observed in: the outdoor span and the
  number of heating hours;
* the identified parameters: room gain grouped as ``configured`` / ``applied`` /
  ``fitted`` (the applied one may simply be the pump's factor, so the fitted
  slope is what checks the identity, and it carries ``valid``/``notes`` plus its
  evidence), the heat-loss coefficient, the time constant, the thermal mass and
  the solar model;
* the derived verdicts, once they exist (snap/sag, cycling, DHW standing loss);
* the curve counters (reverts, trim updates, days the warm or cold end was
  clamped or extrapolated) with the date they were reset at.

What never goes in: entity ids or names, coordinates, energy totals, schedules,
sensor identities, or any raw hourly series. See ``docs`` and the README section
for the published field list.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    REVERT_REASONS,
    SENSOR_MODE_HTTP_BT2,
    SENSOR_MODE_HTTP_EXT_ROOM_SENSOR,
    TRANSPORT_CLOUD,
    VERSION,
    SensorMode,
)
from .coordinator import transport_kind
from .efficiency import SCOP_DELTA_KEYS
from .heating_curve import measured_age_hours
from .numeric import finite
from .plant_analytics import HEALTH_COMPONENT_KEYS, eu_label
from .statistics import (
    INDOOR_METRIC_KEYS,
    async_statistics_during_period,
    resolve_statistic_entity_ids,
)
from .ventilation import device_capabilities

#: Where the summary can be downloaded while logged in. The browser session
#: carries the auth, so no token travels in the URL.
SUMMARY_URL = "/api/qvantum/summary"

#: The download's filename.
SUMMARY_FILENAME = "qvantum_summary.json"

#: Characters allowed in the few strings that travel. Device metadata and our own
#: enum-ish values only: nothing is ever copied from the values payload as text
#: (that path is numbers only), so a friendly name or an entity id cannot travel
#: this way — the whitelist is hygiene, the enumerated sources are the guarantee.
_ALLOWED_CHARS = set(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ._-+/()"
)

#: Entity-id domains: a string shaped like one is refused even though the
#: whitelisted sources should never produce it.
_ENTITY_PREFIXES = (
    "sensor.",
    "binary_sensor.",
    "climate.",
    "switch.",
    "number.",
    "select.",
    "light.",
    "fan.",
    "water_heater.",
)

#: Bump when a field is added, removed or changes meaning: the pool groups by it.
#: Only a version a *release* has carried needs superseding — an unreleased number
#: has no rows to protect, so further changes on `main` edit it in place.
#: 6: dhw_standing_loss is a normalized coefficient quoted at a fixed
#: tank-to-ambient difference (and the identified tank volume), not the raw
#: daily figure at whatever tank temperature the window saw.
#: 7: days_clamped counts days with a *clamped* knot only; a warm end pinned
#: on the pump's floor is structural (nothing the baseline can answer) and no
#: longer counts, so the figure means "days with something to act on".
#: 8: adds the wind column of the day balance (`daily_wind_w_per_ms`,
#: `daily_wind_t_stat`, `daily_wind_hours`, `daily_wind_valid`) and the applied
#: term (`wind_c`). The fields are new, so v7 rows stay valid for their own
#: fields — but the pool key must not mix a schema where "no wind term" was not
#: expressible with one where it is.
#: 9: adds `daily_wind_evidence_days`, the number of days the cold+windy hours
#: are spread over. The hours gate alone could not be read from a row, so a
#: window refused for having 200 h on four days looked identical to one with no
#: evidence at all.
#: 10: carries the *evidence* behind the two readiness questions instead of only
#: their outcome — the day-block model's `t`/R²/`valid`/`notes` (which gate bit),
#: the readiness `blocker` and window, the signed median (an offset and noise
#: around zero share a median absolute value), and the room error over the same
#: window. v9 could report that a model was invalid but not why, so "is the gate
#: too strict or is it the season?" was unanswerable from the pool.
#: The readiness figures are also **null while the curve is active**
#: (`blocker: active`): the gate compares the baseline against a target that is
#: then our own table, so the value was the trims and never meant what the field
#: name said. A v10 row taken before this line existed carries a number there,
#: which is why the meaning change belongs in the version comment.
#: 11: adds `scop_total_90d`, the same SCOP over the 90-day window. The health
#: grade is built from the 30-day figure while its scorer's range is documented
#: as a *seasonal* one, so the pool needs both windows side by side to tell a
#: shoulder-season 30-day figure from a genuinely poor installation. The number
#: already existed as an attribute on the SCOP sensor; the export is what makes
#: it poolable. Also adds `counters.revert_reasons`: `reverts` says how often the
#: curve was kicked out, the per-code counts say whether it was a transport
#: failure, a pump that rejected the write, a table we computed wrong or a user
#: switching control off — four different answers to the same number. From v36
#: `reverts` counts kick-outs only; a manual switch-off is still counted under
#: `revert_reasons.switched_off` but not in the total.
#: 12: fills `plant.sensor_mode` on cloud installations. Cloud/HTTP reports the
#: indoor source as a name ("bt2", "ext_room_sensor") while Modbus reports holding
#: 9 as an integer, and every plant setting is coerced through a numeric check —
#: so the name was dropped and the field read null on all 31 cloud rows in the
#: pool while the other seven arrived as numbers. The export maps the two names
#: to `SensorMode`'s integers; an unrecognised name still exports null.
#: 13: two changes to what a row can be weighed with. `device.firmware` becomes
#: the **display** component only: the device registry holds `display/cc/inv`
#: when the cloud wrote it and the display version alone when the Modbus probe
#: did, because cc/inv exist only in the cloud metadata — the same build was
#: therefore listed twice in the pool. And `fitted` gains `scop_coverage_days`
#: and `building_coverage_days`, the observed days behind the SCOP and the
#: heat-loss fit: without them a SCOP over seven scattered days reads exactly
#: like one over thirty, which is what an installation that only runs while its
#: owner tests produces.
#: 14: `curve.trim_max_abs_c` and `curve.trim_cap_days`. The trims were not in
#: the export at all, so the pool could not see that one of them was sitting on
#: `TRIM_MAX_C` — `counters.trim_updates` says how often the table changed, never
#: that the integrator had run out of room. The age is a **duration**, not the
#: date `trim_cap_since` carries in the diagnostics: the counters block is counts
#: only, and a date would leave the installation.
#: 15: `counters` on a cloud row. The block was documented as Modbus-only because
#: the curve was, and now that the curve runs on an elevated cloud account a
#: cloud row carries reverts, trim updates and the days a knot was clamped. A
#: consumer that learned "counters is always zero on cloud" is the reader this
#: version exists for; nothing about the block's shape changed.
#: 18: `fitted.eta_s_percent` / `fitted.eu_class` and their `_90d` twins — the
#: measured SCOP expressed in the EU energy label's unit (`ηs = SCOP / 2.5 · 100`,
#: Regulation 811/2013), so a row can be compared with the class the product was
#: declared with. Additive, and deliberately separate from
#: `efficiency_health_grade`: that letter is a composite scored on our own
#: 2.0-5.0 range, this one is the regulated scale, and the same installation can
#: read D there and A+ here.
#: 17: `fitted.scop_coverage_days_90d`, the observed days behind the 90-day SCOP.
#: The long figure has been exported since v11 without one, so a 90-day SCOP over
#: nine observed days read exactly like one over ninety — the mistake
#: `scop_coverage_days` already prevents for the 30-day window. Additive: no
#: existing field changes meaning, and the health grade still reads the 30-day
#: figure.
#: 16: two changes. `plant.max_heating_supply` stops being null on a cloud row —
#: the pump's supply limits are not in the curated `/settings` list, so the
#: client reads `min_supply`/`max_supply` from the internal `/values` endpoint
#: and aliases them. A consumer that learned "the supply limits are null on
#: cloud" is the reader this version exists for, the same shape as v15's
#: `counters`. And `fitted.dhw_standing_episodes`/`dhw_standing_hours`: the
#: coefficient is a blend with no window of its own, so a fresh installation and
#: a mature one carried the same figure — the pool could compare the number but
#: not weigh it. `thermal_episodes` already does this for the building fit.
#: 19: `curve.load_power_mean_w`, `curve.load_power_mean_electrical_w` and
#: `curve.load_power_coverage_hours` — both sides of the adaptive curve's load
#: term plus the coverage behind them. The term refuses a thermal mean below 1.5×
#: the compressor's input (no running heat pump sits there), so the pair is what
#: lets the pool answer the question one installation cannot: is the counter's
#: under-reading the author's pump, or the fleet's? Without it, `load_c: 0` reads
#: identically on a healthy counter and on a biased one. Additive; no existing
#: field changes meaning.
#: v19 also carries `plant.fan_speed_2` and `plant.fanspeedselector`. They joined
#: **without a bump** because no release had carried 19 yet — the rule is "edit an
#: unshipped version in place, bump a shipped one", not "bump on every commit".
#: `fan_speed_2` is the register the firmware actually uses as its base in
#: `normal` mode (measured 2026-11-24: 65 -> 75 changed `fanrpm` by exactly
#: 15.4 %), and the mode is what says whether that number was in force. Together
#: they let the pool weight a SCOP against the ventilation a pump really runs at.
#: v19 also carries `curve.air_delta_mean_k`: the evaporator's air-side drop over
#: the load window, which with the two power means gives the air-side contribution
#: `(P_thermal − P_elec) / P_elec` per installation — no assumed flow needed.
#: 20: `curve.room_gain.fitted.age_hours` — how old the active-hour measurement
#: is, as a **duration** and not the epoch the diagnostics carry (the export never
#: contains a timestamp finer than a date; the precedent is `trim_cap_days`). It
#: exists because the pool's identity check weighs a fresh *configured* factor
#: against a *measured* slope, and that slope survives failed refits on purpose:
#: before this field a five-day-old 4.62 was indistinguishable from a fresh one.
#: Present in both branches (`null` on the Auto window). Additive.
#: v20 also carries `curve.writable` and `curve.ready_issue_declined`: whether
#: this transport may write the pump at all, and whether the user answered "not
#: now" on the readiness invitation. `ready: true` in shadow was readable but
#: not interpretable — the issue is only raised where the curve *can* write
#: (`_async_ready_issue` returns early without write access, because the switch
#: would be unavailable), so one boolean cannot tell "never asked" from "asked
#: and declined" from "asked and waiting". Measured 2026-11-26: two
#: installations had sat ready in shadow for one to two weeks and the export
#: could not say which of the three they were. Additive; both are policy, not
#: measurement, so nothing about the installation leaves with them.
#: v20 also carries `fitted.scop_heating_kwh` / `scop_dhw_kwh` /
#: `scop_compressor_kwh` / `scop_additional_kwh` — the four counter deltas
#: `scop_total` divides — and the three component scores behind
#: `efficiency_health_grade`. Both exist so a row can answer *why* its figure is
#: what it is: a SCOP of 1.13 beside a 17.8 % element share pins the compressor
#: at 1.16, and a letter can only be re-scored at another weight when its
#: components travel with it. And `curve.daily_solar_a_w_per_k_4col` /
#: `daily_solar_b_m2_4col`: the four-column pair for a window whose three-column
#: aperture was refused on sign or size. The wind fit runs only after that gate,
#: so without the pair a negative `b` can never be examined — 3 of the pool's 10
#: mature windows fitted -0.22, -5.25 and -8.47 m² on 2026-11-27. Reported, never
#: applied: `daily_solar_valid` stays false. Additive; no existing field changes
#: meaning.
#: v20 also gains `curve.blocker` = `user_defined`, with the readiness figures
#: **null** in that regime: `plant.curve_type_heating` is 1 (User defined) while
#: the curve is not writing, so `cal_heat_temp` follows a table the integration
#: did not author — chosen in the app, the panel or a cloud profile, or left there
#: when control was switched off. The deviation is then
#: `our baseline − somebody else's table`, which is not a quality signal about the
#: baseline; measured on the pool 2026-11-27, three installations sat in the
#: regime (two of them never active at all) and all three failed the median gate
#: — 3.20, 1.89 and 19.26 °C — where one of them had passed at 1.27 °C on its own
#: Auto curve seven days earlier. The null is also what keeps the readiness
#: invitation away: it writes our table, so it must never be raised from a
#: comparison against the user's own. v20 shipped in 2026.11.14; the earlier,
#: withdrawn build that also carried 20 never uploaded a row, so the fields above
#: could join it in place instead of starting a new generation.
#: 21: `curve.room_integral_c`, the room-error integral's contribution to the
#: shared adjustment (always `<= 0`, `0` in shadow). It is the one term that
#: reads the house's **outcome**; the rest read weather, power and the pump.
#: Measured 2026-11-27 on a live install: room 21.1 °C against a 20.3 °C target
#: with the pump's own proportional term at about −2.4 K — a standing offset no
#: existing term could remove, because the indoor cap only forbids raising and
#: the trims learn the pump's *supply*, not the room. The field exists so the
#: pool can answer how large an offset the proportional loop leaves on other
#: installations, and whether the integral converges (a value pinned at its
#: bound (−3 K) is an over-gained integrator, not a warm house). Additive.
#: v21 also carries `counters.days_at_curve_end`: the union of the clamped and
#: extrapolated days, because one day can be both (different knots) and the two
#: counters cannot be added. The pool asked "how often does the end bite" and
#: had to answer with a rate computed from a double-counting sum.
#: 22: `climate.observed_outdoor_min_c` / `observed_outdoor_max_c` — the outdoor
#: span the installation actually ran in over the last 30 days, read from the
#: recorder's hourly statistics for BT1. The existing `outdoor_min_c/max_c` are
#: the **baseline window's** span (7 days, at baseline learning), which answers a
#: different question: it was repeatedly read as "the weather this pump has
#: seen". A pump that later ran at −7 °C still carried a 3…14 °C baseline span,
#: so the pool could not answer the one comparison its peers needed.
#: v22 also carries `device.family` and `device.capabilities`. Modbus reports no
#: model string, so half the pool had `model: null`, and a family inferred from
#: the answered registers is the only thing that can fill it in. The size in the
#: model name (QE-4/QE-6, QA-9/QA-15, QG-14) is nominal heating output, not a
#: sensor reading, and is not inferred. Additive — but the inference as shipped
#: read a **key in the payload** as an answered register; v24 fixes that, see
#: below.
#: 23: the two day-balance diagnostics. `curve.daily_solar_*_cop*` is reported
#: and never applied; `curve.daily_wind_winter_*` supplies the wind term's
#: *evidence* but never acts alone (see the v26 note: the term is a shrinkage
#: toward a fleet prior, and an installation cannot identify it by itself).
#: `curve.daily_wind_winter_*` is the wind interaction fitted *without* the GHI
#: column, so it can be identified in a window whose aperture cannot be — wind
#: evidence needs ΔT ≥ 15 K (winter) while the aperture needs day-to-day GHI
#: variation, and in a Nordic winter those two requirements are nearly disjoint
#: (measured 2026-12-02: 231 cold+windy hours, solar balance refused at t 1.54;
#: pool-wide 0 of 26 rows had an identifiable `w`). `curve.daily_solar_*_cop*`
#: is the same balance with the pump's daily COP as a fourth column, which on
#: the cold half moves `a` from −10,4 to +93,9 W/K against an independently
#: identified envelope loss of 89,5 W/K — and moves the aperture 29–47 %, which
#: is why it may not act yet. `daily_solar_cop_days` is the support behind the
#: pair, because a four-parameter fit on five days should be visible as such.
#: Additive; `daily_solar_valid`, `b_m2`, `wind_c` and the applied table are
#: unchanged by both.
#: v23 also carries `fitted.scop_compressor_implied` and its flag — the
#: compressor's own COP implied by the four counter deltas `scop_total` divides,
#: with a flag only for values the four deltas cannot produce together (≤ 1.0
#: or ≥ 6.0 — the identity bound `heat ≤ 6 × compressor + element`, lowered from
#: 8.0 in 2026-12-09; `scop_total` itself still travels, only the letter's input
#: is withheld).
#: It is an identity check, so it needs no new series: four pool rows published
#: an implied 10.01, 6.02, 1.15 and 0.83 without anything downstream noticing.
#: `fitted.compressor_counter_stalled` joins it: the counter the ratio needs is
#: read flat as 0.0 (a QA-15 with no element must not lose its SCOP), so the
#: compressor's own speed is the second signal that separates a stalled counter
#: from an idle window. `null` when either input is missing.
#: 24: the family inference asks the pump, not the payload. `device.family` and
#: `device.capabilities` shipped in v22 with a rule that counted a **key** in the
#: values payload as an answered register, and counted `fan_speed_2` (the cloud's
#: `fan_speed_reduced`) as ventilation evidence. The cloud is asked for a fixed
#: name list on every model — every install requests
#: `ventilation_filter_time_left`, because the filter calendar reads it — so
#: neither is evidence: measured on the pool 2026-12-04, all 13 v22/v23 rows
#: carried `air_side`/`ventilation`/`fan` true, `compressor_units` 0 and
#: `brine` false across three families, and the QA-15 and QG-14 rows were
#: `ventilation: true` beside a null `fanspeedselector`. A family was therefore
#: only right where the model string overrode the guess, and a model-less QA/QG
#: read as QE. v24 counts a key only with a non-null value, drops `fan_speed_2`
#: from the evidence, and infers no family from a curated payload at all: the
#: capabilities still travel (they describe what the payload held) and a
#: model-less cloud entry is `null`. That is what the same version number could
#: not express: a v22/v23 `family`/`capabilities` is what the payload held, a v24
#: one is what the pump answered. Additive fields; changed meaning.
#: v24 drops `device.hardware`: nothing sets `hw_version` — the cloud reports three
#: component builds under `sw_version` and Modbus reports the display's — so the
#: field was `null` on every row and could never be filled by a change in the
#: pump's payload. A removed field, hence the version it belongs to.
#: v24 also exports the two wind refusals — `curve.daily_wind_notes` and
#: `curve.daily_wind_winter_notes`. The v23 winter pair is reported so the pool
#: can weigh whether the term is worth applying, and an invalid pair with four
#: nulls could not say which gate refused it: v23 had the counts (the same
#: cold+windy hours and evidence days as the coupled column) but not the verdict,
#: and `wind_notes`/`wind_winter_notes` had lived on `SolarDailyModel` since the
#: day-balance work without reaching the export. Measured on the pool 2026-12-04:
#: both v23 rows carried `daily_wind_winter_valid: false` with every number null,
#: so "the season has not arrived" and "the fit was refused" read the same.
#: 25: the curve's end, as what it is. `counters.days_clamped` and
#: `days_extrapolated` now count only the knots the forecast can reach: every
#: knot is computed whatever the outdoor temperature is, so a frozen cold end
#: marked every day and the pool read it as "the weather keeps pushing the curve
#: into its limit". `curve.baseline_source` says where the baseline's numbers
#: came from — "learned" (an Auto-hour fit stamped a window) or "frozen" (the
#: pump's seven points copied at activation, `_ensure_baseline`). A frozen
#: baseline never carries a span and the fit only runs while the curve is off, so
#: an installation that activated early published `days_extrapolated: 0`
#: forever: the same number a measured span with nothing outside it produces.
#: Both it and the union are `null` in that state, because the union of a known
#: and an unknown set is a lower bound. Measured 2026-12-04: one active install
#: carried `days_clamped: 6`, `days_extrapolated: 0`, a null span and six days at
#: the curve end, and the advice named the narrow span as the cause.
#: The clamp is also classified rather than pooled: `curve.clamped_floor_points`
#: and `curve.clamped_ceiling_points` say which bound bit, and
#: `curve.floor_pinned_points` plus the new `curve.near_floor_points` carry the
#: structural clamps — a baseline point on the pump's floor, or within the write
#: dead band of it, cannot be written lower either. Counts, so a reader can tell
#: "the warm end sits on the floor" from "the cold end wants more than the
#: pump's maximum" without the knot names.
#: v25 also carries `curve.daily_solar_a_w_per_k` and `curve.daily_solar_c_w`:
#: the applied day-block fit's slope and intercept. Only the diagnostic variants
#: exported an `a`, so the pool could not ask the question those columns exist
#: for — does the model that acts land on the identified envelope loss? — and
#: without `c` a difference cannot be told from a shifted line
#: (`Q = a·ΣΔT + c·hours − b·ΣGHI`).
#: v25 also carries `fitted.electricity_per_degree_hour_wh`: the compressor and
#: element counters (heating + tap water + element; the standby floor is not in
#: them) per heating degree-hour, the figure
#: the pool site had been deriving by hand. It is exported so one definition
#: serves both — and so the field, not a constant in a consumer, carries the
#: base temperature (`DEFAULT_BASE_TEMP_C` = 15 °C, not the Swedish degree-day
#: convention's 17; the site's tooltip said 17 until 2026-12-07). Not to be
#: confused with `weather_normalized_heating`, which is **heat** per degree-day.
#: Changed meaning plus new fields.
#: v26 carries `curve.daily_solar_trust_provisional`: the shrinkage the t-gate
#: alone would have applied (`t²/(t² + 4)`), beside the applied `trust` that is
#: 0.0 on a refused window. Additive and never applied — `valid`, `b_m2`,
#: `solar_c` and every written point are unchanged. The pool needs it to answer
#: whether an aperture stabilises across rows before any of it may act:
#: measured 2026-12-08, 11 of 12 mature day-block windows were refused and the
#: same installation flipped the aperture's sign and size across releases
#: (18b1a1 +10.21 → −2.61 → −5.25 → −5.09 → −8.39 m²) with no fit code change
#: in those intervals. `null` means the window never reached a fit — or that the
#: stored model was written before the field existed, which resolves on the next
#: calibration.
#: v26 also makes the **wind term** act on the winter pair: `wind_c` is now a
#: shrinkage of the installation's own relative coefficient toward a fleet prior
#: (`WIND_RELATIVE_PRIOR_PER_MS`, 0.0194 = 1.94 %/ms; re-pooled 2026-12-27
#: over the same seven winter pairs with the relative coefficient divided by the
#: identified envelope loss: 1.94 ± 0.46 %/ms at t 4.22, Q 3.25 on 6 df),
#: weighted `t²/(t²+4)`. A house cannot identify this term alone —
#: measured 2026-12-09, the day-block fit and a night/constant-temperature fit of
#: the same house landed 1.39 and 0.71 W/K per m/s at t 1.17 and 1.34 — so what
#: changed is the coefficient's provenance, not the switch: `terms.wind` is still
#: off by default. No field changed meaning; `daily_wind_winter_valid` keeps
#: saying whether the pair could act alone.
#: v26 also **changes the meaning** of `counters.days_extrapolated` and of the
#: union `days_at_curve_end`: they now count days the weather reached a knot the
#: trims cannot indicate anything at — more than `TRIM_MAX_DISTANCE_C` outside
#: the span of the measured buckets (`trim_extrapolated_points`, the same
#: boundary `trim_residuals` damps to zero against) — instead of comparing the
#: reachable knots to the learned baseline span. That span is frozen at activation (the fit only runs while the
#: curve is off), so the old reading measured the calendar against a constant:
#: the table is 60 K wide, the pool's median observed span is 15 K, and every
#: active installation fired it (measured 2026-12-09 — 18b1a1 learned 1.1…11.1
#: and then ran in −5.9…7.0). Neither field is `null` any more: a frozen
#: baseline answers the new question perfectly well, absence of evidence marks
#: no day, and `curve.baseline_source` says whether a window was learned. A
#: store written before the change carries days collected under the old rule;
#: they are dropped on restore rather than mixed into the new count (the date
#: list is capped at 90 days, so the counter restarts).
#: v27 also carries `curve.room_error_median_c`, the signed median of the
#: 3-day room error; the absolute figure cannot say whether the house is warm
#: or cold, which the room-compensation indication needs.
#:
#: v27 adds `fitted.cycling_counter_stalled`: the one-day run-time counter was
#: flat while the compressor's energy counter moved. A flat series is otherwise
#: exported as 0 by design; this flag separates a stalled/missing cycling
#: measurement from a genuine idle day (the cycling fields are `None` when the
#: flag is true). A missing series is `None`, not a false zero.
#: v28 carries the evidence behind four existing verdicts, all additive and
#: never applied: `curve.solar_r2_opaque` (the hourly fit's stage-1 quality,
#: which the load term now gates on — the pool can finally check that bar
#: against more than one installation); `curve.daily_wind_winter_unstable`
#: (the winter pair was refused for instability, not low significance, and so
#: never reaches the shrinkage); `climate.corrected` beside
#: `climate.heating_hours` (whether the last baseline-learn attempt applied
#: its correction — the hours count attempts either way); and the Auto-hour
#: fitted slope's own `t_stat`/`r2`/`std_err_c_per_c` under `room_gain.fitted`
#: (previously always `null` there, so an Auto cross-check could not be
#: weighed the way an active-hour measurement can).
#: v29 redefines `fitted.compressor_starts_per_hour`: it is now starts per
#: *running* hour over the last 24 h **net of defrost restarts** (the
#: completed-defrosts delta is subtracted before the division, clamped at
#: zero, because the defrost counter counts cycle requests and can exceed
#: starts). The raw figure measured the pump's frost-protection cadence —
#: measured live 2026-12-07..14, 210 defrosts against 198 starts — and fed
#: the health grade's cycling component, so a healthy pump in frosty
#: weather scored as a short-cycling one. Rows at schema ≤ 28 carry the raw
#: rate. `fitted.defrosts_24h` travels beside it: the subtrahend, so the
#: correction is auditable from the row. v29 also fills the `auto` window's
#: `room_gain.fitted.age_hours` (always null before): the Auto-hour slope is
#: now dated when it is measured, so the pool's configured-vs-fitted check
#: can weigh a fresh factor against a slope of known age instead of an
#: undated one. The key and its meaning (hours since measurement) are
#: unchanged from the active branch; only the always-null auto branch gains
#: a value.
#: v30 carries the per-compressor-unit activity of a two-unit QG:
#: `fitted.ep10_compressor_hours_30d` / `ep11_compressor_hours_30d` (hourly
#: buckets in the 30-day SCOP window in which that unit's mean speed was above
#: zero) and `ep10_compressor_rpm_mean_30d` / `ep11_compressor_rpm_mean_30d`
#: (the mean of those hourly means, rpm). Additive and never applied. They
#: answer one open question: the legacy `compressorenergy` counter is a single
#: register pair (input 95/96) and nothing says whether it sums both units —
#: measured on the pool 2026-12-20, two of three QG rows sit at 1.36–1.55 kW
#: average compressor power against a 2.53 kW pool median, with an implied
#: compressor COP of 7.0 and 9.7. If the two units show similar activity the
#: counter is seeing one of them and the total is about twice it. `null` when
#: the optional block was not answered (single-unit QG, other families,
#: cloud) or no hour fell in the window; `0.0` hours is a measured idle window.
#: v31 adds `curve.internal_gain`: the opt-in internal-gain profile's
#: self-validation outcome (valid, sample days, best t, eight 3-hour block
#: anomalies in room K, applied maximum in supply K, the room gain it converts
#: through, staleness and the sunny-hour count). Every result field is nullable
#: before a profile exists (a calibration must read the last 30 days of
#: statistics), while `enabled` is always a boolean and `room_gain_c` keeps the
#: configured factor even without a profile; the block list is `null` when no
#: profile was fitted.
#: v32 adds `curve.comfort`: the share of hours the indoor reading sat below
#: the target's ±0.5 K comfort band (`band_c`, `share_under` in %, `hours_under`,
#: `hours_total`). Regime-relative raw K·h and the night/day split stay local;
#: the share with its band is the comparable figure. The whole block is null
#: when the window holds fewer than 24 usable hours or the target is missing.
#: v33 changes the meaning of `curve.internal_gain.buckets_c`: the profile is
#: now 24 hourly buckets of the local day (one per hour) instead of eight
#: 3-hour block means, and the term applies the current hour's bucket with a
#: one-hour lead (so the reduction starts before the learned gain hour). The
#: list therefore has 24 entries and each value is the anomaly of that hour;
#: rows at schema 32 carry 8 block means under the same key.
#: v34 changes what a non-zero `curve.wind_c` may be read as: switched on, it
#: now rests on the fleet prior alone when the house holds no usable local
#: pair (before, it implied a pair supplied the coefficient through the
#: shrinkage). The field still carries the applied term's contribution; which
#: fit supplied it is read from the `daily_wind_*` pair columns, not the
#: `*_valid` flags, which are false for a stable pair refused on significance
#: exactly as they are for prior-alone. v33 already shipped in 2026.12.14, so
#: the meaning change is a bump, not an edit in place. Also under v34:
#: `daily_wind_winter_unstable` is now classified by a
#: standard-error test on the window halves (`DAILY_WIND_HALF_Z`) instead of
#: a fixed ±50% band, so rows from this build on can carry stable pairs the
#: band refused — the flag's threshold, not its meaning, moved.
#: v35 re-bases the value of `curve.wind_c`: the relative wind coefficient now
#: divides `w` by the identified envelope loss (`fitted.heat_loss_w_per_k`)
#: where efficiency has one, else the day-block fit's own `a`, and the fleet
#: prior is re-pooled over the same seven winter pairs to 0.0194 (1.94 ± 0.46
#: %/ms at t 4.22; the 0.0281 prior divided by each fit's collinear `a`). The
#: field's definition is unchanged — the applied term's contribution — but its
#: value basis is not comparable with schema 34 rows (the measured install
#: moved up to eight-fold). Schema 34 shipped in 2026.12.15, so this is a bump,
#: not an edit in place.
#: v36 narrows `counters.reverts` to kick-outs: a manual switch-off is still
#: counted under `counters.revert_reasons.switched_off` but no longer in the
#: total, which had mixed the user's own decision with the integration being
#: thrown out of active control. Schema 35 shipped in 2026.12.16 with the old
#: meaning, so this is a bump, not an edit in place; the total now equals the
#: sum of `revert_reasons` minus `switched_off`.
#: v36 also adds `plant.fan_adapt` (`enabled`, `base_pct`, `ceiling_pct`, and
#: `model` = `{valid, n, residual_sd, r2}`): while the adaptive fan regulation
#: is active, `plant.fan_speed_2` holds an integration-stepped value rather
#: than the commissioned one, so a pool row must say which it is — the same
#: reason the curve's own writes travel in the `curve` block. `ceiling_pct`
#: is the persisted user ceiling (null when never set; the effective default
#: is not exported); `model` reports the per-installation BT15 feed-forward
#: fit's health (validity gates, sample count, residual spread, R²) without
#: its coefficients. Additive.
#: v36 also rescales the run-time-derived figures on two-unit QG: input 88
#: advances only ~0.5 h per clock hour there (measured issue #459), so the
#: exported `compressor_run_hours_24h`, `compressor_duty_cycle` and
#: `compressor_starts_per_hour` are doubled for two-unit pumps. The energy
#: counters were never split (95/96 sums both units) and are unchanged.
#: v37 adds `plant.fan_adapt.step_effect` (`source` learned/prior, `trials_n`,
#: `estimate_c` — the step-effect lift the feed-forward decision used) and
#: `rpm_guard` (`from_model`, `max_rpm_delta` — whether the confounder guard's
#: tolerance comes from the installation's own model slope or the QE-6
#: fallback). Additive; answers whether self-calibration is active in the fleet.
#: v38 adds the fleet evaluation data for adaptive fan: `plant.fan_adapt.duty`
#: (`active_min_24h`, `above_base_min_24h` — how long the regulation was
#: active and how much of that time the fan sat above the commissioned base;
#: a single `fan_speed_2` snapshot cannot say this) and
#: `plant.fan_adapt.vent` (`flow_m3h`, `vent_w_per_k`, `delta_k`, `coverage_h`
#: — the per-installation airflow estimate from the steady-heating evaporator
#: heat balance and the implied ventilation heat-loss coefficient, all null
#: below the 30-minute coverage gate). Additive; evaluation only, nothing in
#: the control loop reads it.
SUMMARY_SCHEMA_VERSION = 38

#: Plant settings that describe the control loops. Everything else in the
#: payload is identified, not configured.
#: Canonical setting names, **not** the raw holding-register keys: the cloud
#: settings API only speaks the canonical names, so a raw key exports as null for
#: every cloud installation (``heating_offset`` versus
#: ``indoor_temperature_offset``). ``test_summary.py`` asserts the whitelist only
#: contains names that are canonical in ``MODBUS_HOLDING_TO_SETTINGS_MAP``.
PLANT_KEYS: tuple[str, ...] = (
    "sensor_mode",
    "room_comp_factor",
    "curve_type_heating",
    "indoor_temperature_offset",
    "tap_water_start",
    "tap_water_stop",
    "max_heating_supply",
    "stop_heating",
    # The ventilation side, and only what is verified: `fan_speed_2` is holding 69
    # (`fan_speed_reduced`), the base the firmware actually uses in `normal` mode
    # — measured 2026-11-24: 65 -> 75 moved `fanrpm` by exactly 15.4 %. The mode
    # travels beside it because the number means nothing without knowing which one
    # is in force. `fan_normal` (holding 70) is deliberately **not** exported: it
    # stayed at 60 while the fan ran at 75, so its meaning in `extra` mode is
    # unverified, and a field nobody can interpret is worse than an absent one.
    "fan_speed_2",
    "fanspeedselector",
)

#: Export key -> snapshot field, where the two names differ. ``scop_coverage_days``
#: is the snapshot's ``coverage_days``: the weakest counter's observed days in the
#: 30-day SCOP window, named for the figure it qualifies.
_SNAPSHOT_ATTRIBUTE: dict[str, str] = {
    "scop_coverage_days": "coverage_days",
    "scop_coverage_days_90d": "scop_coverage_days_90d",
}

#: The efficiency fields that are short enums rather than numbers, so the export
#: keeps them as strings instead of coercing them to ``null``. The health letter
#: and the implied-COP flag share that property; everything else in the fitted
#: block is a measurement.
SHORT_STRING_EFFICIENCY_KEYS: tuple[str, ...] = (
    "efficiency_health_grade",
    "scop_compressor_implied_flag",
)

#: The efficiency fields that are verdicts rather than measurements, so the
#: export keeps them as booleans instead of rounding them into numbers.
BOOLEAN_EFFICIENCY_KEYS: tuple[str, ...] = (
    "compressor_counter_stalled",
    "cycling_counter_stalled",
)

#: Identified building/envelope figures, straight off the efficiency snapshot.
FITTED_EFFICIENCY_KEYS: tuple[str, ...] = (
    "heat_loss_w_per_k",
    "heating_degree_hours",
    "weather_normalized_heating",
    # All electricity per heating degree-hour (Wh/K·h) — the pool's comparison
    # metric. Beside its heat-normalised sibling on purpose: the two differ only
    # in the numerator (electricity vs heat) and are read as the same figure if
    # they sit apart.
    "electricity_per_degree_hour_wh",
    "thermal_time_constant",
    "thermal_gain_k_per_h",
    "thermal_mass_kwh_per_k",
    "thermal_episodes",
    "dhw_standing_loss",
    # The evidence behind the coefficient: it is an EMA, so the published figure
    # is the same whether it rests on one tank-cooling night or twenty.
    "dhw_standing_episodes",
    "dhw_standing_hours",
    # Starts per *running* hour over 24 h, net of defrost restarts (v29;
    # ≤ v28 is the raw rate). `defrosts_24h` is the subtrahend beside it.
    "compressor_starts_per_hour",
    "defrosts_24h",
    "compressor_run_hours_24h",
    "compressor_duty_cycle",
    # Two-unit QG only (v30): active hours and mean speed per compressor unit
    # over the 30-day window, so the pool can ask whether the legacy
    # compressor-energy counter sees one unit or both.
    "ep10_compressor_hours_30d",
    "ep10_compressor_rpm_mean_30d",
    "ep11_compressor_hours_30d",
    "ep11_compressor_rpm_mean_30d",
    "scop_total",
    # The same figure over the 90-day window. The health grade reads the 30-day
    # one, so a shoulder-season row and a poor installation look alike without
    # the longer window beside it.
    "scop_total_90d",
    # The four counter deltas those ratios divide. A ratio is auditable only
    # beside its inputs: one pool row published SCOP 1.13 with a 17.8 %
    # auxiliary share, which pins the compressor's own COP at 1.16, and without
    # the deltas a counter that stopped stepping is indistinguishable from a
    # window the element really carried.
    *SCOP_DELTA_KEYS,
    # The same two figures in the EU label's unit and class. A string field
    # (the class) beside numbers; the export coerces it as a short enum.
    "eta_s_percent",
    "eu_class",
    "eta_s_percent_90d",
    "eu_class_90d",
    "aux_heat_share",
    # The compressor's own COP implied by the four deltas above, beside the
    # system figure it is derived from: an identity check rather than a second
    # measurement, so a pair of counters that contradicts itself is visible
    # instead of inferable. The flag speaks only of *possibility* (`low` at or
    # below resistive, `high` above any vapour-compression cycle); the merely
    # improbable stays unflagged and readable.
    "scop_compressor_implied",
    "scop_compressor_implied_flag",
    # A flat counter reads as 0.0 by design, so the row cannot otherwise tell a
    # stalled counter from an idle window — and they need opposite conclusions.
    "compressor_counter_stalled",
    # The same distinction for the cycling counters: a flat run-time while the
    # compressor energy moved is a stalled/missing measurement, not 0 % duty.
    "cycling_counter_stalled",
    "efficiency_health_grade",
    "efficiency_health_score",
    "efficiency_health_coverage",
    # The three component scores the letter is the weighted mean of, expanded
    # from ``efficiency_health_components``. The coverage says *how much* of the
    # grade was available, never how it would read at another weight — and the
    # weight (0.5 on a 30-day SCOP against a seasonal 2.0-5.0 range) is the open
    # question: removing that component moved 18 of 29 installations up a letter
    # when measured 2026-11-27.
    "efficiency_health_scop_score",
    "efficiency_health_aux_share_score",
    "efficiency_health_cycling_score",
    # How much of each window was actually observed. A SCOP over 30 days and a
    # SCOP over seven scattered days read the same in a row without them, and
    # an installation that only runs while its owner tests produces the second
    # while looking like the first.
    "scop_coverage_days",
    # The same coverage for the 90-day window, so the two SCOP figures can be
    # weighed against each other instead of only against the calendar.
    "scop_coverage_days_90d",
    "building_coverage_days",
)


def _number(value: Any) -> float | int | None:
    """Return ``value`` when it is a real number, else ``None``.

    Booleans are rejected explicitly: ``True == 1`` would otherwise appear as a
    measurement.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int):
        return value
    # Only the float branch goes through ``finite``: it float-converts its
    # input, so an int must never reach it (``10**400`` would become None).
    numeric = finite(value)
    return round(numeric, 3) if numeric is not None else None


def _boolean(value: Any) -> bool | None:
    """Return ``value`` when it is a real boolean, else ``None``.

    A boolean is a verdict, not a measurement, so it must not travel through
    ``_number`` — ``True == 1`` would make a flag look like a reading, and the
    coercion would drop it to ``None`` and lose the distinction entirely.
    """
    return value if isinstance(value, bool) else None


def _short_string(value: Any) -> str | None:
    """Return a short, plain string, or ``None``.

    Version strings legitimately contain dots (``2026.10.4``), friendly names do
    not have to, so the guard is a character whitelist plus a length cap rather
    than a pattern.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if (
        not text
        or len(text) > 40
        or set(text) - _ALLOWED_CHARS
        or text.startswith(_ENTITY_PREFIXES)
    ):
        return None
    return text


def _note(value: Any) -> str:
    """Our own note text, length-capped.

    Notes are generated by the estimator, never copied from the payload, so the
    character whitelist used for device metadata would only mangle them (they
    contain °C, <, parentheses).
    """
    if not isinstance(value, str):
        return ""
    return value.strip()[:120]


def _metric_key(value: Any) -> str | None:
    """The indoor metric the gain came from, or ``None`` for anything else."""
    return value if value in INDOOR_METRIC_KEYS else None


#: Cloud/HTTP reports the indoor sensor source as a **name** while Modbus reports
#: the register integer (``SensorMode``). The export carries the integer on both
#: transports so a cloud row and a Modbus row can be compared — which is why
#: ``sensor_mode`` is the one plant field that was null on every cloud row while
#: the other seven arrived as numbers.
_SENSOR_MODE_NAMES = {
    SENSOR_MODE_HTTP_BT2: int(SensorMode.BT2),
    SENSOR_MODE_HTTP_EXT_ROOM_SENSOR: int(SensorMode.EXTERNAL),
}


def _plant_value(key: str, value: Any) -> Any:
    """Coerce one plant setting, normalising the cloud's sensor-mode names."""
    if key == "sensor_mode" and isinstance(value, str):
        return _SENSOR_MODE_NAMES.get(value.strip().lower())
    if key == "fanspeedselector":
        # A short enum (`off`/`normal`/`extra`), not a number. Coercing it with
        # `_number` would export null on every row — the v12 defect, where the
        # cloud's sensor-mode *name* was dropped by the same coercion.
        return _short_string(value)
    return _number(value)


def _fan_adapt_summary(fan_adapt: Mapping[str, Any] | None) -> dict[str, Any]:
    """Adaptive fan state for the plant block, coerced like the other fields."""
    fan_adapt = fan_adapt if isinstance(fan_adapt, Mapping) else {}
    model = fan_adapt.get("model")
    model = model if isinstance(model, Mapping) else {}
    step_effect = fan_adapt.get("step_effect")
    step_effect = step_effect if isinstance(step_effect, Mapping) else {}
    source = step_effect.get("source")
    rpm_guard = fan_adapt.get("rpm_guard")
    rpm_guard = rpm_guard if isinstance(rpm_guard, Mapping) else {}
    trials_n = _number(step_effect.get("trials_n"))
    max_rpm_delta = _number(rpm_guard.get("max_rpm_delta"))
    vent = fan_adapt.get("vent")
    vent = vent if isinstance(vent, Mapping) else {}
    duty = fan_adapt.get("duty")
    duty = duty if isinstance(duty, Mapping) else {}
    return {
        "enabled": fan_adapt.get("enabled") is True,
        "base_pct": _number(fan_adapt.get("base_pct")),
        "ceiling_pct": _number(fan_adapt.get("ceiling_pct")),
        "model": {
            "valid": model.get("valid") is True,
            "n": _number(model.get("n")),
            "residual_sd": _number(model.get("residual_sd")),
            "r2": _number(model.get("r2")),
        },
        "step_effect": {
            "source": source if source in ("learned", "prior") else None,
            "trials_n": trials_n if trials_n is not None else 0,
            "estimate_c": _number(step_effect.get("estimate_c")),
        },
        "rpm_guard": {
            "from_model": rpm_guard.get("from_model") is True,
            "max_rpm_delta": max_rpm_delta if max_rpm_delta is not None else 50.0,
        },
        "duty": {
            "active_min_24h": _number(duty.get("active_min_24h")),
            "above_base_min_24h": _number(duty.get("above_base_min_24h")),
        },
        "vent": {
            "flow_m3h": _number(vent.get("flow_m3h")),
            "vent_w_per_k": _number(vent.get("vent_w_per_k")),
            "delta_k": _number(vent.get("delta_k")),
            "coverage_h": _number(vent.get("coverage_h")),
        },
    }


def plant_summary(
    values: Mapping[str, Any], fan_adapt: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Whitelisted control-loop settings, coerced to numbers or ``None``."""
    plant = {key: _plant_value(key, values.get(key)) for key in PLANT_KEYS}
    plant["fan_adapt"] = _fan_adapt_summary(fan_adapt)
    return plant


def device_metadata(hass: Any, device_id: str, entry_id: str) -> Any:
    """The HA device entry for a pump id, or ``None``.

    ``coordinator.device_id`` is the *pump's* API id (cloud id or Modbus
    serial), never a device-registry id: the entry is found by the identifier
    the integration registered, scoped to the owning config entry. Identifiers
    are only unique *per config entry*, so ``async_get_device(identifiers=…)``
    is deprecated and ambiguous; ``async_get_device_by_identifier`` is the
    lookup that stays correct when two entries register the same pump. The
    registry is absent in a stripped harness, so this is best effort — an
    export without metadata beats no export.
    """
    try:
        registry = dr.async_get(hass)
    except (KeyError, RuntimeError):
        return None
    return registry.async_get_device_by_identifier(
        (DOMAIN, f"qvantum-{device_id}"), entry_id
    )


def _display_firmware(sw_version: object) -> str | None:
    """The display component of ``sw_version``, or ``None``.

    The device registry carries ``display/cc/inv`` when the cloud wrote it and
    the display version alone when the Modbus probe did, because the two extra
    component versions are only in the cloud's metadata. The export keeps the
    display part so one build cannot appear in the pool under two spellings —
    measured: ``1.12.8/436/239`` and ``1.12.8`` are the same pump, and the
    firmware column already lists both.
    """
    text = _short_string(sw_version)
    if text is None:
        return None
    return text.split("/", 1)[0] or None


def device_summary(
    device: Any,
    values: Mapping[str, Any] | None = None,
    *,
    curated_payload: bool = False,
) -> dict[str, Any]:
    """Manufacturer/model/firmware — device metadata, never user data."""
    family, capabilities = device_capabilities(values, curated_payload=curated_payload)
    model = _short_string(getattr(device, "model", None)) if device is not None else None
    if model:
        prefix = model.split("-", 1)[0]
        if prefix in ("QE", "QA", "QH", "QG"):
            family = prefix
    return {
        "manufacturer": _short_string(getattr(device, "manufacturer", None)) if device is not None else None,
        "model": model,
        "firmware": _display_firmware(getattr(device, "sw_version", None)) if device is not None else None,
        "family": family,
        "capabilities": capabilities,
    }


def outdoor_span_from_statistics(
    statistics: Mapping[str, Any],
) -> tuple[float | None, float | None]:
    """Min/max across hourly statistics rows, ignoring missing columns."""
    lows: list[float] = []
    highs: list[float] = []
    if isinstance(statistics, Mapping):
        for rows in statistics.values():
            if not isinstance(rows, (list, tuple)):
                continue
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                low = _number(row.get("min"))
                high = _number(row.get("max"))
                if low is not None:
                    lows.append(low)
                if high is not None:
                    highs.append(high)
    return (min(lows) if lows else None, max(highs) if highs else None)


async def observed_outdoor_span(
    hass: HomeAssistant, device_id: str | None
) -> tuple[float | None, float | None]:
    """The BT1 span over the SCOP window, from recorder statistics.

    Degrades to ``(None, None)`` when the recorder, the entity or the columns
    are unavailable — the export must never fail because analytics are missing.
    """
    from .efficiency_coordinator import SCOP_WINDOW_DAYS

    try:
        resolved = resolve_statistic_entity_ids(hass, str(device_id or ""), ("bt1",))
    except Exception:
        # A test harness (or a host without an entity registry) has no index;
        # analytics must degrade, never fail the export.
        return (None, None)
    if not resolved:
        return (None, None)
    start = dt_util.utcnow() - timedelta(days=SCOP_WINDOW_DAYS)
    statistics = await async_statistics_during_period(
        hass, set(resolved.values()), start, types={"min", "max"}
    )
    return outdoor_span_from_statistics(statistics)


def climate_summary(
    curve: Any, observed: tuple[float | None, float | None] | None = None
) -> dict[str, Any]:
    """The baseline window's span, and the span actually run in.

    The first pair lives on the curve **snapshot** (``coordinator.data``) and is
    the 7-day window the baseline was learned in. The second comes from the
    recorder and is passed in by :func:`async_build_summary`; it is the 30-day
    span the installation actually operated in.
    """
    observed_min, observed_max = observed or (None, None)
    snapshot = getattr(curve, "data", None) if curve is not None else None
    if snapshot is None:
        return {
            "outdoor_min_c": None,
            "outdoor_max_c": None,
            "heating_hours": None,
            "corrected": None,
            "observed_outdoor_min_c": observed_min,
            "observed_outdoor_max_c": observed_max,
        }
    return {
        "outdoor_min_c": _number(getattr(snapshot, "baseline_outdoor_min_c", None)),
        "outdoor_max_c": _number(getattr(snapshot, "baseline_outdoor_max_c", None)),
        "heating_hours": _number(getattr(snapshot, "baseline_learned_hours", None)),
        # v28: whether that attempt applied its correction. The hours count
        # attempts either way; without the verdict a refused fit and an
        # applied one read identically in the pool.
        "corrected": _boolean(getattr(snapshot, "baseline_corrected", None)),
        "observed_outdoor_min_c": observed_min,
        "observed_outdoor_max_c": observed_max,
    }


def _trim_max_abs(coordinator: Any) -> float | None:
    """Largest absolute trim across the knots, or ``None`` when there are none."""
    trims = getattr(coordinator, "_trims", None)
    if not isinstance(trims, Mapping):
        return None
    values = [
        abs(value)
        for value in trims.values()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]
    return _number(max(values)) if values else 0.0


def _trim_cap_days(coordinator: Any) -> float | None:
    """How many days the oldest capped trim has been capped, or ``0``.

    A duration rather than the date the diagnostics carry: the counters block is
    counts only. ``None`` when the clock is unusable.
    """
    stamps = getattr(coordinator, "_trim_cap_since", None)
    if not isinstance(stamps, Mapping) or not stamps:
        return 0.0
    oldest = [
        stamp
        for stamp in stamps.values()
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
    ]
    if not oldest:
        return 0.0
    # ``dt_util`` and not ``time.time()``: the stamps come from
    # ``now_ts`` in the curve coordinator, which is ``dt_util.utcnow()``, and HA
    # freezes that in tests. Mixing the two made the age untestable and would
    # have drifted if HA ever virtualised the clock.
    age_days = (dt_util.utcnow().timestamp() - min(oldest)) / 86400.0
    return _number(max(0.0, age_days))


def _point_count(points: object) -> int | None:
    """How many knots a snapshot list held, or ``None`` when it carries none.

    A count rather than the knot names: the pool's question is *which end* bit,
    and seven fixed keys would be a second vocabulary every consumer has to
    learn for the same answer.
    """
    if isinstance(points, (tuple, list, set, frozenset)):
        return len(points)
    return None


def _baseline_source(baseline: object, snapshot: Any) -> str | None:
    """``learned``/``frozen``/``None``: where the baseline's numbers came from.

    ``learned`` means an Auto-hour fit stamped a window (hours and min/max in
    the stats); ``frozen`` means the pump's seven points were copied at
    activation and no fit has run — the state where no extrapolation question
    can be answered and the two counter fields that need the span are ``null``.
    ``None`` when there is no baseline at all (a fresh entry before the first
    poll).
    """
    if not isinstance(baseline, Mapping) or not baseline:
        return None
    hours = _number(getattr(snapshot, "baseline_learned_hours", None))
    low = _number(getattr(snapshot, "baseline_outdoor_min_c", None))
    high = _number(getattr(snapshot, "baseline_outdoor_max_c", None))
    if hours is not None and low is not None and high is not None:
        return "learned"
    return "frozen"


def _comfort_summary(snapshot: Any) -> dict[str, Any] | None:
    """Comparable comfort figure: hours below the target ±0.5 K band.

    Null when the comfort window holds fewer than 24 usable hours or the target
    is missing; raw degree-hours and the night/day split stay local because the
    window is cut at every setpoint change.
    """
    if snapshot is None:
        return None
    share = _number(getattr(snapshot, "comfort_share_under", None))
    hours_under = _number(getattr(snapshot, "comfort_hours_under", None))
    hours_total = _number(getattr(snapshot, "comfort_hours_total", None))
    if share is None or hours_under is None or hours_total is None:
        return None
    return {
        "band_c": _number(getattr(snapshot, "comfort_band_c", None)),
        "share_under": share,
        "hours_under": hours_under,
        "hours_total": hours_total,
    }


def internal_gain_summary(coordinator: Any) -> dict[str, Any]:
    """The internal-gain profile's validation outcome and applied maximum.

    The profile is learned even while the opt-in term is off, so a pool row can
    answer whether a diurnal internal-gain pattern is identifiable across
    installations before anyone switches the term on. Buckets are the 24 hours
    of the local day in order (00 … 23), room kelvin or null where an hour
    failed its gates.
    """
    profile = getattr(coordinator, "_internal_gain", None)
    room_gain = _number(getattr(coordinator, "_room_gain", None))
    terms = getattr(coordinator, "terms", None)
    enabled = (
        bool(terms.get("internal_gain", False))
        if isinstance(terms, Mapping)
        else False
    )
    if profile is None:
        return {
            "valid": None,
            "sample_days": None,
            "t_max": None,
            "buckets_c": None,
            "applied_max_c": None,
            "room_gain_c": room_gain,
            "stale": None,
            "ghi_excluded_hours": None,
            "enabled": enabled,
        }
    bucket_map = getattr(profile, "buckets_c", None) or {}
    buckets = [_number(bucket_map.get(hour)) for hour in range(24)]
    valid_values = [value for value in buckets if isinstance(value, (int, float))]
    applied_max = None
    if valid_values and room_gain is not None and room_gain > 0.0:
        applied_max = min(1.5, max(0.0, max(valid_values) * room_gain))
    fitted_at = finite(getattr(profile, "fitted_at", None))
    age_hours = (
        None
        if fitted_at is None
        else max(0.0, (dt_util.utcnow().timestamp() - fitted_at) / 3600.0)
    )
    return {
        "valid": bool(getattr(profile, "valid", False)),
        "sample_days": _number(getattr(profile, "sample_days", None)),
        "t_max": _number(getattr(profile, "t_max", None)),
        "buckets_c": buckets,
        "applied_max_c": _number(applied_max),
        "room_gain_c": room_gain,
        "stale": None if age_hours is None else age_hours > 48.0,
        "ghi_excluded_hours": _number(
            getattr(profile, "ghi_excluded_hours", None)
        ),
        "enabled": enabled,
    }


def curve_summary(coordinator: Any) -> dict[str, Any] | None:
    """The identified pump room gain, configured against fitted, plus evidence.

    Three numbers, not one: **configured** is the pump's own setting,
    **applied** is what the correction actually uses (the factor when it is
    usable, else the fit) and **fitted** is the measured slope. This is the first
    pooled question — does the configured factor equal the measured slope? — and
    one installation only fixes the linear map at one factor value.

    Every field here is the *evidence* for a pooled question, not just its
    outcome: which gate refused the model (``notes``/``blocker``), the `t` and
    R² behind the aperture, and the signed median beside the absolute one. A row
    that carries only the outcome cannot distinguish "the gate is too strict"
    from "there is nothing to identify yet", which is the question the pool
    exists to answer.
    """
    if coordinator is None:
        return None
    snapshot = getattr(coordinator, "data", None)
    model = getattr(coordinator, "_model", None)
    daily = getattr(coordinator, "_daily_model", None)
    baseline = getattr(coordinator, "_baseline", None)
    return {
        "active": bool(getattr(coordinator, "active", False)),
        "room_gain": room_gain_summary(coordinator),
        "internal_gain": internal_gain_summary(coordinator),
        "comfort": _comfort_summary(snapshot),
        "median_abs_c": _number(getattr(snapshot, "median_abs_c", None)),
        # The signed median beside the absolute one: a constant offset (the room
        # term left in, a baseline shift) and noise around zero look the same in
        # `median_abs_c` and need opposite answers.
        "median_c": _number(getattr(snapshot, "median_c", None)),
        "p95_abs_c": _number(getattr(snapshot, "p95_abs_c", None)),
        "ready": bool(getattr(snapshot, "ready", False)),
        # Whether the gate can be acted on at all, and whether the user already
        # answered. The invitation is only raised where the curve can write, so
        # a shadow installation that passes the gate is unaskable (no Modbus
        # write option, a plain cloud account) or has answered — and "asked and
        # waiting" is the third state. Without the pair, every ready-in-shadow
        # row reads the same and a pool cannot tell a missing write option from
        # a declined invitation.
        "writable": bool(getattr(coordinator, "writable", False)),
        "ready_issue_declined": bool(
            getattr(coordinator, "_ready_issue_declined", False)
        ),
        # Why the gate is not met (`window`, `median`, `max`, the missing
        # signal, or `active` = not assessed because the curve is writing) and
        # the window it was judged over. Without the blocker a row that failed
        # the median gate is indistinguishable from one that never had the
        # coverage to be judged at all — or from one that was never judged.
        "blocker": _short_string(getattr(snapshot, "blocker", None)),
        "window_hours": _number(getattr(snapshot, "window_hours", None)),
        # The house's own room error over the same window. Readiness compares
        # the baseline against the pump's target, which carries the room term,
        # so a deviation cannot be weighed without it.
        "room_error_median_abs_c": _number(
            getattr(snapshot, "room_error_median_abs_c", None)
        ),
        # The signed median, not just its magnitude: a site cannot tell "warm"
        # from "cold" without it, and the room-compensation indication needs
        # that direction. Same 3-day window as the absolute figure.
        "room_error_median_c": _number(
            getattr(snapshot, "room_error_median_c", None)
        ),
        "room_error_p90_abs_c": _number(
            getattr(snapshot, "room_error_p90_abs_c", None)
        ),
        "baseline_points": len(baseline) if isinstance(baseline, Mapping) else None,
        # The trim layer, which the export never carried. `trim_max_abs_c` says
        # how close the largest trim is to `TRIM_MAX_C` and `trim_cap_days` how
        # long the oldest capped one has been capped — the difference between
        # "the integrator converged at the cap" and "it is stuck against it".
        "trim_max_abs_c": _trim_max_abs(coordinator),
        "trim_cap_days": _trim_cap_days(coordinator),
        # Both sides of the load term's input, because its guard refuses a
        # thermal mean below 1.5× the compressor's — so a row shows whether the
        # term was silent on a healthy counter or on a biased one. Without the
        # pair, "load_c is 0" reads the same on an installation whose counter
        # under-reads everywhere and on one where the pump genuinely coasts.
        "load_power_mean_w": _number(getattr(coordinator, "load_power_mean_w", None)),
        "load_power_mean_electrical_w": _number(
            getattr(coordinator, "load_power_mean_electrical_w", None)
        ),
        "load_power_coverage_hours": _number(
            getattr(coordinator, "load_power_coverage_hours", None)
        ),
        # The air side's temperature drop over the same window. With the two
        # means it gives `(P_thermal − P_elec) / P_elec` — the air-side
        # contribution per unit of compressor work — which is the one figure that
        # separates "this pump is starved of air" from "this house is hard to
        # heat", and it needs no assumed flow. Withheld on the ground-source
        # family, where BT14/BT15 are water rather than air.
        "air_delta_mean_k": _number(getattr(coordinator, "air_delta_mean_k", None)),
        "solar_a_w_per_k": _number(getattr(model, "a_w_per_k", None)),
        "solar_b_m2": _number(getattr(model, "b_m2", None)),
        "solar_trust": _number(getattr(model, "trust", None)),
        # v28: stage-1 (opaque-hours) quality of the hourly fit. The load
        # term gates its demand estimate on this (`SOLAR_MIN_R2_OPAQUE`);
        # exporting it lets the pool check that bar fleet-wide instead of
        # against the one measured installation (0.032, a=23.6 vs 84 W/K).
        "solar_r2_opaque": _number(getattr(model, "r2_opaque", None)),
        # v25: the **applied** day-block fit's own slope and intercept. Only the
        # diagnostic variants (`_4col`, `_cop`) exported an `a`, so the pool
        # could not ask the one question those columns exist for — does the model
        # that acts land on the identified envelope loss? Measured 2026-12-07:
        # the three published `a_cop` sat 1.4-2.1x above `heat_loss_w_per_k`,
        # but without `c` a difference is indistinguishable from a shifted line
        # (`Q = a·ΣΔT + c·hours − b·ΣGHI`), so the comparison could not become a
        # calibration. Both are reported, neither is applied.
        "daily_solar_a_w_per_k": _number(getattr(daily, "a_w_per_k", None)),
        "daily_solar_c_w": _number(getattr(daily, "c_w", None)),
        "daily_solar_b_m2": _number(getattr(daily, "b_m2", None)),
        "daily_solar_trust": _number(getattr(daily, "trust", None)),
        # v26: what the **t-gate alone** would have applied. `trust` is 0.0 on
        # every refused window, so a row could say the model was refused but
        # not how much evidence the t-statistic carried — and the pool's
        # question is whether that evidence grows as the window lengthens.
        # Never applied, and `null` (not 0.0) when the window never reached a
        # fit: a computed zero and "no fit" are different facts.
        "daily_solar_trust_provisional": _number(
            getattr(daily, "trust_provisional", None)
        ),
        "daily_solar_days": _number(getattr(daily, "n_days", None)),
        # The evidence behind the day-block model, not just its outcome. An
        # invalid model zeroes `b` and `trust`, so v9 rows could say "no model"
        # but not whether the day count, the t-stat, R² or a non-positive
        # aperture refused it — the difference between "the gate is too strict"
        # and "there is nothing to identify yet".
        "daily_solar_t_stat": _number(getattr(daily, "t_stat", None)),
        "daily_solar_r2": _number(getattr(daily, "r2", None)),
        "daily_solar_valid": bool(getattr(daily, "valid", False)),
        "daily_solar_notes": _note(getattr(daily, "notes", None)),
        # The four-column pair for a window whose three-column aperture was
        # refused on sign or size. The wind fit runs only after that gate, so
        # without these two a negative `b` cannot be examined at all — measured
        # 2026-11-27: 3 of 10 mature pool windows fitted -0.22, -5.25 and
        # -8.47 m², and none could say whether wind carried the sign. Reported,
        # never applied: `daily_solar_valid` stays false.
        "daily_solar_a_w_per_k_4col": _number(
            getattr(daily, "a_w_per_k_4col", None)
        ),
        "daily_solar_b_m2_4col": _number(getattr(daily, "b_m2_4col", None)),
        # Wind column of the same day balance: the identified sensitivity (W/K
        # per m/s), whether it passed its gates, and the evidence behind it.
        # The pool question is "how often is a wind term identifiable at all",
        # which no single installation can answer.
        "daily_wind_w_per_ms": _number(getattr(daily, "w_per_ms", None)),
        "daily_wind_t_stat": _number(getattr(daily, "w_t_stat", None)),
        "daily_wind_hours": _number(getattr(daily, "wind_hours", None)),
        "daily_wind_cold_hours": _number(getattr(daily, "wind_cold_hours", None)),
        # Days the cold+windy hours are spread over — the gate's other half,
        # because the four-column fit runs on day blocks.
        "daily_wind_evidence_days": _number(
            getattr(daily, "wind_evidence_days", None)
        ),
        "daily_wind_vif": _number(getattr(daily, "wind_vif", None)),
        "daily_wind_valid": bool(getattr(daily, "wind_valid", False)),
        # The gate that refused it, and the one field that makes a refusal
        # readable: the evidence counts say how much cold+windy weather the
        # window held, never *which* test the fit failed. Measured 2026-12-04:
        # 0 of 26 rows had an identifiable `w`, and the pool could not tell a
        # `w < 0` from a t below 2.5 — the notes carry that on every return.
        "daily_wind_notes": _note(getattr(daily, "wind_notes", None)),
        # v23: the wind interaction fitted WITHOUT the GHI column, so it can be
        # identified in a window whose aperture cannot be. Wind evidence needs
        # ΔT ≥ 15 K (winter) and the aperture needs day-to-day GHI variation,
        # which a Nordic winter does not carry — the two requirements are nearly
        # disjoint, so the coupled column is unreachable exactly where the term
        # matters. The winter pair *is* the applied term's evidence when the
        # coupled fit failed (0 of 9 pool rows carry a valid one), through the
        # shrinkage toward the fleet prior; `wind_c` reads the coupled pair only
        # when it is valid, and `terms.wind` stays the user's switch.
        "daily_wind_winter_w_per_ms": _number(
            getattr(daily, "w_per_ms_winter", None)
        ),
        "daily_wind_winter_t_stat": _number(
            getattr(daily, "w_t_stat_winter", None)
        ),
        "daily_wind_winter_a_w_per_k": _number(
            getattr(daily, "a_w_per_k_winter", None)
        ),
        "daily_wind_winter_vif": _number(getattr(daily, "wind_winter_vif", None)),
        "daily_wind_winter_valid": bool(
            getattr(daily, "wind_winter_valid", False)
        ),
        # v28: refused for instability (halves/jackknife disagreement or a
        # half too short to check) rather than for low significance. The
        # distinction is load-bearing at the point of use — an unstable pair
        # never reaches the shrinkage, a t-refused one still contributes —
        # and the pool could not see which refusal it was counting.
        "daily_wind_winter_unstable": bool(
            getattr(daily, "wind_winter_unstable", False)
        ),
        # Same reasoning as `daily_wind_notes`: the winter pair is reported so
        # the pool can decide whether the term is worth applying, and an invalid
        # pair with four nulls cannot say whether the season was missing, the
        # bound refused it or the t-stat was too weak.
        "daily_wind_winter_notes": _note(
            getattr(daily, "wind_winter_notes", None)
        ),
        # v23: the same three-column balance with the pump's daily COP as a
        # fourth column. Measured 2026-12-02: the cold half fits a = −10,4 W/K
        # without it and +93,9 with, against an envelope loss identified
        # independently at 89,5 W/K. Reported, never applied — and `b_cop` is
        # why: the column moves the aperture 29–47 %, which the pool has to
        # confirm or refute before anything acts on it.
        "daily_solar_a_w_per_k_cop": _number(
            getattr(daily, "a_w_per_k_cop", None)
        ),
        "daily_solar_b_m2_cop": _number(getattr(daily, "b_m2_cop", None)),
        "daily_solar_cop_lambda_wh_per_cop": _number(
            getattr(daily, "cop_lambda_wh_per_cop", None)
        ),
        "daily_solar_cop_lambda_t_stat": _number(
            getattr(daily, "cop_lambda_t_stat", None)
        ),
        "daily_solar_cop_days": _number(getattr(daily, "cop_days", None)),
        # The applied wind term, not the local fit's verdict: with no usable
        # local pair it rests on the fleet prior alone (switched on by the
        # user), so a non-zero ``wind_c`` no longer implies a pair was held.
        # Whether a pair supplied it is read from the pair columns, not the
        # ``*_valid`` flags: a stable winter pair refused for significance is
        # evidence with ``daily_wind_winter_valid`` false.
        "wind_c": _number(getattr(snapshot, "wind_c", None)),
        # The only term that reads the outcome, and the only one whose *size
        # over days* is a verdict: it carries whatever offset the proportional
        # room loop leaves, so a row shows both the cause (`room_error_*`) and
        # the correction.
        "room_integral_c": _number(getattr(snapshot, "room_integral_c", None)),
        # v25: where the baseline's numbers came from, which decides whether an
        # extrapolation question is answerable at all. A frozen baseline carries
        # no learning window, so `climate.outdoor_min_c/max_c` and the two
        # counter fields that depend on them are null — see the schema note.
        "baseline_source": _baseline_source(baseline, snapshot),
        # Which bound bit, and whether the clamp was structural. A count per
        # side answers the pool's question ("the warm end sits on the pump's
        # floor" vs "the cold end wants more than its maximum") without a knot
        # vocabulary in the export.
        "clamped_floor_points": _point_count(
            getattr(snapshot, "clamped_floor_points", None)
        ),
        "clamped_ceiling_points": _point_count(
            getattr(snapshot, "clamped_ceiling_points", None)
        ),
        "floor_pinned_points": _point_count(
            getattr(snapshot, "floor_pinned_points", None)
        ),
        "near_floor_points": _point_count(
            getattr(snapshot, "near_floor_points", None)
        ),
    }


#: Curves-side counters: how often the installation actually lived with a
#: clamped or extrapolated knot, and how often the table changed. Counts only —
#: the pool needs a rate, never a log of when. ``days_clamped`` deliberately
#: excludes a warm end pinned on the pump's floor: that clamp is structural and
#: would otherwise fire on every mild day at every installation.
#: ``days_extrapolated`` counts a day the weather reached a knot no trim can
#: indicate anything at — more than ``TRIM_MAX_DISTANCE_C`` outside the span of
#: the measured buckets — so the frozen table stands in for a measurement. Not
#: a day outside the baseline's learning window, which is frozen at activation
#: and therefore a calendar figure.
#: ``days_at_curve_end`` is their **union**, not their sum: one day can be both
#: (a clamped knot and an extrapolated one), and only the union answers "how
#: often did the curve leave its measured range at all".
COUNTER_KEYS: tuple[str, ...] = (
    "since",
    "reverts",
    "trim_updates",
    "days_clamped",
    "days_extrapolated",
    "days_at_curve_end",
)


def counters_summary(coordinator: Any) -> dict[str, Any] | None:
    """The curve's counters for the pooled questions, or ``None`` without a curve coordinator."""
    counters = getattr(coordinator, "counters", None)
    if not isinstance(counters, Mapping):
        return None
    payload = {
        key: (
            _short_string(counters.get(key))
            if key == "since"
            else _number(counters.get(key))
        )
        for key in COUNTER_KEYS
    }
    # Why, not just how often. The codes are a fixed set, so the block stays
    # counts and never a log; an absent code is zero, which is what makes
    # "this installation never reverted on a write" expressible at all.
    reasons = counters.get("revert_reasons")
    if not isinstance(reasons, Mapping):
        reasons = {}
    payload["revert_reasons"] = {
        code: int(_number(reasons.get(code)) or 0) for code in REVERT_REASONS
    }
    return payload


def room_gain_summary(coordinator: Any) -> dict[str, Any]:
    """The room gain in three parts, with the evidence behind the measurement.

    **configured** is the pump's own ``room_comp_factor``, **applied** is what
    the deviation correction uses (the factor when it is usable, else the fit)
    and **fitted** is a measurement: the active-hour slope when one exists —
    the only clean one on an install that never runs Auto — otherwise the
    Auto-hour fit. ``valid`` and ``notes`` say whether the measurement passed
    its gates, so a dump can be weighed instead of trusted.
    """
    applied_source = _metric_key(getattr(coordinator, "_room_gain_source", None))
    active = getattr(coordinator, "_room_gain_active", None)
    if active is not None:
        fitted = {
            "c_per_c": _number(getattr(active, "gain_c_per_c", None)),
            "source": _metric_key(getattr(active, "source", None)),
            "window": "active",
            "valid": bool(getattr(active, "valid", False)),
            "notes": _note(getattr(active, "notes", None)),
            "hours": _number(getattr(active, "hours", None)),
            "buckets": _number(getattr(active, "buckets", None)),
            "r2": _number(getattr(active, "r2", None)),
            # The standard error (and its t) is what lets a borderline estimate
            # be weighed instead of discarded: a low R² with a tight interval is
            # still evidence, and the pool should decide rather than the gate.
            "std_err_c_per_c": _number(getattr(active, "std_err_c_per_c", None)),
            "t_stat": _number(getattr(active, "t_stat", None)),
            "leave_one_out_c_per_c": _number(
                getattr(active, "leave_one_out_c_per_c", None)
            ),
            # How old the measurement is, as a **duration** and not the epoch the
            # diagnostics carry: the export never contains a timestamp finer than
            # a date, and the precedent is `trim_cap_days`. Without it the pool's
            # identity check weighs a fresh configured factor against a
            # measurement that may be days old.
            "age_hours": _number(
                measured_age_hours(
                    getattr(active, "measured_at", None), dt_util.utcnow().timestamp()
                )
            ),
        }
    else:
        fitted = {
            "c_per_c": _number(getattr(coordinator, "_room_gain_fitted", None)),
            "source": _metric_key(
                getattr(coordinator, "_room_gain_fitted_source", None)
            ),
            "window": "auto",
            "valid": getattr(coordinator, "_room_gain_fitted", None) is not None,
            "notes": "",
            "hours": None,
            # The Auto fit's own age, same meaning as the active branch's:
            # hours since it was measured. Null only when no fit was stored
            # or the stored fit predates the stamp (a legacy store restores
            # the slope without a date rather than inventing one).
            "age_hours": _number(
                measured_age_hours(
                    getattr(coordinator, "_room_gain_fitted_measured_at", None),
                    dt_util.utcnow().timestamp(),
                )
            ),
            "buckets": None,
            # v28: the Auto fit's own evidence, stored beside its slope.
            # Until now these were always null in this branch, so an Auto
            # cross-check could not be weighed the way an active-hour
            # measurement can. `None` when no fit was stored.
            "r2": _number(getattr(coordinator, "_room_gain_fitted_r2", None)),
            "std_err_c_per_c": _number(
                getattr(coordinator, "_room_gain_fitted_std_err", None)
            ),
            "t_stat": _number(getattr(coordinator, "_room_gain_fitted_t_stat", None)),
            "leave_one_out_c_per_c": None,
        }
    return {
        "configured_c_per_c": _number(getattr(coordinator, "_room_gain_factor", None)),
        "applied_c_per_c": _number(getattr(coordinator, "_room_gain", None)),
        "applied_source": applied_source,
        "fitted": fitted,
    }


def fitted_summary(snapshot: Any) -> dict[str, Any]:
    """Identified envelope figures from the efficiency snapshot."""
    if snapshot is None:
        return {key: None for key in FITTED_EFFICIENCY_KEYS}
    # The EU label's unit is derived, not stored: ηs follows from the SCOP, and
    # the class from ηs, so the two can never drift apart.
    derived: dict[str, Any] = {}
    for suffix, scop_key in (("", "scop_total"), ("_90d", "scop_total_90d")):
        eta_s, eu_class = eu_label(getattr(snapshot, scop_key, None))
        derived[f"eta_s_percent{suffix}"] = eta_s
        derived[f"eu_class{suffix}"] = _short_string(eu_class)
    components = getattr(snapshot, "efficiency_health_components", None)
    components = components if isinstance(components, Mapping) else {}
    for key in HEALTH_COMPONENT_KEYS:
        derived[f"efficiency_health_{key}_score"] = _number(components.get(key))
    return {
        key: (
            _boolean(getattr(snapshot, _SNAPSHOT_ATTRIBUTE.get(key, key), None))
            if key in BOOLEAN_EFFICIENCY_KEYS
            else _short_string(
                getattr(snapshot, _SNAPSHOT_ATTRIBUTE.get(key, key), None)
            )
            if key in SHORT_STRING_EFFICIENCY_KEYS
            else _number(getattr(snapshot, _SNAPSHOT_ATTRIBUTE.get(key, key), None))
        )
        if key not in derived
        else derived[key]
        for key in FITTED_EFFICIENCY_KEYS
    }


async def async_build_summary(hass: HomeAssistant) -> dict[str, Any] | None:
    """Build the summary for the configured entry, or ``None`` when unset.

    Shared by the service and the download view, so the written file, the
    service response and the download cannot drift apart.
    """
    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime = getattr(entry, "runtime_data", None)
        coordinator = getattr(runtime, "coordinator", None)
        if coordinator is None:
            continue
        device_id = getattr(coordinator, "device_id", None)
        data = coordinator.data if isinstance(coordinator.data, dict) else {}
        values = data.get("values") if isinstance(data.get("values"), dict) else {}
        efficiency = getattr(runtime, "efficiency_coordinator", None)
        observed = await observed_outdoor_span(hass, device_id)
        self_calibration = (
            coordinator.fan_adapt_self_calibration_summary()
            if hasattr(coordinator, "fan_adapt_self_calibration_summary")
            else {}
        )
        vent_summary = (
            coordinator.fan_adapt_vent_summary()
            if hasattr(coordinator, "fan_adapt_vent_summary")
            else {}
        )
        duty_summary = (
            coordinator.fan_adapt_duty_summary()
            if hasattr(coordinator, "fan_adapt_duty_summary")
            else {}
        )
        return build_summary(
            version=VERSION,
            transport=transport_kind(coordinator),
            device=(
                device_metadata(hass, str(device_id), entry.entry_id)
                if device_id
                else None
            ),
            values=values,
            fan_adapt={
                "enabled": getattr(coordinator, "fan_adapt_enabled", False),
                "base_pct": getattr(coordinator, "fan_adapt_base_pct", None),
                "ceiling_pct": getattr(
                    coordinator, "fan_adapt_ceiling_setting_pct", None
                ),
                "model": (
                    coordinator.fan_adapt_model_summary()
                    if hasattr(coordinator, "fan_adapt_model_summary")
                    else None
                ),
                "step_effect": self_calibration.get("step_effect"),
                "rpm_guard": self_calibration.get("rpm_guard"),
                "vent": vent_summary,
                "duty": duty_summary,
            },
            curve=getattr(runtime, "curve_coordinator", None),
            efficiency=getattr(efficiency, "data", None),
            observed_outdoor=observed,
        )
    return None


class QvantumSummaryView(HomeAssistantView):
    """Serve the opt-in summary as a download, for logged-in users only."""

    url = SUMMARY_URL
    name = "api:qvantum:summary"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        """Return the same payload the service writes, as an attachment."""
        summary = await async_build_summary(request.app["hass"])
        if summary is None:
            return web.json_response(
                {
                    "exception": "not_loaded",
                    "details": "The Qvantum integration is not set up",
                },
                status=404,
            )
        return web.json_response(
            summary,
            headers={
                "Content-Disposition": f'attachment; filename="{SUMMARY_FILENAME}"'
            },
        )


def build_summary(
    *,
    version: str,
    transport: str,
    device: Any = None,
    values: Mapping[str, Any] | None = None,
    fan_adapt: Mapping[str, Any] | None = None,
    curve: Any = None,
    efficiency: Any = None,
    verdicts: Mapping[str, Any] | None = None,
    generated_on: str | None = None,
    observed_outdoor: tuple[float | None, float | None] | None = None,
) -> dict[str, Any]:
    """Assemble the exportable summary.

    ``generated_on`` is a **date**, not a timestamp: the time of day plus a
    temperature series is more identifying than it needs to be, and no question
    in the pool needs it.
    """
    return {
        "schema_version": SUMMARY_SCHEMA_VERSION,
        "integration_version": _short_string(version) or version,
        "generated_on": generated_on or date.today().isoformat(),
        "transport": transport,
        "device": device_summary(
            device, values or {}, curated_payload=transport == TRANSPORT_CLOUD
        ),
        "plant": plant_summary(values or {}, fan_adapt),
        "climate": climate_summary(curve, observed_outdoor),
        "curve": curve_summary(curve),
        "counters": counters_summary(curve),
        "fitted": fitted_summary(efficiency),
        "verdicts": dict(verdicts or {}),
    }
