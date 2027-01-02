# Anonymous summary sharing (opt-in)

The adaptive curve raises questions that a single installation cannot answer:

* does the pump's own `room_comp_factor` equal the room-gain slope fitted on the
  house, across pumps and building types?
* how often does the cold end of the learned curve actually bite — clamped, or
  reached where no trim can indicate anything (beyond the trims' reach)?
* is a warm-end knot pinned at the pump's minimum supply a general problem or one
  house's quirk?

Half a year of one installation's data can suggest an answer; only several
installations can settle it. This page describes exactly what is shared, how it
is stored, and how to take it back.

## Consent

Nothing is sent unless you answered **"Bidra"**. The question is a repair issue
raised once, after a week of use, with two one-click answers.

* Declining is remembered; the question is not asked again.
* The answer can be changed at any time in **Settings → Devices & services →
  Qvantum → Configure → "Share anonymous operating data"**. Only a *changed*
  value is recorded, so opening the options for another setting never decides
  for you.
* The adaptive curve never depends on it: refusing changes nothing about how the
  integration works.
* The consent lives in `qvantum.telemetry.<entry_id>` in `.storage`, together
  with the installation token. Removing the config entry removes both
  (`async_forget`).
* The question is the fixable issue `telemetry_consent`, raised once after
  `PROMPT_AFTER_DAYS` (7) of use — existing installs are covered because the
  clock starts on the first start with this version.

## What is sent

One POST at most every five days, containing the same payload as
`qvantum.export_summary` plus the installation token in the request body only.
The complete field list:

| section | fields |
|---|---|
| device | manufacturer, model, firmware (**the display component only** — the cloud also reports two component builds, `display/cc/inv`, and Modbus has no register for them, so the export keeps the part both transports produce; device metadata, never user data). `model` is empty on local Modbus: the pump reports serial and firmware only. `family` (QE/QA/QH/QG) is the model prefix when the cloud reports one, and otherwise inferred from the metrics the pump **answered** on a full payload — never from a curated (cloud) payload, whose fixed name list is not evidence (schema 24; in v22/v23 a key in the payload counted as an answer); `capabilities` carries the evidence (`air_side`, `ventilation`, `fan`, `compressor_units`, `brine`). A family is `null` when nothing distinguishes it — never guessed. The number in the model name (QE-4/QE-6, QA-9/QA-15, QG-14) is nominal heating output, not a sensor reading, and is not inferred. **A question about one family is a pool question.** ``family`` exists from schema 22; before it, the ``model`` prefix is the fallback, and a row with neither is `null` (local Modbus reports no model string). Measured 2026-12-03 answering "does QA+QH report `dhw_standing_loss`?": QE 12/12, QG 1/1, **QA 5/5** installations carried a value, and 13 rows stayed unknown for lack of a model string — enough to settle it without access to the hardware |
| plant | `sensor_mode` (the register integer on both transports — the cloud's `bt2` / `ext_room_sensor` names are normalised in the export), `room_comp_factor`, curve type, `indoor_temperature_offset`, tap-water start/stop, `stop_heating`, the pump's own supply limits (read on both transports; the cloud's curated `/settings` list does not carry them, so the client fetches `min_supply`/`max_supply` with the metrics and aliases them), and the ventilation side — `fan_speed_2` (holding 69, the register the firmware actually uses as its base in `normal` mode), `fanspeedselector`, and `fan_adapt` (`enabled`/`base_pct`/`ceiling_pct`/`model` from schema 36; `step_effect`/`rpm_guard` from schema 37): whether the integration's adaptive fan regulation held `fan_speed_2`, the commissioned base it captured, the persisted user ceiling (null when never set), `model` = `{valid, n, residual_sd, r2}` — the health of the per-installation BT15 feed-forward fit (coefficients stay local) — `step_effect` = `{source, trials_n, estimate_c}` and `rpm_guard` = `{from_model, max_rpm_delta}`; from schema 38 `duty` = `{active_min_24h, above_base_min_24h}` and `vent` = `{flow_m3h, vent_w_per_k, delta_k, coverage_h}` |
| climate | the **baseline window's** outdoor span (7 days, when the baseline was learned) and its heating hours with `corrected` (v28: whether the last attempt applied its correction — the hours count attempts either way), plus the 30-day span the installation actually ran in (`observed_outdoor_min_c` / `observed_outdoor_max_c`, from the recorder's BT1 statistics) |
| curve | both sides of the load term's input (`load_power_mean_w`, `load_power_mean_electrical_w`) with the `load_power_coverage_hours` behind them — the term refuses a thermal mean below 1.5× the compressor's input, so the pair is what says whether it was silent on a healthy counter or on a biased one; the trim layer (`trim_max_abs_c` — how close the largest trim is to the cap — and `trim_cap_days`, how long the oldest capped one has been capped, a duration rather than the diagnostics' date), room gain grouped as `configured` / `applied` / `fitted`, with `window`, `valid`, `notes`, evidence hours, standard error (with `t`), leave-one-out swing and `age_hours` — the measurement's age as a **duration**, not the diagnostics' epoch, because the identity check weighs a fresh configured factor against a measured slope that survives failed refits and can be days old; readiness `median_abs_c` **and** the signed `median_c`, `p95_abs_c`, `window_hours` and the room error over the same window (`room_error_median_abs_c`, the **signed** `room_error_median_c`, and `room_error_p90_abs_c`) — plus the `blocker` that says whether the gate failed or was never assessed (while the curve writes the readiness figures are `null` and `blocker` is `active`, because the deviation is then our own trims; while the pump runs a user-defined table we did not author — `plant.curve_type_heating` 1 with the curve not writing — they are `null` and `blocker` is `user_defined`, because the deviation is then our baseline minus somebody else's curve); the solar model (`a`, `b`, trust, days — the hourly `b` keeps its value while `trust` is 0 when it misses the t ≥ 2.5 gate, so the pair is not a bug), the day-block model's evidence (`daily_solar_t_stat`, `daily_solar_r2`, `daily_solar_valid`, `daily_solar_notes`: which gate refused it) with the applied fit's own slope and intercept (`daily_solar_a_w_per_k`, `daily_solar_c_w`, v25 — the pair a comparison against `fitted.heat_loss_w_per_k` needs), the **four-column pair** for a window whose aperture was refused on sign or size (`daily_solar_a_w_per_k_4col`, `daily_solar_b_m2_4col` — reported, never applied: the wind fit runs only after the aperture gate, so without it a negative `b` can never be examined), and the wind column of the same day balance (identified `w` in W/K per m/s, its `t`, the evidence hours *and days* behind it, the gate that refused it — `daily_wind_notes`, schema 24 — and whether its gates let it act); **v23** adds the two day-balance diagnostics, both reported and never applied — `daily_wind_winter_*` (the same interaction fitted **without** the GHI column, so `w` can be identified where the aperture cannot: wind evidence needs ΔT ≥ 15 K and the aperture needs day-to-day GHI variation, which are near-disjoint in a Nordic winter; from schema 24 `daily_wind_winter_notes` names the gate that refused it) and `daily_solar_*_cop*` (the same balance with the pump's daily COP as a fourth column, which moves `a` from −10.4 to +93.9 W/K against an independently identified 89.5 W/K envelope loss and `b` by 29–47 % — which is why `daily_solar_b_m2` and the applied table come from the three-column fit alone); the **comfort band share** (`comfort`, v32: `band_c`, `share_under` %, `hours_under`, `hours_total`; null when the window has <24 usable hours or no target), the **internal-gain profile** (`internal_gain`, v31: valid/sample_days/t_max/`buckets_c`/applied_max_c/room_gain_c/stale/ghi_excluded_hours/enabled — learned even while the opt-in term is off; from **v33** `buckets_c` is 24 hourly buckets of the local day, at v31/v32 it was eight 3-hour block means), the **room-error integral** (`room_integral_c`, always `≤ 0`, `0` in shadow — the one term that reads the house's outcome, so its size over days says how large an offset the proportional room loop leaves), and the two preconditions behind a `ready` row — `writable` (can this transport write the pump at all?) and `ready_issue_declined` (did the user answer "not now"?), because the readiness invitation is only raised where the curve can write, so `ready: true` in shadow alone cannot separate "never asked" from "declined" from "asked and waiting"); **v25** adds `baseline_source` (`learned`/`frozen`), the clamp split by bound (`clamped_floor_points`, `clamped_ceiling_points`) and the two structural states beside it (`floor_pinned_points`, `near_floor_points`) — all counts, so a row says which end of the table wants to leave the pump's supply limits and whether that is something a user can change); **v26** adds `daily_solar_trust_provisional` — the t-only shrinkage that sits beside the applied `trust`, reported and never applied, `null` when the window never reached a fit) |
| fitted | heat-loss coefficient (W/K), time constant (h), thermal mass (kWh/K), **the compressor and element counters per heating degree-hour** (`electricity_per_degree_hour_wh`, v25 — the pool's comparison metric; the standby floor is not in those counters, and it is not the heat-per-degree-day figure beside it), DHW standing loss (**kWh/day at a 40 K tank-to-ambient difference**, not the raw figure, with `reference_delta_k`, `loss_w_per_k`, the newest window's evidence and the count it rests on — `dhw_standing_episodes`, `dhw_standing_hours`), cycling (`compressor_starts_per_hour` per running hour over 24 h, net of
defrost restarts from v29) with its subtrahend `defrosts_24h`, per-compressor-unit
activity for a two-unit QG from v30 (`ep10_compressor_hours_30d` /
`ep10_compressor_rpm_mean_30d`, and the `ep11_` twins — active hourly buckets over
the 30-day window and their mean rpm), SCOP over the 30-day window **and** over the 90-day one (`scop_total_90d` — the health grade reads the 30-day figure, so the longer window is what separates a shoulder-season row from a poor installation), **the four counter deltas that ratio divides** (`scop_heating_kwh`, `scop_dhw_kwh`, `scop_compressor_kwh`, `scop_additional_kwh`), **the compressor's own COP implied by those deltas** (`scop_compressor_implied`) with a `scop_compressor_implied_flag` that is set to `low`/`high` only when the four deltas cannot have produced that pair (≤ 1.0, or ≥ 6.0 — the identity bound `heat ≤ 6 × compressor + element`, lowered from 8.0 on 2026-12-09: past it the counters contradict each other whatever a machine could do, while a merely high figure stays unflagged) — an identity check, so a counter pair that contradicts itself is visible in the row instead of inferable (four rows implied 10.01, 6.02, 1.15 and 0.83 on 2026-12-02) — auxiliary-heat share, **`compressor_counter_stalled`** (a flat counter reads as 0.0 by design, so the compressor's own speed is the second signal that separates a stalled counter from an idle window; `null` when either input is missing), **`cycling_counter_stalled`** (v27: the run-time counter is flat while the compressor's energy counter moved; the cycling fields are then `null`, while a genuinely idle day keeps `0 h`/`0 %`; `null` when no usable cycling series or energy window exists), health grade **and its three component scores** (`efficiency_health_scop_score`, `_aux_share_score`, `_cycling_score` — the letter is their weighted mean, so the weight can be re-scored from a row; the SCOP component is withheld, and its score `null`, when `scop_compressor_implied_flag` says the counter pair contradicts itself), and the **coverage** behind each window (`scop_coverage_days`, `scop_coverage_days_90d`, `building_coverage_days`, plus `efficiency_health_coverage` below 1 when a component was missing or withheld) — without them a SCOP over seven scattered days reads exactly like one over thirty |
| counters | curve reverts **and their per-code split** (`revert_reasons`: `switched_off`, `write_failed`, `write_not_applied`, `points_unverified`, `point_not_stuck`, `writes_disabled`, `no_device_id`, `table_invalid`, `pump_left_user_defined`, `other` — the total says how often, the code says why; from v27 the total also includes a demotion because the pump left User defined; from v36 a manual switch-off is counted under `switched_off` only and not in the total), trim updates, days with an actionable clamped or an extrapolated knot **and their union** (`days_at_curve_end` — a single day can carry both, so the two counts cannot be added; from v25 only the knots the forecast can reach count, and from v26 an extrapolated day means the weather reached a knot beyond the trims' own reach (`TRIM_MAX_DISTANCE_C` outside the measured span), not a knot outside the baseline's learning window — so neither field is `null`), and the date the counters were reset at — populated on every transport that can
run the curve, since the coordinator exists wherever the pump's settings can be
written |
| verdicts | reserved for derived analysis results (currently empty) |

It **never** contains: entity ids or names, coordinates, energy totals,
schedules, sensor identities, raw series, or a timestamp finer than a date. The
payload is built by whitelist in `summary.py`, and `tests/test_summary.py`
asserts the result carries no identifiers.

The `counters` block is counts, never a log of when: curve reverts, trim updates
and the days a clamped or extrapolated knot was lived with, plus the date the
counters were reset at. `days_at_curve_end` is the **union** of the two day
counts, not their sum: one day can have a clamped knot at one end and an
extrapolated one at the other, so adding them double-counts — measured on a live
install 2026-11-28, 8 + 8 days inside an 8-day window. A day counts only when
the knot was within the forecast's reach (v25), and from v26 it counts as
**extrapolated** when the weather reached a knot no trim can indicate anything
at — more than `TRIM_MAX_DISTANCE_C` outside the span of the measured buckets,
the same boundary `trim_residuals` damps to zero against — so the frozen table
stands in for a measurement. It is deliberately not
"outside the baseline's learning window": that window is frozen at activation,
so a winter moves outside it however the design behaves (the table is 60 K wide
and no installation observes more than ~25 K of it). Neither counter is `null`
any more — a frozen baseline answers the new question, and absence of evidence
marks no day; `curve.baseline_source` says whether a window was ever learned.

## `SUMMARY_SCHEMA_VERSION`

This number is the pool's grouping key, so it moves for **a new field, a removed
field, and a field whose meaning changed** — the third is the one that gets
forgotten. Re-normalizing an existing figure is exactly that: v6 marks
`dhw_standing_loss` as a coefficient quoted at a fixed tank-to-ambient difference
(identified volume) instead of the raw daily figure at whatever tank temperature
its window saw, because two such readings pool side by side and neither is
comparable to the other. When a derived metric changes semantics, bump the
version **in the same PR** and say in the constant's comment what changed and
why; a test pins the floor so a silent revert cannot pass.

**Only a version that has shipped needs superseding.** The number exists to keep
two meanings out of one pool key, so a version that no release has carried has no
rows to protect: further schema-shaped changes on `main` before the next release
edit the current number in place and append to its comment instead of bumping
again. Decide from the **tags**, not `manifest.json` — a pre-release does not bump
the manifest, so it names the last stable version while a newer pre-release is
already in users' hands:

```bash
git tag --sort=-creatordate | head -3
git show <tag>:custom_components/qvantum/summary.py | grep SUMMARY_SCHEMA_VERSION
```

A **pre-release counts as shipped**, because its users upload rows the moment it
is installed. v9 added
`daily_wind_evidence_days` beside `daily_wind_cold_hours`: the wind gate wants
cold+windy hours **and** the days carrying them, and a row reporting only the
hours cannot separate "200 h on four days" (refused) from a window with no
evidence at all.

v10 adds the **evidence** behind the two readiness questions, because v9 could
report that a model was invalid but not why: the day-block model's `t_stat`,
R², `valid` and `notes` (an invalid model zeroes `b` and `trust`, so "the gate
is too strict" and "there is nothing to identify yet" looked identical); the
readiness `blocker` and `window_hours` (a median failure, a window that never
had the coverage to be judged, and `active` — the gate not assessed because the
curve writes — are three different answers); the signed `median_c`
beside the absolute one (a constant offset and noise around zero share a median
absolute value and need opposite answers); and the room error over the same
window (readiness compares against the pump's target, which carries the room
term, so a deviation cannot be weighed without it).

v11 adds `scop_total_90d` beside `scop_total`. The health grade is built from
the 30-day figure while `SCOP_WORST`/`SCOP_BEST` in `plant_analytics.py` are
documented as a *seasonal* range, so a shoulder-season row and a genuinely poor
installation produce the same letter. The pool could not tell them apart without
the longer window in the same row; the number already existed as an attribute on
the SCOP sensor, and the export is what makes it poolable. The longer window is
there to be **read beside** the letter, not to compute it: on the first 15 pooled
pairs it is lower in 11, and switching the grade to it would lag a fix by three
months and leave every installation younger than that without a letter
(`docs/derived-metrics.md`).

v11 also adds `counters.revert_reasons`, the per-code split of `reverts`. The
total already said how often an installation was kicked out of active control;
it could not say whether that was a transport failure, a pump rejecting a write,
a table we computed wrong or a user switching control off — four different
fixes, and the reason only ever existed in the installation's own log. The codes
are a fixed set (`REVERT_REASONS` in `const.py`), so the block stays counts and
never a log, and an absent code is exported as zero rather than omitted.

### Bumping, or editing in place

A version that **no release has carried** is edited in place — the new fields join
it and the constant stays put. A version a release (stable **or pre-release**) has
carried is bumped. The check is the tags, not `manifest.json`: a pre-release does
not bump the manifest, so it names the last stable version while a newer
pre-release is already in users' hands.

Worked example: v19 was merged for the load-term means on 2026-11-25 with no
release behind it (stable carried 16, the pre-release 18), so the fan settings
below joined v19 rather than becoming a v20 — and the fixture row was
regenerated in the same PR.

`curve.air_delta_mean_k` is the evaporator's air-side temperature drop over the
**same window** as the two load-term means, so a row yields the air-side
contribution `(P_thermal − P_elec) / P_elec` — the figure that separates a pump
starved of air (blocked filter, low fan, a ducted installation) from a house that
is simply hard to heat, and it needs **no assumed airflow**. It is withheld on the
ground-source family, where `BT14`/`BT15` are water rather than air — identified
by the per-compressor-unit block on Modbus and by `device.model` (`QG…`) on the
cloud, because neither transport carries both.

`plant` also carries the ventilation side: `fan_speed_2` (holding 69,
`fan_speed_reduced` — the register the firmware actually uses as its base in
`normal` mode) and `fanspeedselector`, which says whether that number was in
force. Pooled against `fitted.scop_total` they answer the air-side question a
single installation cannot: does a pump's SCOP depend on the ventilation it runs
at? `fan_normal` (holding 70) is deliberately **not** exported — it stayed at 60
while the fan ran at 75, so its meaning in `extra` mode is unverified, and the
pool question can be asked of `normal` rows alone. `fan_adapt` (schema 36)
travels beside it: while the regulation is active the exported `fan_speed_2`
is an integration-stepped value, and the block says so with the captured base.
`fan_adapt.model` = `{valid, n, residual_sd, r2}` reports the health of the
per-installation BT15 feed-forward fit (gates: n ≥ 240, ≥ 3 days, residual
sd ≤ 1.5 K, R² ≥ 0.6, age ≤ 7 days); the coefficients are not exported.
From schema 37 the block also carries the self-calibration state:
`step_effect` = `{source, trials_n, estimate_c}` — whether the feed-forward
step-effect lift came from the installation's own confirmed/reverted trials
(`learned`) or the QE-6 prior (`prior`), how many trials are stored
(bounded 40) and the estimate in K — and `rpm_guard` = `{from_model,
max_rpm_delta}` — whether the rpm confounder guard's tolerance comes from the
valid model's own rpm slope (bounded 10–200 rpm) or the 50 rpm fallback.
From schema 38 the block also carries evaluation data for the fleet:
`duty` = `{active_min_24h, above_base_min_24h}` — how long the regulation was
active in the last 24 hourly buckets (compressor running in heating or DHW
with adaptive fan enabled, excluding defrost/settle) and how much of that time
the fan sat above the commissioned base; and `vent` =
`{flow_m3h, vent_w_per_k, delta_k, coverage_h}` — the per-installation
ventilation-flow estimate from the steady-heating evaporator heat balance
`rho_cp * flow * (BT14 - BT15) = heatingenergy_rate - compressorenergy_rate`
on QE heating polls with the compressor turning, no defrost/settle and no
immersion demand (rho_cp = 1206 J/m³K; all four null below the 30-minute
coverage gate; `vent_w_per_k` is the ventilation heat-loss coefficient in
W/K, directly comparable to `fitted.heat_loss_w_per_k`). Evaluation only —
nothing in the fan control loop reads either block.

### Fixtures move with the schema

`tests/data/pool_rows.json` holds one row per interesting generation (its keys
are the list, so there is no snapshot here to drift), and `tests/test_pool_rows.py`
compares the current one against the live export block by block. **A bump therefore needs a fixture row**, and the
test fails until it exists: two shapes wearing one version number is exactly what
the pool cannot detect on its own, so the contract is enforced in CI instead.

The older rows are real pool rows with the per-installation pseudonyms removed
(`install_token`, `key`, `generated_on`); the current one is generated from the
suite's own builder, so it carries no user data at all. A block that did not exist
yet (`curve` and `counters` before v13/v15) is `null` in those rows, and the
parser test treats missing as missing rather than malformed — which is how the
pool script has to read them too.

v27 also carries `curve.room_error_median_c`, the **signed** median of the
3-day room error. The existing absolute figure says how far the room sat from
target, not which side; the room-compensation indication needs the direction.
A null means the 3-day window had too few usable hours, not zero.

v27 carries `fitted.cycling_counter_stalled`: the one-day compressor run-time
counter was flat while the compressor's energy counter moved. The efficiency
window publishes a flat counter as `0.0` by design, so without this flag a
stalled or missing cycling series looks like a genuine idle day (`0 h`/`0 %`);
when it is `true`, `compressor_run_hours_24h`, `compressor_duty_cycle` and
`compressor_starts_per_hour` are `null`, and a missing series is `null` with
the flag `null`. It is independent of `compressor_counter_stalled`, which
describes the 30-day energy counters. On two-unit QG the run-time counter
behind all three figures advances at roughly half rate (~0.5 h per clock
hour, measured issue #459), so QG duty reads ~half the true on-time and
starts-per-hour ~double — cross-family comparisons of the cycling figures
need that reservation.

v27 also carries `counters.revert_reasons.pump_left_user_defined`: the curve
was demoted because the pump left User defined (someone moved it in the app,
the panel or a cloud profile), not because of a transport or write failure.
The total `reverts` now includes that kick-out, which it did not before; the
other codes are unchanged.

v27 also records a corrected day-block estimator: the intercept column is
each day's joined hours, not a constant 24 h, so `c` is the loss per hour in
the fit itself (`Q = a·ΣΔT + c·hours − b·ΣGHI`). Rows written before v27 can
understate `curve.daily_solar_b_m2` (and `daily_solar_c_w`) on windows whose
days joined fewer than 24 hours, because the standing loss was charged a full
day. No field changes: the same columns now come from the parameterisation
the model always described.

v27 also carries one convention for the t-statistics it exports: a null
`curve.daily_solar_t_stat`, `curve.daily_wind_t_stat` or
`curve.daily_wind_winter_t_stat` **beside a published coefficient** means the
standard error was numerically zero - an exact fit - not an unmeasured
column. A pool query must not filter those rows away on a non-null `t`: they
are the strongest fits the window can carry, and the coefficient is the
evidence.

v27 also names the COP column's coefficient in its real unit:
`curve.daily_solar_cop_lambda_w_per_cop` is `…_wh_per_cop` (the target is a
day's Wh and the COP column is dimensionless, so the coefficient is Wh per COP
unit). A unit correction, not a meaning change, made before v27 shipped. If the
column's *meaning* ever changes, the whole COP block (`a_cop`, `b_cop`,
`cop_lambda`, `cop_lambda_t`, `cop_days`) must be invalidated together: one
coefficient from the old identification beside another from the new is
unreadable.

v28 carries the evidence behind four existing verdicts, all additive and
never applied: `curve.solar_r2_opaque`, the hourly fit's stage-1 quality the
load term gates its demand estimate on (`SOLAR_MIN_R2_OPAQUE`) — exported so
the pool can check that bar fleet-wide instead of against the one measured
installation; `curve.daily_wind_winter_unstable`, whether the winter pair was
refused for instability rather than low significance (the distinction is
load-bearing: an unstable pair never reaches the shrinkage, a t-refused one
still contributes); `climate.corrected` beside `climate.heating_hours`
(whether the last baseline-learn attempt applied its correction — the hours
count attempted hours either way, so a refused fit and an applied one read
identically without it); and the Auto-hour fitted slope's own
`room_gain.fitted.t_stat` / `r2` / `std_err_c_per_c`, which were always `null`
in that branch until now, so an Auto cross-check can be weighed the way an
active-hour measurement already could. `null` there means no fit is stored
(never ran, or was refused and cleared); a `null` t beside a stored slope
with `std_err_c_per_c` 0 is the exact-fit convention, as for the other
t-statistics above. Rows before v28 carry none of these fields.

v29 redefines `fitted.compressor_starts_per_hour`: starts per *running* hour
over the last 24 h, **net of defrost restarts** — the completed-defrosts
delta is subtracted before the division and clamped at zero, because the
defrost counter counts cycle requests and can exceed starts (measured
2026-12-07..14: 210 defrosts against 198 starts, timestamps coinciding). The
raw figure measured the frost-protection cadence and fed the health grade's
cycling component, so comparable rows must not pool rates across the bump:
rows at schema ≤ 28 carry the raw rate. From schema 36 (edited in place before any release carried it) the run-time delta
behind the rate (and behind `compressor_duty_cycle` /
`compressor_run_hours_24h`) is scaled ×2 on two-unit QG, whose input 88
advances at half rate (measured issue #459); rows at schema ≤ 35 carry
the unscaled duty (~half) and starts (~double). `fitted.defrosts_24h` is the
subtrahend beside it, exported with the same rules as the rate (`null` when
the cycling series is unusable or stalled, a measured 0.0 when the counter
never advanced). A missing defrost series subtracts nothing.

v32 adds `curve.comfort`: the comparable comfort figure — `band_c` (0.5 K),
`share_under` (percent of usable hours below the target's ±0.5 K band),
`hours_under` and `hours_total`. The block is `null` when the window holds fewer
than 24 usable hours or the target is missing; raw K·h and the night/day split
stay local because the window is cut at every setpoint change.

v33 changes the meaning of `curve.internal_gain.buckets_c`: the profile is now
24 hourly buckets of the local day (one per hour, room kelvin, null where an
hour failed its gates) instead of eight 3-hour block means, and the term
applies the current hour's bucket with a one-hour lead (`max` of the current
and next hour's bucket). Rows at schema ≤ 32 carry the eight block means under
the same key; the list length (24 vs 8) tells the generations apart, and a
consumer must not pool the two as one quantity.

v34 changes what a non-zero `curve.wind_c` may be read as: switched on, it
now rests on the fleet prior alone when the house holds no usable local pair
(before, a non-zero `wind_c` implied a pair supplied the coefficient through
the shrinkage; the prior itself was re-pooled in the same change — see
`docs/heating-curve.md` for the figure). The field still carries the applied
term's contribution; which fit supplied it is read from the `daily_wind_*` pair
columns, not the `*_valid` flags, which are false for a stable pair refused on
significance exactly as they are for prior-alone. v33 already shipped
(2026.12.14), so the meaning change is a bump, not an edit in place.

v36 narrows `counters.reverts` to kick-outs: a manual switch-off is still
counted under `counters.revert_reasons.switched_off` but no longer in the
total, which had mixed the user's own decision with the integration being
thrown out of active control. Schema 35 shipped in 2026.12.16 with the old
meaning, so this is a bump, not an edit in place; a v36 row's `reverts` is not
comparable with earlier rows that included manual switch-offs. The total now
equals the sum of `revert_reasons` minus `switched_off`.

v35 re-bases `curve.wind_c`: the relative wind coefficient divides `w` by the
identified envelope loss (`fitted.heat_loss_w_per_k`) where efficiency has one,
else the day-block fit's own `a`, and the fleet prior is re-pooled over the same
seven winter pairs to 1.94 ± 0.46 %/ms (t 4.22; the earlier 2.81 %/ms divided
by each fit's collinear `a`, which sits well below the identified loss — five
of eight winter pairs at 0.30–0.73 of it). The field still carries the applied
term's contribution, but its value basis is not comparable with schema 34 rows:
the measured install moved up to eight-fold. Schema 34 shipped in 2026.12.15,
so this is a bump, not an edit in place.

v31 adds `curve.internal_gain`: the internal-gain profile learned from the last
30 days (heating hours, GHI ≤ 20 W/m²) even while the opt-in term is off —
`valid`, `sample_days`, `t_max`, `buckets_c` (from v33: 24 hourly buckets in
room kelvin, null where an hour failed its gates; at v31/v32: eight 3-hour
blocks), `applied_max_c` (`min(1.5, max(bucket) · room_gain_c)`), `room_gain_c`,
`stale` (older than 48 h), `ghi_excluded_hours` and `enabled`. All fields are
nullable: no profile yet (a fresh install or a calibration that could not read
the recorder) exports null rather than a zero, so the pool can measure
identifiability across installations before the term is switched on.

v30 carries the per-compressor-unit activity of a two-unit QG, additive and never
applied: `fitted.ep10_compressor_hours_30d` / `ep11_compressor_hours_30d` (hourly
buckets in the 30-day SCOP window in which that unit's mean speed was above zero)
and `ep10_compressor_rpm_mean_30d` / `ep11_compressor_rpm_mean_30d` (the mean of
those hourly means, rpm). They were added to answer one open question:
whether the legacy `compressorenergy` counter (single register pair,
inputs 95/96) sums both units. Measured on a QG-14 with hourly per-unit
data (issue #459, 2026-12-29): it does — only-EP10 hours average 0.47 kWh/h,
only-EP11 0.50, both units 1.27, near-equal least-squares weights. The two
pool rows that motivated the question (implied compressor COP 7.0 and 9.7
when first measured) remain counter-pair anomalies — most likely
`heatingenergy` over-read on those installations — not a split counter.
The same dataset shows the legacy run-time counter advancing ~0.5 h per
clock hour on QG, so the duty/starts figures carry that reservation (see
the v27 cycling note). `null` when the optional block was not answered (single-unit QG, other
families, cloud) or no hour fell in the window; `0.0` hours is a measured idle
window, not missing.

v26 carries `curve.daily_solar_trust_provisional`: the shrinkage the day-block
t-gate **alone** would have applied (`t²/(t² + 4)`), beside the applied `trust`
that is 0.0 on every refused window. Additive and never applied — `valid`,
`b_m2`, `solar_c` and every written point are unchanged; `null` means the
window never reached a fit, which is not the same reading as a computed 0. The
pool needs it to answer whether an aperture stabilises before any of it may
act. Measured 2026-12-08: 11 of the 12 mature day-block windows were refused,
and one installation flipped its aperture's sign and size across releases
(+10.21 → −2.61 → −5.25 → −5.09 → −8.39 m²) with no change to the fit code in
those intervals, so the standard error (2–12 m², `b/t`) is the number to watch.

v25 makes the curve's end a measurement of the installation's **operation**
rather than of the table, and splits it so a row can say which end bit. From v25
`counters.days_clamped` and `days_extrapolated` count only the knots the
forecast (or the measured outdoor reading) can reach: `compute_curve` evaluates
all seven knots whatever the weather is, so a frozen cold end above the pump's
maximum marked **every** day — measured 2026-12-04, 7 of 7 days on an
installation whose forecast never went below 3 °C. The pool read those marks as
weather pushing the curve into its limit.
`curve.baseline_source` says where the baseline's numbers came from: `learned`
(an Auto-hour fit stamped a window) or `frozen` (the pump's seven points copied
at activation). A frozen baseline never carries a span, because the fit only
runs while the curve is off — and while the curve is **active** the fit never
runs at all, so the span is frozen at activation and says nothing about the
weather the installation is running in now. v26 therefore stops reading it:
`days_extrapolated` counts the days the weather reached a knot the trims cannot
indicate anything at, and both it and the union are always numbers. Measured 2026-12-09 on the pool: every active installation fired
the old counter (18b1a1 learned 1.1…11.1 °C and then ran in −5.9…7.0), which is
what a calendar compared to a constant looks like. Days collected under the old
rule are dropped when the store is restored, so a v26 row's count is one
definition rather than two — the date list is capped at 90 days, and the pool
sees a counter that restarts, not one that mixes meanings.
The clamp itself is classified rather than pooled: `curve.clamped_floor_points`
and `curve.clamped_ceiling_points` say which bound bit, and
`curve.floor_pinned_points` plus the new `curve.near_floor_points` carry the
structural clamps — a baseline point on the pump's floor, or within the write
dead band of it (`WRITE_DEAD_BAND_C`, the same 0.75 K that decides whether a knot
is rewritten at all), cannot be written lower either. Counts, never knot names:
the question is which end, and seven fixed keys would be a second vocabulary for
the same answer.
v25 also carries `fitted.electricity_per_degree_hour_wh`: the pump's compressor
and element counters (heating + tap water + element, **not** the standby floor
the counters miss) per heating degree-hour, the figure
the pool site had been deriving by hand. One definition now serves both, and the
field — not a constant in a consumer — carries the base temperature
(`DEFAULT_BASE_TEMP_C` = 15 °C; the site's tooltip said 17 until 2026-12-07).
Not to be confused with `fitted.weather_normalized_heating`, which is **heat**
per degree-**day**.
v25 also carries `curve.daily_solar_a_w_per_k` and `curve.daily_solar_c_w`, the
**applied** day-block fit's slope and intercept. Only the diagnostic variants
(`_4col`, `_cop`) exported an `a`, so the pool could not ask the question those
columns exist for — does the model that acts land on the identified envelope
loss? Measured 2026-12-07: the three published `a_cop` sat 1.4–2.1× above
`heat_loss_w_per_k`, but without `c` a difference cannot be told from a shifted
line (`Q = a·ΣΔT + 24c − b·ΣGHI`), so the comparison could not become a
calibration. Reported, never applied. Changed meaning plus new fields.

v24 corrects the family inference that v22 shipped. `device.family` and
`device.capabilities` counted a **key** in the values payload as an answered
register, and counted `fan_speed_2` (the cloud's `fan_speed_reduced`) as
ventilation evidence. The cloud is asked for a fixed name list on every model —
every install requests `ventilation_filter_time_left`, because the filter
calendar reads it — so neither is evidence, and the pool says so: measured
2026-12-04, all 13 v22/v23 rows carried `air_side`/`ventilation`/`fan` true,
`compressor_units` 0 and `brine` false across three families, while the QA-15
and QG-14 rows had `ventilation: true` beside a null `fanspeedselector`. A
family was only right where the model string overrode the guess, so a model-less
QA/QG read as QE — the one thing that field exists to prevent. v24 counts a key
only with a non-null value, drops `fan_speed_2` from the evidence, and infers no
family from a curated payload at all: the capabilities still travel (they
describe what the payload held) and a model-less cloud entry is `null`. That is
why the version moves although no field is added: a v22/v23 `family` is what the
payload held, a v24 `family` is what the pump answered, and two readings under
one key is exactly what the version number prevents.

v24 also **drops `device.hardware`**: no transport sets `hw_version` — the cloud
reports three component builds under `sw_version`, Modbus the display's — so the
field was `null` on every v22/v23 row and no change in the pump's payload could
fill it. The v22/v23 rows keep it, as shipped.

v24 also carries the two wind refusals: `curve.daily_wind_notes` and
`curve.daily_wind_winter_notes`. The winter pair shipped in v23 so the pool could
weigh whether the term is worth applying, and an invalid pair with four nulls
could not say which gate refused it — v23 had the counts (the same cold+windy
hours and evidence days as the coupled column) but not the verdict. Both notes
had lived on `SolarDailyModel` since the day-balance work without reaching the
export. Measured on the pool 2026-12-04: both v23 rows carried
`daily_wind_winter_valid: false` with every number null, so "the season has not
arrived" and "the fit was refused on its bound" read the same. The notes are our
own generated text, capped at 120 characters, never copied from the payload.

v22 adds `climate.observed_outdoor_min_c` / `observed_outdoor_max_c`: the
outdoor span the installation actually ran in over the same 30 days the SCOP
reads, from the recorder's hourly statistics for BT1. The existing
`outdoor_min_c` / `outdoor_max_c` are the **baseline window's** span — seven days
at baseline learning — and were repeatedly read as "the weather this pump has
seen": a pump that later ran at −7 °C still carried a 3…14 °C baseline span, so
the pool could not answer the comparison its peers needed. The pair is `null`
when the recorder, the entity or its `min`/`max` columns are unavailable, which
is not the same as "no span"; both transports read the same recorder series.

v22 also carries `device.family` and `device.capabilities`: half the pool is
Modbus, where the pump reports serial and firmware but **no model string**. The
family is inferred from the metrics the pump answered — the
per-compressor-unit block (EP10/EP11) or a brine pump means QG, the ventilation
filter/selector means QE, an air-side fan without ventilation means the
air/water family — and `capabilities` carries the evidence (`air_side`,
`ventilation`, `fan`, `compressor_units`, `brine`) so the pool can weigh the
guess. `family` is `null` when nothing distinguishes it; v24 fixes what counts
as an answer, see above.
`air_side` is descriptive only: BT14/BT15 are evaporator air on QE/QA but
ground-source water on QG, and the two-unit block is optional on a single-unit
QG, so neither may decide the family. Nor may `fan_speed_2`: every family
answers that setting (the cloud's `fan_speed_reduced`), so counting it made
`ventilation` true on a QA-15 and a QG-14 (measured 2026-12-04). A **key in the
payload is not an answer** either — the cloud is asked for a fixed name list on
every model, so only a non-null value counts — and no family is inferred from a
curated payload at all: those two rows carried the same capability vector as
every QE row. A model-less cloud entry is therefore `null`.
The number in the model name is nominal heating output, not a sensor reading, and
is deliberately **not** inferred.

v21 adds `curve.room_integral_c`: the room-error integral's contribution to the
shared adjustment, always `<= 0` and `0` in shadow. It is the first term in the
curve that reads the **outcome** rather than the weather — the other terms read
forecasts, power and the pump, and the pump's own room compensation is
proportional, so it removes only the part of the error it can see. Measured
2026-11-27 on a live install: room 21.1 °C against a 20.3 °C target with the
pump's term at about −2.4 K, i.e. a standing offset nothing in the module could
remove. The field exists so the pool can answer two questions at once: how large
an offset the proportional loop leaves on other installations (`room_error_*` is
the cause, this is the correction), and whether the integral converges — a value
pinned at its bound (−3 °C) is an over-gained integrator, not a warm house.

v21 also carries `counters.days_at_curve_end`, added in place because no release
had carried 21 when it landed: the union of the clamped and extrapolated days.
The pool question "how often does the curve end bite" was being answered from a
sum that double-counts every day on which both ends moved.

v20 adds `curve.room_gain.fitted.age_hours`: how old the active-hour measurement
is, as a duration (the export carries no timestamp finer than a date; `trim_cap_days`
is the precedent). The pool's first question compares the **configured** factor
with the **measured** slope, and the measurement survives failed refits on purpose —
so before this field a five-day-old 4.62 ± 0.24 was indistinguishable from a fresh
one, and the comparison could weigh a new setting against an old fit. The key is
present in both branches so a row's shape does not depend on which window was
measured; on the `auto` window it was always `null` until v29, which dates
the Auto-hour slope when it is measured (`null` there only when no fit was
stored, or the stored fit predates the stamp). Additive.

v20 also adds `curve.writable` and `curve.ready_issue_declined`: whether this
transport may write the pump, and whether the user answered "not now" on the
readiness invitation. The invitation is only raised where the curve can write
(`_async_ready_issue` returns early without it, because the switch would be
unavailable), so `ready: true` in shadow reads identically on an installation
whose Modbus link has no write option, on a plain cloud account, on a user who
declined, and on one that was asked and has not answered yet. Measured 2026-11-26:
two installations had sat ready in shadow for one to two weeks and no field in
the export could say which of the four they were. Both booleans are policy, not
measurement, so neither carries anything about the installation.

v20 also adds the inputs behind two ratios it already carried.
`fitted.scop_heating_kwh`, `scop_dhw_kwh`, `scop_compressor_kwh` and
`scop_additional_kwh` are the four counter deltas `scop_total` divides, and
`efficiency_health_scop_score` / `_aux_share_score` / `_cycling_score` are the
component scores the health letter is the weighted mean of. A ratio is only
interpretable beside its inputs: measured on the pool 2026-11-27, one row
published SCOP 1.13 with a 17.8 % auxiliary share, which pins the compressor's own
COP at `(1.13 − 0.178)/(1 − 0.178) = 1.16` — a figure no heat pump produces — and
with only the two ratios there was no way to tell a `heatingenergy` counter that
stopped stepping from a window the element really carried. The component scores
exist for the same reason one level up: the letter puts 0.5 on a 30-day SCOP scored
against a seasonal 2.0-5.0 range, and removing that component moved 18 of 29
installations up a letter. That weight is the open question, and it can only be
tested against rows that carry the parts. Additive; no existing field changes
meaning.

v20 also gives `curve.blocker` the value `user_defined`, with the readiness
figures `null` in that regime. `plant.curve_type_heating` 1 while the curve is not
writing means the pump runs a table the integration did not author (chosen in the
app, the panel or a cloud profile, or left in the pump when control was switched
off), so the deviation is `our baseline − somebody else's curve`: the distance
between two tables, not a verdict on the baseline. A *passing* value is the
harmful direction here, because the readiness invitation writes our table.
Measured on the pool 2026-11-27: three installations sat in the regime (two had
never been active) and all three failed the median gate — 3.20, 1.89 and 19.26 °C
— while one of them had passed at 1.27 °C on its own Auto curve seven days
earlier. No released build carried 20 (the 2026.11.14 release was withdrawn), so
this joins the version in place.

v20 also adds `curve.daily_solar_a_w_per_k_4col` and `daily_solar_b_m2_4col`: the
four-column (wind) pair for a window whose three-column aperture was refused on
sign or size. The wind column is fitted only after every three-column gate passes,
so without this pair a refused aperture can never be asked whether the wind loss a
clear day carries pushed `b` below zero — measured 2026-11-27, 3 of 10 mature
windows fitted −0.22, −5.25 and −8.47 m² and none could say. The pair is reported,
never applied (`daily_solar_valid` stays false), and a window without wind
readings leaves it `null`: no wind was measured, which is not the same answer as
wind not explaining the sign.

v19 adds `curve.load_power_mean_w`, `curve.load_power_mean_electrical_w` and
`curve.load_power_coverage_hours` — both sides of the adaptive curve's load term.
The term refuses a thermal mean below 1.5× the compressor's own input, because no
running heat pump sits there — a physical bound, not a measured threshold. The
pair is exported because one installation can show the guard is well-formed while
only the pool can show whether the ratio sits near that bound across the
**fleet**; mean against mean it measured **2.27** (2022 W thermal, 892 W
electrical) on one installation, comfortably clear of it. Without the pair, `load_c: 0` reads
identically on a healthy counter and on a biased one. Additive.

v18 adds `fitted.eta_s_percent` / `fitted.eu_class` and their `_90d` twins: the
measured SCOP expressed in the **EU energy label's** unit
(`ηs = SCOP / 2.5 · 100`, Regulation 811/2013) and the class that follows from it,
so a row can be compared with the class the product was declared with. Additive,
and deliberately separate from `efficiency_health_grade` — that letter is a
composite on our own 2.0–5.0 range, and the same window reads D there and A+ here.

v17 adds `fitted.scop_coverage_days_90d`, the observed days behind the 90-day
SCOP. That figure has been exported since v11 with no coverage beside it, so a
90-day SCOP over nine observed days read exactly like one over ninety — the
mistake `scop_coverage_days` already prevents for the 30-day window. Additive:
no existing field changes meaning, and the health grade still reads the 30-day
figure, so a consumer that learned the old shape keeps working. What it unlocks
is the comparison the pool could not make: both windows, each with its own
evidence, in the same row.

v16 does two things. `plant.max_heating_supply` stops being null on a cloud row:
the pump's own supply limits are not in the curated `/settings` list, so the
client now reads `min_supply`/`max_supply` from the internal `/values` endpoint
(the names the app itself uses) and aliases them. A consumer that learned "the
supply limits are null on cloud" is the reader this version exists for — the
same shape as v15's `counters`, and the reason it is a version rather than a
silent fill.

It also adds `fitted.dhw_standing_episodes` and `fitted.dhw_standing_hours`, the
evidence behind the standing-loss coefficient. That figure is an **EMA**, so the
published number is the same whether it rests on one tank-cooling night or
twenty — a two-day-old entry that had never been idle overnight and a mature
installation exported the identical field. `thermal_episodes` already does this
for the building fit; the standing loss was the one fitted figure in the row with
no window beside it. Both counts are `null` until one is accepted: an
installation upgraded from an earlier version carries a coefficient it learnt
before the counters, and `0` beside a non-null coefficient would read as
"measured, nothing there".

v15 moves what `counters` means on a cloud row. The block was documented as
*Modbus only* because the curve was, and now that the curve runs on an elevated
cloud account a cloud row carries reverts, trim updates and the days a knot was
clamped. A consumer that learned "`counters` is always zero on cloud" is exactly
the reader this version exists for; nothing in the block's shape changed.

v14 adds `curve.trim_max_abs_c` and `curve.trim_cap_days`. The trim layer was
not in the export at all, so the pool could not see that one of them was sitting
on `TRIM_MAX_C` — `counters.trim_updates` says how often the table changed, never
that the integrator had run out of room. Without the pair the question "is the
cap binding, and for how long?" is a reading of one installation's diagnostics,
and measured once two analyses of the same install reconstructed the age from
indirect series and landed two days apart. The age is a **duration**, not the
date `trim_cap_since` carries in the diagnostics: the counters block is counts
only, and a date would leave the installation.

v13 does two things to what a row can be weighed with. `device.firmware` becomes
the **display** component only: the device registry holds `display/cc/inv` when
the cloud wrote it and the display version alone when the Modbus probe did,
because cc/inv exist only in the cloud metadata — so the same pump could appear
in the pool twice, and the firmware column already listed both spellings. And
`fitted` gains `scop_coverage_days` and `building_coverage_days`, the observed
days behind the SCOP window and the heat-loss fit. Without them a SCOP over seven
scattered days reads exactly like one over thirty, which is what an installation
that only runs while its owner tests produces: measured on such an instance,
`heat_loss_w_per_k`, `thermal_time_constant`, `thermal_mass` and
`dhw_standing_loss` were all null while `heating_degree_hours` still came out,
because the fits need continuous windows and the aligned one skips gaps.

v12 fills `plant.sensor_mode` on cloud installations. Cloud/HTTP reports the
indoor sensor source as a **name** (`bt2`, `ext_room_sensor`) while Modbus
reports holding 9 as an integer, and the export coerces every plant setting
through a numeric check — so the name was dropped and the field read null. It
was the only plant field null on a cloud row: of 31 cloud rows in the pool,
`room_comp_factor`, `curve type`, `indoor_temperature_offset`, the tap-water
pair and `stop_heating` all arrived as numbers, and only the supply limits were
null, because the curated `/settings` list does not carry them. The export now
maps the two names to `SensorMode`'s integers, so a cloud row and a Modbus row
can be compared, and an unrecognised name still exports null rather than a
number.

### The installation token

A 128-bit random value generated locally when sharing is granted — never derived
from the serial number or anything else about the pump. It exists so the pool can
group rows from one installation and delete them on request. It is **not** part of
the exported file or the downloadable summary; only the uploader adds it, to the
request.

## Where it goes

A Cloudflare Worker (`telemetry-worker/` in this repository) stores the body in
KV under `v<schema_version>/<install_token>/<date>`. It is deployed by
`.github/workflows/telemetry-worker.yml` and deliberately **not** by
`release.yml`: a Cloudflare outage must never block a HACS release, and the
release zip only takes `custom_components/qvantum/`. The deploy skips itself when
the Cloudflare secrets or the KV namespace id are missing.

The uploader is a six-hour check that posts the summary at most once every five days, and
only while consent is granted.

* **Retention:** two years per row, then it expires on its own.
* **No logs:** the Worker stores no IP address and does no request logging.
* **No analytics:** no cookies, no third-party calls.
* **Validation:** bodies over 16 KiB, unknown schema versions, non-ISO dates and
  identifier-shaped keys are rejected.

## Taking it back

```yaml
service: qvantum.telemetry_delete
```

Erases every row for this installation, using the token above — the token *is*
the credential, so only this installation can erase its own rows. Uploads stop
when sharing is turned off; the token is kept so that deletion still works after
a refusal, and is forgotten only when the config entry is removed.

```yaml
service: qvantum.telemetry_upload
```

Sends now instead of waiting for the five-day interval. Counters reset only **after** the
intake accepted the row, so a failed upload retries rather than losing evidence.

## Seeing it before it leaves

`qvantum.export_summary` writes the identical payload locally (and
`/api/qvantum/summary` serves it as a download). That file *is* what would be
uploaded, minus the token — so the honest answer to "what do you send?" is a
command you can run yourself.
