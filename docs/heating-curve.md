# Heating curve

## TL;DR

- **What it is.** The integration can run its own heating curve instead of the
  pump's fixed Auto table. It learns the house from the pump's own history and
  keeps adjusting, so the supply follows the building rather than a table
  someone picked.
- **It proves itself first.** It starts in **shadow**: nothing is written, the
  calculated curve is only compared with the pump's. It must hold a median
  deviation ≤ 1.5 °C and a p95 ≤ 3.0 °C over at least three days and 24 heating
  hours before it is considered ready.
- **You decide.** When it is ready the integration opens a repair issue asking
  whether to activate it. It never activates itself — it writes to the pump.
- **What it writes.** The pump's *user-defined* curve, and it switches the pump
  to User defined. Qvantum's own Auto curve is untouched and comes back the
  moment you switch the integration's control off.
- **What it needs.** A transport that can write settings: **Modbus** with
  *Enable writing via Modbus*, or the **cloud** with an elevated account
  (`elevate_access`, service-tech rights — a plain account is refused with 403).
- **What it does not do.** It does not touch hot water, and it never overrides
  the pump's own supply limits or the indoor cap.
- **How to stop it.** Switch *Adaptive heating curve: control* off; the pump
  returns to Auto and keeps the last table only until then.

The rest of this document is the reference: registers, the fits behind each
term, the gates, and the write policy.

## Scope

How Qvantum Auto vs User defined heating curves map to Modbus holdings and
the cloud HTTP `update_settings` command, what the official app does, and
what this integration exposes.

**The adaptive curve is this integration's own feature, not a Qvantum one.** It
writes the pump's *user-defined* curve and switches the pump to User defined;
Qvantum's own curve is the Auto curve, which is untouched and returns when the
integration's control is switched off. Qvantum (the company) does not support
this feature, and a support case about it belongs in this repository's issue
tracker. The registers behind it are in the table below.

Source for register names and ranges: *Modbus Communication* quick-start
guide QSG EN 2613-A (D100041). Behaviour below is from live dumps on one
unit (holdings 22–30 and input 35 `cal_heat_temp`), not from Qvantum
firmware source.

## Registers

| Holding | Datasheet | Range | HA entity |
|---|---|---|---|
| 22 | Curve type heating | 0 = Auto, 1 = User defined | `curve_type_heating` (select) |
| 23 | Temperature compensation curve heating | 1–50, no unit | `temp_compensation_curve` (number) |
| 24–30 | User defined heating curve @ −30…+30 °C | 10–80 °C | `curve_30` … `curve_minus_30` (numbers) |

Related, but not the Auto curve itself:

- Holding 15 — parallel offset (°C)
- Holdings 19 / 20 — max / min heating supply (°C)
- Holding 18 — outdoor temperature stop heating (°C)
- Input 35 — calculated supply temp heating (`cal_heat_temp`)
- Input 37 — total heating curve offset (`curve_offset_total`), input 38 —
  total cooling curve offset (`cooling_offset_total`). **The pump's own sum of
  the curve terms**: `cal_heat_temp − table(BT1)`. Read on a QE-6 2026-11-06:
  BT1 0.9 °C gives 36.2 from the seven-point table, `cal_heat_temp` was 33.6 and
  input 37 read −2.5 — the same offset, straight from the pump. That makes it a
  cross-check for the adaptive curve, which otherwise infers the offset from
  `cal_heat_temp` alone. Both are diagnostic sensors, in kelvin, enabled by
  default (they sit inside the 0–104 block the client already reads, so they
  cost no extra Modbus traffic).
- Input 36 — calculated supply temp cooling (`cooling_supply_temp_calc`).
  **It holds the supply ceiling while cooling is idle, not a target.** Read on a
  QE-6 2026-11-08: 60.0 °C, exactly `max_heating_supply` (60), with
  `coolingdemand` 0, `coolingenergy` 0.0, `qn8position` 0 (shunt closed for
  heating) and `start_cooling_temp` 23. A cooling supply sits at 7–18 °C, so the
  reading is the ceiling. The sensor therefore reports `unknown` when it lands on
  or above `max_heating_supply`, which keeps the ceiling out of long-term
  statistics; whether the register is a sentinel or carries a different meaning
  cannot be told before a cooling season is observed.
- Input 3 — BT2 after the firmware's room filter (`room_temp_filtered`), which
  lags `bt2` (20.7 against 21.4 on the same poll). Kept as its own key so the
  curve's indoor series does not change meaning.

Holdings **16, 17, 21** (gaps next to the curve block) always read **0**.
They are not DUT or supply-at-DUT. Holding 67 reads the live pump speed (70 on
the same dump, equal to holding 63) and holding 54/55 hold an **undocumented**
DHW start/stop pair (51/57) one kelvin below the Normal pair (56/57 = 52/58);
neither is mapped.

## Two UIs, two runtimes

The **app** Auto screen is DUT (°C) plus “Framledning vid DUT” (supply at
design outdoor temperature). Those two fields are **not** Modbus
registers. The app **generates** a curve from them and writes:

1. Holding **23** — discrete family 1–50
2. Holdings **24–30** — a 7-point mirror of that curve (for the graph
   and for switching to User defined)

**User defined** in the app is the same 7-point table, edited by hand.
Holding 22 selects which UI the app shows.

On the **controller**, 22 selects which table is interpolated:

| 22 | What `cal_heat_temp` follows |
|---|---|
| 0 Auto | Holding **23** (preset family). 24–30 ignored. |
| 1 User defined | Holdings **24–30**. 23 ignored. |

So Auto in firmware is a real second runtime. It does **not** keep
running leftover user-defined points when 22 is set to 0.

## Live tests

Outdoor BT1 and offset were held still within each test. Input 35 is
scale 10 (253 → 25.3 °C).

### Auto vs User defined vs Auto from HA

Same outdoor 13.2 °C. Curve number 23 stayed at 20.

| Step | 22 | 24–30 (@ −30…+30 °C) | `cal_heat_temp` |
|---|---|---|---|
| Auto (app) | 0 | 60, 58, 50, 42, 33, 20, 20 | 25.3 °C |
| User defined, raised points | 1 | 59, 57, 57, 52, 48, 55, 50 | 48.2 °C |
| Auto from HA only | 0 | **unchanged** from the row above | **25.3 °C** |

User defined matched linear interpolation of 24–30 (plus total curve
offset −2.0 °C). Switching Auto from HA flipped only 22; `cal_heat_temp`
returned to the Auto value **without** rewriting 24–30. Firmware Auto
does not read that table.

### Holding 23 only (Auto, 22 = 0)

Same outdoor 15.5 °C. **24–30 identical** in all three dumps.

| 23 | `cal_heat_temp` |
|---|---|
| 17 | 21.7 °C |
| 20 | 22.4 °C |
| 25 | 23.5 °C |

Monotonic in 23, about +0.2 °C per step at this outdoor temperature
(near min supply 20 °C and stop-heating 15 °C). Interpolating the
cached 24–30 would have given ~25.9 °C in every dump.

### Holding 23 only (User defined, 22 = 1)

Same 24–30 as the Auto-23 test (60, 58, 50, 42, 33, 20, 20). Outdoor
15.7–15.8 °C.

| 23 | BT1 | `cal_heat_temp` |
|---|---|---|
| 15 | 15.8 °C | 23.4 °C |
| 20 | 15.7 °C | 23.5 °C |
| 25 | 15.8 °C | 23.4 °C |

No trend with 23 (15 → 25 is 0.0 °C; the 0.1 °C bump is the 0.1 °C
colder outdoor). Linear interpolation of 24–30 at 15.8 °C, minus total
offset −2.0 °C, is **23.5 °C** — matches `cal_heat_temp`.

In User defined, **23 is ignored**. Contrast Auto at 15.5 °C, where
23 = 25 gave 23.5 °C and 23 = 17 gave 21.7 °C.

### App DUT / supply-at-DUT still rewrite 23 and 24–30

Changing DUT −16 → −18 °C (app Auto): 23 **17 → 16**, and 24–28 dropped
2–3 °C (flatter curve: same supply at a colder DUT).

Changing supply-at-DUT 50 → 55 °C: 23 **17 → 20**, points rose.
Interpolating 24–30 at DUT −16 °C recovered ~49.6 °C then ~54.8 °C, so
the 7-point cache **is** that generated curve. Auto control still uses
**23**; 24–30 is a side dump.

The coldest point often sits on max supply (holding 19, 60 °C here).

## Cloud HTTP

The app `update_settings` payload includes `curve_type_heating`,
`ud_curve_minus30` … `ud_curve_30`, plus Auto-only fields we do **not**
write yet (`guide_tdot` DUT, `guide_sdot` supply-at-DUT, `p_heating`,
`min_supply`, `max_supply`, `guide_he`).

This integration sends **`curve_type_heating` and `ud_curve*`** only.
Those names are in `REQUIRED_METRICS` so cloud `/values` fetches them on
every poll (otherwise platforms never create the entities). Poll aliases
`ud_curve_minus30` → canonical `curve_minus_30` so the same entities work
in cloud and Modbus.

Cloud Auto still cannot set DUT; switching 22 to Auto uses whatever
family/DUT the pump already has. User defined writes the seven points
with the app key names (`ud_curve_minus10`, no underscore before the
number).

## What this integration does

- **Select `curve_type_heating`** — Auto / User defined. Modbus writes
  holding 22; cloud sends `curve_type_heating`.
- **Number 23** (`temp_compensation_curve`) — Auto family 1–50, **Modbus
  only**. Not DUT. Only **available** when 22 is Auto.
- **Numbers 24–30** — named `Heating curve N: T°C` in outdoor-temp order
  matching the app list (+30 °C down to −30 °C). Only **available** when
  22 is User defined. Cloud writes `ud_curve*`. The type select exposes
  `points: [[outdoor, supply], …]` for Lovelace charts.
- DUT and “Framledning vid DUT” are **not** entities.

Writing 23 from HA **does** change Auto `cal_heat_temp` on Modbus. It is
not the same as the app’s DUT fields. HA cannot reproduce the DUT
generator.

## Adaptive curve control

Runs on every transport that can write the pump's settings — Modbus with the
write option, or the cloud with an elevated account. The
module freezes the pump's current seven-point table (holding 24–30) as the
baseline and computes **one** shared adjustment in °C, applied to all seven
points:

| Term | Source |
|---|---|
| outdoor | Open-Meteo hourly temperature trend over the next hours (never instantaneous BT1), damped |
| solar | self-calibrating `a`/`b`/`trust` model from recorder statistics (`heatingpower`, indoor, outdoor) plus Open-Meteo GHI history, identified on **day blocks** (see [Solar model](#solar-model)); gain in W → °C through the **emitter's local derivative** when the live readings exist, else through the local baseline slope over the fitted loss coefficient |
| load | one-sided reduction when the measured heating power (a 2 h mean over whole compressor cycles, idle time included) is below the model demand at the target indoor temperature |
| optional | COP feedback, cold-snap pre-charge and/or wind, **off by default**; the solar, room-error integral and load terms can be switched off — see [Optional terms](#optional-terms) |

Indoor deviation from the target is a **cap** only (a warm house blocks upward
adjustment, a cold house blocks downward), it never drives a term. Points are
clamped to 10–80 °C and fall toward warmer outdoors. The load term is one of
the measured terms (on by default): `load: false` silences it outright, while
the `r2_opaque` gate below silences it per model.

The load term's input is a rolling mean of `heatingpower` accumulated at poll
resolution over two hours (`HeatingPowerWindow`), not the instantaneous figure —
which is why it runs on the cloud as well: a mean over the window is the energy
over the window, whatever the poll interval. It has to span whole
compressor cycles: a single sample per curve cycle is either an "on" or an "off"
value, and a heat pump that cycles then looks like a pump that coasts — or, right
after a cycle ends, like no data at all. Idle polls contribute 0 W (coasting is
exactly what the term measures) while hot-water, defrost and cooling polls
contribute nothing, because the compressor was working on something else — and
so does any interval with the immersion heater demanded, since the element's heat
is not part of `heatingpower` and would read as a shortfall the house never had. The
mean is published as `heating_power_mean_w` and appears in the diagnostics
as `load_power_mean_w` together with `load_power_coverage_hours`; below 30
minutes of observed
intervals nothing is published and the term stays inert, so a fresh start (or a
restart) cannot act on one sample. The window is persisted with the COP
snapshot: a restart resumes the evidence it already has instead of waiting the
gate out, while the gap across the outage is never booked as an observed
interval (the buckets carry only observed seconds, and anything older than
the two-hour window is pruned on restore).

**The term refuses a figure that is physically impossible.** Its premise is a
pump that *deliberately* delivers less than the model asks; a thermal reading
below **1.5×** the compressor's own electrical input breaks that premise, because
no running heat pump sits there. The bound is a physical one, not a measured
threshold: a heat pump whose output is under its own input is not coasting, it is
being mis-measured.

**A non-finite reading is refused at the entry, like a missing one.** The
clamps map NaN to their upper bound, so without that guard a corrupt value
would ask for the maximum reduction, or the maximum raise, instead of nothing.
That holds in the load term, the pre-charge, the outdoor term and the wind
term (a non-finite wind hour counts as missing, as it already does for GHI).

The guard compares **mean with mean**: `heating_power_mean_w` against a
`compressor_power_mean_w` accumulated over the same window and the same counted
intervals (`compressor_power`, input 93, validated at a 0.95 ratio against a
whole-house meter). This is not a detail — mixing a mean with an instantaneous
reading makes a cycling pump look like it sits at a fraction of its own input.
Measured 2026-11-25 before the correction: 1348 W of thermal mean against 1386 W
of *instantaneous* input, a ratio of 0.97 and a shortfall of 0.29 K. The same
pump, compared mean against mean, settles at **2.27** (2022 W against 892 W) and
the term is correctly inert.

A transport without the reading leaves the term exactly as it was: absence is not
evidence.

The frozen baseline is the app's seven-point table, but that table is only a
side dump: on Auto the firmware follows holding 23, so it can diverge from what
the pump actually delivers. A non-finite point is refused at the freeze and when
the store is restored, because clamping a NaN would put 80 °C on the cold half
of the table. While the pump is on Auto the coordinator corrects
the baseline from observed `(BT1, cal_heat_temp)` hours (heating hours only,
after the last time active control ended, from recorder statistics), fitting
the residual `observed − interpolated`. The fitted **offset** applies to every
knot — a house that needs more supply than the cached table in the weather it
was watched in needs it in the weather it was not — carried at the **centre
of the observed span**, so the damped slope rotates around what was measured
rather than around a 0 °C intercept a cold-season span never reached. The
fitted **slope**
is damped to zero `TRIM_MAX_DISTANCE_C` outside the observed span, the same
rule the trims use. A rotation measured across the ten or fifteen kelvin a
season offers says nothing about the far end of a 60 K table: before the
damping a mild-week fit could rotate the −20 °C knot by up to
`BASELINE_MAX_CORRECTION_C` (8 K). Beyond the span the cached curve's own shape
stands. The correction self-stabilises: once it matches, the residual falls
under the noise threshold — measured on the applied values, so a fit whose only
over-noise evidence is the far rotation moves nothing — and nothing more is
written. This is why `ready` can become true even
when the cached table initially disagrees with Auto.

Room compensation is a second, separate loop the shadow curve does not model:
with BT2 or an external room sensor the firmware adds a room term to
`cal_heat_temp`, so at a constant outdoor temperature the supply moves with the
indoor error (`cal_heat_temp = table − factor × (room − target)`). The
coordinator subtracts `gain × (pump room − target)` from the deviation before
it feeds the readiness window; without that, the shadow curve could never match
a compensating pump closely enough to become `ready`.

**Which room value.** The pump's room term uses the **configured** reading —
the external value we feed to holding 14 in the external-sensor mode
(`sensor_mode` = 4), BT2 in the BT2 mode — and nothing else. `pump_room_reading()`
(`heating_curve.py`) returns it and `pump_room_c` publishes it; BT2 only stands
in when the configured reading is missing, and then only if the pump reports it
as a probe.

Measured on a QE-6 running **1.12.8** (2026-11-28) with two steps, because a
room step alone only gives `gain · weight`:

| step | what moved | result |
|---|---|---|
| room value 20.20 → 17.20 K (3.0 K, 100 samples, adjustment and outdoor flat) | `cal_heat_temp`, least squares over the ramp | **−0.990 ± 0.023 K/K** (t = −44) — `gain · weight` at a register gain of 1.0 |
| target +2.0 K at a register gain of 2.0 | `cal_heat_temp` +3.85 K (4.0 expected; the 0.15 K outdoor drift across the window is ~0.1 K of the gap) | `gain = 2.0`: the register *is* the gain |

The slope is the statistic, not the difference between two points: the endpoint
ratio across the same window reads 1.10 K/K, because the table, the pump's own
control and our adjustment all move between two samples taken half an hour
apart. A least-squares fit through all 100 pairs cancels that drift and gives
the same number every time it is re-run.

Weight is therefore 1 — no mean with BT2. An earlier reading (QE-6,
2026-10-21, firmware **1.11.x**, a regression of `cal` against three candidate
room values over many hours: median deviation 0.10 °C for the mean of the
external value and BT2, 0.32 °C for the external alone, 0.30 °C for BT2) found
the opposite; the two are not comparable — different method, different firmware
— and the step measurement on the current firmware wins. Assuming a mean where
the pump used the external value removes `gain · (BT2 − external) / 2` too much
from the deviation, 0.8–1.1 K on the measured install at a gain of 2.0.

The trims, the indoor cap and `room_error` stay on the configured sensor —
those describe the house; this describes the pump's input.

**The feed's source** is an HA sensor chosen in the options flow, and the picker
excludes every entity this integration provides. That is not cosmetic:
`qvantum_extern_rumstemperatur` mirrors holding 14, so picking it makes the feed
read its own output and write it back — the register then holds its last value
forever (measured 2026-11-28: frozen at 20.3 °C while the house mean was 20.7,
with a fresh write every poll and no error). The pump's own probes (BT2, BT4,
BT12…) are excluded for the same reason in another form: feeding the pump a
temperature it already reads adds nothing, and in the external mode it hides
which reading the room term is actually built from. The feed refuses such a
source as well and reports `external_room_feed.self_reference` in the
diagnostics, so an option set earlier, or through a service, cannot loop either.

**One or more room sensors** (`external_room_temp_entity` in the options is a
multi-select; Modbus only): with **one** sensor selected the feed keeps the
single-source behaviour, except that the plausibility gate now applies there
too — a reading outside the −10…45 °C a room can be stops the feed for that
tick instead of being clamped into holding 14's datasheet range; with
**several** it writes the
**coldest adjusted** room to
holding 14 — a room that is cold rules, the way a thermostat in the coldest
room does. Each selected sensor gets its own **number entity** for its
calibration (`room_sensor_offset_<sensor>`, named with the sensor's friendly
name and stored in the entry option `room_sensor_offsets`), clamped to ±3 K and
snapped to 0.5 K steps; a positive
offset means the sensor **over-reads**, so the adjusted value is `raw − offset`.
An offset for a single selected sensor is applied too; the options dialog only
picks the sensors — no raw mapping to edit there. Saving the dialog keeps the
offsets of still-selected sensors and drops the rest. The choice is made in the
pure `house_room.py` (`select_house_room`): a reading outside the plausibility
gate is skipped per sensor (a probe the pump reports as absent reads −30 °C and
can never become the coldest room), an entity this integration provides is
refused per sensor (same loop as above), and ties break on the entity id so the
written value does not flap. Because the feed writes the coldest room into
holding 14, the pump's own room term, the curve's cap, trims, room error, room
integral and `room_temp_external` statistics all follow it without a second
path. A previously stored single string in `external_room_temp_entity` is read as a
one-item list and folded into the list on the next save. The diagnostics'
`external_room_feed` block carries `room_sensors` (the configured list),
`room_sensor_offsets` and the last `house_room` selection (raw, offset and
adjusted value per sensor).

**Modes without an indoor sensor.** In `sensor_mode` DISABLED / BT3 / AUX there
is no mode-specific indoor metric, so the configured reading falls back to BT2 —
it is a probe the pump can read, and the correction is skipped only when BT2 is
missing or implausible too. Whether the firmware applies its room term at all in
those modes is **not measured**: the pool's four such installations all report an
applied gain from `bt2` (1.0–8.0 °C/°C), and one of them fits 0.43 °C/°C on its
own Auto hours against a configured 8.0 — which is what a pump applying no term
would look like, but the Auto-hour fit is ungated and reads 0.0 on two
installations that do compensate. An **active-hour** fit on an installation in
one of those modes is what would settle it, because there the table is ours and
the room term is the only thing moving the supply inside an outdoor bucket.

BT2 is only a **fallback**, used when the configured reading is missing — not a
second opinion averaged in. An installation without an interior probe keeps the
firmware's placeholder there (a QE4 owner reported a fixed −30 °C,
2026-10-23), and handing that to the correction would put the removed term about
26 K off (`gain · 26 K` on the deviation, 13 K even at the minimum gain), so
readiness could never pass. Two gates apply, because the fallback has no
configured value to be compared against: the datasheet's `BT2 Detected` register
(input 86: `0=No`, `1=Yes`, `2=Detecting` — read over Modbus only, and listed in
`REQUIRED_MODBUS_METRICS` because no entity exposes it and the payload is
filtered by enabled metrics) must report `1`, and the value must be a room
temperature (`BT2_MIN_PLAUSIBLE_C`/`BT2_MAX_PLAUSIBLE_C`, −10…45 °C). The
resulting value is checked again as well, because in the modes without an indoor
sensor the configured reading falls back to BT2. Without a usable BT2 the configured
sensor is used alone, or nothing at all — `pump_room_source` says which
(`configured`, `bt2` or `none`; `blended` only appears in rows from builds
before 2026-11-28).

**The gain is the pump's own setting.** `room_comp_factor` (holding 13, cloud
setting of the same name) *is* that factor, so it is read rather than fitted:
measured on a live pump, 5.0 configured against 5.08 fitted from active hours.
A +1.1 K step on the indoor target moved `cal_heat_temp` by 5.5 K, which is the
same 5.0 seen from the other side.
An absent, zero, non-finite or out-of-range factor, or a `sensor_mode` with no
indoor reading at all, means **no** correction — never a guessed number. A
factor that *becomes* unusable (the user zeroes it) drops the gain it set
rather than leaving it applied: while the curve is active the fit never runs,
so a stale number would stay wrong for as long as the curve does. Otherwise the
gain falls back to a fit over observed Auto hours (residual against both
outdoor and the room error), which is what an installation without a usable
factor still gets. That fallback is **not** a re-learning step you have to
schedule: the applied gain is the setting as last seen, compared on every poll,
so changing `room_comp_factor` from 5 to 3 takes effect within one cycle and
needs no re-identification. The fit's window (`ROOM_GAIN_MIN_SAMPLES` = 24 heating hours, the curve off,
holding 22 on Auto, since active control ended, room error moved ≥ 0.3 °C) gates
the fallback and the diagnostics-only `fitted` slope — nothing that is applied
while a factor exists. On top of the window the slope must be significant
(`t ≥ ROOM_GAIN_MIN_T` = 4.0, from the same regression sums): noise-only Auto
hours otherwise fit a phantom gain (seeded simulation: 1.06 °C/°C at t ≈ 2)
that readiness and the room integral would apply. There is deliberately no
R² gate — on this three-parameter fit R² measures noise and baseline shape
error, and refuses a true gain of 5 (R² ≈ 0.51 at σ = 2 K, t ≈ 13.7). Because the *current* gain is applied retroactively to every
hour of the readiness window, a factor change moves the reported `deviation` and
`median_abs_c`; that is the correction following the pump, not a reset.
A **negative or insignificant** room slope is noise, not a cooling loop, and
the fit returns zero for both to mean "no correction" — the same sentinel,
because returning "no fit" instead would leave a previously applied phantom
gain in place instead of overwriting it with 0.0. That clamp is not a measurement: the diagnostics
store null instead, so a rejected fit cannot travel as `valid: true` at 0.00
beside a configured factor it never disagreed with — three of seven pooled Auto
fits were exactly 0.00 for that reason.

Whether configured or fitted, the gain **travels with the indoor sensor it
belongs to**: if the payload reports a different sensor the correction is
skipped rather than subtracting one sensor's room term from another's error. It
is persisted and exposed as `room_gain_c_per_c` on the deviation sensor, with
the pump's raw setting beside it as `room_gain_factor` in the diagnostics.

**How that relation was measured.** Three reversible steps on the live pump
(2026-10-21), each read back within one poll cycle:

| Step | Change | `cal_heat_temp` | Says |
|---|---|---|---|
| `curve_10` 27 → 29 | +2 K on the written table | 27.7 → 29.6 (+1.9) | the table we write is followed 1:1 |
| target 20.3 → 21.4 | +1.1 K room error | 27.0 → 32.6 (+5.5) | gain 5.0/K, the pump's own factor |
| target back to 20.3 | −1.1 K | 32.6 → 27.1 | reversible, no hysteresis |

Two things this rules out, both worth not re-investigating: the curve is
**not** evaluated on a filtered outdoor temperature (a moving average of BT1 over
1–12 h was fitted as the pump's input; 1 h fit best with a residual of 0.49 °C
against 1.26 °C at 4 h), and the write path is not dropping or clamping points
(holdings 24–30 read back exactly what was written, and the `number` entities
mirror them). A gap between the table and `cal_heat_temp` is therefore a
room-term or settings question, not a curve one.

When fitting anything against `cal_heat_temp`, **include only hours after
`active_since_ts`**: on Auto hours the pump runs its own curve, which mixes two
different control laws into one regression and flattened the room gain to 3.2
instead of 5.0.

**Centring inside a bucket is not enough.** The bucket mean removes the table's
level, not its shape: the outdoor still moves ~2 K inside a bucket while the
supply follows the curve, so a fit on the room error alone attributes part of
the curve's own slope to the room term. Measured 2026-11-11 on the live install
(160 heating hours, 7 buckets, a 0.85 K room-error span): the centred-only fit
read 4.32 ± 0.32 °C/°C against the configured factor of 5.0, and adding the
within-bucket outdoor as a nuisance column moved it to **4.75 ± 0.20** with the
nuisance at **−0.85 °C/°C** — the curve's own slope. R² moved 0.55 → 0.82, so
the R² gate's rejections were partly this bias rather than a weak room term.
The nuisance column is reported (`outdoor_slope_c_per_c`, diagnostics only) and
never applied; a bucket with no outdoor variation contributes nothing to it and
the fit degrades to the single-slope form.

**A second confound: the table drifts while the window fills.** Centring removes
the table's level at one instant, not a level that moves across the window — and
the trims are still integrating, so hours from before and after a trim change
were pooled as if the table had been constant. Measured 2026-11-18 (14 days,
trims 1.51 → 2.00): the pooled fit read **3.79 °C/°C** while the hours before the
change read **4.90 ± 0.19** and the hours after **5.18 ± 0.26** — a
between-period slope of **13.5 °C/°C**, a Simpson artefact of the table rising
while the room error rose with it (mean −0.111 K before, −0.071 K after, with
the outdoor unchanged at 3.3 °C). A **time** column absorbs it: the same windows
then read 4.42–5.13 (spread 0.7 instead of 1.4) at R² 0.86–0.93, and its own
slope lands on the trim drift (+0.09…+0.28 °C/day against ~0.13 measured). It is
reported as `drift_c_per_day` and never applied; rows without a timestamp
contribute nothing to it.

**The measurement is dated, and never spans a change in the pump's own room
term.** Two defects of the same kind, both measured 2026-11-25:

- `_async_refresh_active_room_gain` keeps the last **valid** estimate when a
  refit fails, on purpose (a transient "not measurable" run must not erase a real
  measurement). `_room_gain_active_ts` is stamped *before* the fit and is not
  persisted, so the dump could show an attempt made seconds ago beside numbers
  measured five days earlier: the live install read **4.622 ± 0.239**, and that
  value was only reproducible by windows **ending 2026-11-20** — every run since
  failed the R² gate (0.49–0.72 < 0.80). It was read as "the pump ignored the
  `room_comp_factor` write". `ActiveRoomGain` therefore carries `measured_at`,
  persisted with the estimate, and the dump publishes it with `age_hours`. The
  estimate's `drift_c_per_day` (the time column's slope, reported beside
  `outdoor_slope_c_per_c`) round-trips with it the same way; before that it read
  `null` after every restart until the next successful fit — in shadow,
  indefinitely, because the active-hour fit only runs while active.
- The window opened at `active_since_ts` only, so hours measured under one
  `room_comp_factor` and hours under another were pooled. Refitted separately,
  the same 7-day window reads **4.22 ± 0.56** before the 5 → 2 change
  (2026-11-22) and **1.50 ± 0.22** after — the pump honoured the write, and only
  the pooled window hid it. A changed factor now drops the estimate and re-stamps
  `room_gain_factor_since_ts`, a second floor beside `active_since_ts`.
  The detection reads the **raw register**, not the value the gain is derived
  from: `_configured_room_gain` returns `None` both for "no reading" and for
  "outside our interval", and the second is still a real change. A **missing**
  reading is not a change, so a register that flaps once does not empty the
  window. A change made while Home Assistant was down is caught on the first
  poll, because the restored `room_gain` *is* the factor whenever it came from
  one.

Its gates are the bucket and span minimums, the leave-one-out swing, a
positive gain, `t >= 4.0` and `R² >= 0.80`. A singular normal-equation inverse
is one more way to publish nothing: the standard error is then `NaN`, and a NaN
is not a passing t (both `std_err <= 0` and `|gain / std_err| < t` compare false
for it), so the fit reports *no usable standard error* instead of a valid slope.

The export carries the age as `curve.room_gain.fitted.age_hours`, a **duration**
and not the epoch the diagnostics hold (the export never contains a timestamp
finer than a date; `trim_cap_days` is the precedent). The pool's first question
compares the configured factor with the measured slope, so an undated slope let it
weigh a fresh setting against a five-day-old fit. The Auto-hour fit is dated the
same way since v29 (`_room_gain_fitted_measured_at`, persisted and dumped with
its age beside the slope): it is cleared when the pump's factor changes under a
previous reading — a slope measured against the old factor must not be compared
with the new one — and when a fit is refused, but it is *kept* (age growing)
when a refresh returns nothing or fails: a missing statistic id or an empty
series is not a refused fit, and deleting the last good slope for a transient
gap would trade a datable stale value for no value at all. The Auto fit's
window starts at the factor change (the same second floor the active-hour fit
uses), so the next fit cannot pool hours from both regimes and re-stamp the
mixed slope as fresh evidence about the new factor.

The last attempt is kept as `room_gain_active_attempt` (`valid`, `notes`,
`hours`, `buckets`, `measured_at`, `age_hours`, and deliberately not its gain —
that is 0.0 by construction and would invite a misreading), so "no new number"
and "why not" are different readings. The deviation sensor publishes the
**measured** slope and its age in whole hours beside `room_gain_c_per_c` (the
applied gain, which may simply be the pump's factor); whole hours because a
decimal age would rewrite the entity's attributes every cycle just to tick.

**A trim keeps its value when its evidence goes.** The step is
`old + TRIM_UPDATE_GAIN × residual`, and a residual of 0 adds 0 — so a point whose
outdoor range the weather has left keeps the correction it earned, and
`evidence_hours = 0` on a point means *no new correction*, never *trim 0*.
Measured 2026-11-26: a point sat at **99.6 % of `TRIM_MAX_C` with 0 evidence
hours**, frozen for at least twelve hours while another point moved 0.6 K in one
step. The two are only distinguishable if the *indicated* residual is reported
beside the accumulated trim, so `trim_residual` (and its dated
`trim_residual_age_hours`) travels with `trim_evidence` — in the dump, on the
coverage sensor and on the point sensors (`indicated_c`). It is persisted for the
same reason the evidence is: the cycle runs every `TRIM_REFRESH_HOURS`, and a
field that only fills at the next cycle is empty for a day after every restart.

Three kinds of "nothing", and they read differently. A **null** indication means
the trim cycle has not run since this version started, or it returned early — and
the early returns are the ones to check first: the loop also stops while the
**indoor cap** is binding or the shared adjustment is at `TOTAL_MAX_C`, and both
are in the same dump (`capped_by_indoor`, `adjustment_c`) so a null is not a
mystery. The other two follow. An empty
observation list means the recorder gave us nothing to fit — the last indication
stands and its age keeps growing, the rule the active-hour measurement follows.
Enough observations that the fit refuses (fewer than two qualifying buckets) is a
measurement that indicates nothing, and clears it.

**The indicated residual is a line, not a bucket.** `trim_residuals` fits a
straight line through the median of each qualifying outdoor bucket — weighted
by each bucket's evidence mass (its recency weights summed), so a 159-hour
bucket does not pull equally with a 6-hour one — and reads it
at **every** point, so a point outside the observed span gets an extrapolation.
`max_residual_c` (currently `TRIM_MAX_C`) first caps a single residual at the
same value as the accumulated trim; the result is then **discounted linearly
with the extrapolation**: a point ``d`` kelvin outside the span keeps
``1 − d / TRIM_MAX_DISTANCE_C`` of it and 0 at the 7.5 K horizon, while a point
*inside* the span — including one lying between two qualifying buckets, where
the line is interpolated rather than extrapolated — keeps the full value
(factor exactly 1.0, so the clamped value passes through bit for bit).

The discount was added because the grid used to be binary: a point within the
horizon got the whole extrapolated value. Measured 2026-11-26: the qualifying
buckets spanned **−7…+2 °C**, and a single update pushed the −10 point by
0.596 K, i.e. `0.3 × 1.99` — the residual had saturated its clamp 3 K outside
its support, and only 44 evidence hours stood behind it. With the taper that
point keeps `1 − 3/7.5 = 0.6` of the indication, so the same line now asks for
0.36 K per cycle instead of 0.6. The discount is measured from the **span**, not
from the nearest bucket: a gap between buckets is interpolation, and tapering it
would take authority from exactly the points the evidence covers.

The span, the evidence hours and the extrapolated set are counted from the
same rows the fit can use: a row whose room error is not finite is evidence in
none of the four readers, so a bucket of corrupt rows cannot widen the span and
hand a knot an indication it never earned.

The taper is **prevention, not retraction**: the trim is an integrator
(`old + TRIM_UPDATE_GAIN × residual`), so a value already accumulated outside
the support stays until a reversion clears it — the discount only stops it from
deepening. Two consequences for reading a dump: a point can show 44 evidence
hours and a discounted indication (the hours say *how much data the bucket
holds*, the indication says *how far from that data the point is*), and a trim
frozen at the cap is still read from `trim_residual` rather than from the
accumulated trim.

**A period's trims are kept when it ends.** A reversion clears them — they
were learned against the baseline that was current then — but they carry the
house's difference from the pitched curve, and the damping loop rebuilds that at
`TRIM_UPDATE_GAIN × (curve slope × room error)` per day: measured on a live
install, 0.5 K of room error is 0.125 K/day and 0.1 K is 0.03, i.e. two to five
weeks of under-supply after every reversion. The set is therefore stored as a
**seed** with the baseline it was learned against, and re-applied on the next
activation under three gates: it must be younger than
`TRIM_SEED_MAX_AGE_DAYS` (90: the house's need moves with a season, and a stale
seed is worse than zero because the loop must undo it — and its age must be
known, because a seed restored without its stamp is rejected: an unknown age
is not a young age), its baseline must still
be the current one (`TRIM_SEED_BASELINE_TOLERANCE_C`), and it must not overwrite
trims restored from a reload while active. A baseline the learning or the app
has moved rejects the seed, so a re-pitched curve cannot inherit a correction
that belongs to the old shape. The dump carries the seed itself (`trim_seed`:
trims, baseline and `at`, plus `baseline_matches` against the current one).

**It only applies to hours the pump followed our table.** The correction is
valid where `cal_heat_temp` came from the table we wrote — inside any recorded
active segment (persisted as `active_segments`, `[started, ended-or-null]`
beside the legacy `_active_since_ts`/`_last_active_ts` pair, which still
summarises the latest period for the consumers that mean only that one).
Every period inside the readiness window counts, not just the last: two
activations three days apart leave the first period's hours corrected
instead of carrying the room term into the median. A segment still open at
activation is closed at `_last_active_ts` when known, otherwise dropped —
its true end is unknown, and claiming the gap since it opened as ours would
correct Auto hours. The latched-revert retry closes its segment too, so an
open segment cannot survive in shadow into the next activation. On
Auto hours the pump's own control already holds the room term and the learned
baseline was fitted to it, so subtracting the gain again double-counts: on the
live pump, applying it to every readiness hour moved the median from 1.17 °C to
2.67 °C (failing the gate) while the active hours alone gave 1.08 °C (passing).
Readiness therefore no longer inherits the term from Auto hours, and a pump that
has never been activated is corrected nowhere — which is exactly its behaviour
today. A store written before `active_since_ts` existed (an upgrade, or an
activation this process never saw) stamps the moment of that load instead of
guessing when control began: the hours before it stay uncorrected and the
three-day window rolls clean.

### Active trims

While the curve is active the module also learns slow **per-point trims** from
the indoor error: hourly `(BT1, indoor − target)` from recorder statistics is
bucketed by outdoor temperature and converted to supply degrees through the
local curve slope, with recency weighting. Only heating hours enter, like the
baseline fit — while the pump makes hot water or idles the rooms cool without
the curve being wrong, and those hours would push every trim up. `indoor` is the sensor the pump is
configured to use — BT2, or the fed external room temperature. In Modbus mode
the fed value (holding 14) is also exposed as a diagnostic sensor, because
long-term statistics exist only for sensors; that is what the trims and the
room-gain fit read when the pump runs an external room sensor, not BT2. A
freshly configured sensor has no recorder history for its first hours, so the
indoor resolver falls back to the next candidate (BT2 last) until it has
≈ a day of hourly rows — otherwise the trims, room-gain fit, solar calibration
and the building metrics would all go dormant on a sensor change. A candidate
only qualifies while its series is a record of a room: BT2 is skipped when the
pump reports no probe, and any series whose hourly median lies outside
−10…45 °C is skipped too. Without that, an installation with no interior sensor
would fall back to a BT2 series that records −30 °C — a −50 K room error puts
the trims on their clamp and inflates the heat-loss coefficient, the time
constant and the solar aperture. No series beats a plausible wrong one. Outside
the observed span the indicated residual fades linearly to 0 (see below), so a
point the weather moved away from stops being driven at all — while a point
*inside* the span is driven even with no observed hours within 7.5 °C of it,
because the discount measures from the span, not from the nearest bucket. Each
trim is capped at ±3 °C (`TRIM_MAX_C`, the same authority as `TOTAL_MAX_C`, and
the readiness gate's p95) and updated with a damped step, so it converges and
stops when the error is gone. The cap was raised from 2 K on 2026-12-16: the
+10 trim had sat pinned at the old bound for fourteen days while the house was
0.44 K under target and the fit still indicated +0.17 K at that knot, so the
loop could not close a standing offset on its own — a user is never asked to
move the learned baseline by hand. Updates are at most once a day once
any trim exists; until then a shorter cadence applies, because the hours that
justify the first correction are already in the window. **The cadence stamp is
persisted with the trims**, and so are the baseline-learning and solar-fit
throttles: a stamp that lives only in memory turns "once a day" into "once per
boot". The trim evidence travels with its span (`trim_span_low_c`/
`trim_span_high_c` beside `trim_evidence` in the store): the hours are
unreadable without the window they were counted against, and a restore that
revived one without the other would leave `extrapolated_points` judged
against a span nothing in the dump could show. Measured 2026-12-03 on the live install: HA reported `stopped` at
22:20:46 and `started` at 22:21:37, and the setup cycle stamped its fit at
22:21:36 — 14.7 h after the previous update — moving `curve_0` 1.4867 → 1.4306,
exactly `TRIM_UPDATE_GAIN` × the residual, where the 24 h gate held. A store
written before the field existed falls back to `trim_residual_ts`, which is
stamped in the same cycle the step runs; a persisted `null` is a **deliberate
reset** (trim seeding, reversion, the pump leaving our curve) and is not
back-filled from it. Trims
are only applied while active (in shadow the baseline learning owns the curve
shape) and are cleared
on reversion or when the baseline is re-learned. A trim that reaches the cap is
stamped in `trim_cap_since`, which is what turns "how long has the cap been
binding?" from a reconstruction into a date; `_reset_trims` clears the stamps
with the trims, because every path that drops the trims must drop the stamps
that describe them. This is what keeps a
mid-autumn activation working through winter: the part of the curve October
could not observe is corrected by the weather the house actually sees.

### Room-error integral

The trims learn the *shape* of the table: they follow the pump's supply, so a
constant offset between what the house needs and what the pump delivers is not
something they can remove. The pump's own room compensation is **proportional**
— it moves supply by `room_comp_factor` per kelvin of error and then stops — so
a house under load settles a standing offset above its target. Measured
2026-11-27 on a live install: room 21.1 °C against a 20.3 °C target, the pump's
term at about −2.4 K (factor 2.0, on the external reading it was fed), the
shared adjustment −1.01 K, and the offset stayed for as long as the load did. The indoor cap cannot help: it only forbids *raising* the
curve when the house is warm, and the trims read the pump's supply.

`room_integral_step` is the missing integrator, and it is the only term in
`compute_curve` that reads the house's **outcome**:

- **one-sided output**: a warm house may lower the curve, a cold one may not
  raise it — that is the cap's floor and the trims' job, and two upward
  integrators on one table would fight. The **magnitude** still walks back
  towards zero when the mean error sits below the dead band, at the rate it was
  wound up: an integrator that can only grow is a ratchet, and once the
  correction it accumulated is no longer needed (milder weather, a target the
  user raised, or the trims absorbing the same error) it would hold the house
  below its target with nothing left to remove it;
- **dead-banded** at `ROOM_INTEGRAL_DEADBAND_C` (0.3 K): below it there is
  nothing separable from the pump's own proportional band and sensor noise;
- **rate-limited**: the step is
  `min(ROOM_INTEGRAL_GAIN · gain · (|mean error| − 0.3 K), ROOM_INTEGRAL_MAX_STEP_PER_DAY_C)`
  per day, pro-rated over the elapsed hours — at most 0.5 K/day, and less
  when the error is small, so no day can cross a knot's 0.75 K write dead
  band on its own;
- **bounded** at `ROOM_INTEGRAL_MAX_C` (3 K), the same authority as
  `TRIM_MAX_C`, so neither integrator can outvote the other;
- fed by the cap's own 24 h mean within the current setpoint regime, and only
  with at least `ROOM_INTEGRAL_MIN_SAMPLES` samples behind it;
- **one cycle behind** the table, like every other term, and it advances under
  the control lock beside the trims;
- **symmetric in motion, one-sided in effect**: the same formula walks it
  down while the house is warm and back up while it is cold, so it converges
  from either side and can never end up as a permanent cut.

It is added to the shared total **before** `TOTAL_MAX_C` and the indoor cap, for
two reasons: the protective floor must be able to lift it (the floor raises the
whole total, integral included), and the warm ceiling must never be able to
block the one term that pushes down. A restored value takes no step in its
first cycle: that cycle only stamps the clock (the restored value is still part
of the total). Afterwards it may catch up at most
`ROOM_INTEGRAL_MAX_CATCHUP_HOURS` (6 h) for a gap in a running session, because
an outage is not evidence of a house that stayed warm. The cold floor and a
saturated total hold only a step that **deepens** the correction — and only
when that bound actually clamped the previous total (the cap moved it onto
the floor, or it sits at `−TOTAL_MAX_C`): a floor that merely exists in the
band on a cold evening, or a `+TOTAL_MAX_C` saturation a downward step
would relieve, holds nothing. An unwind toward zero always runs, which is
what keeps the term from becoming a ratchet.
It resets — with no seed — on reversion, on the pump leaving User defined, and
on a setpoint change: a value learnt against a target that has since been raised
would keep pulling supply down right when more heat was asked for.

**On by default**, like the solar term: its input is measured (the house's own
error), the term can only silence itself, and without it the proportional loop's
offset is never corrected. It stays switchable (`room_integral: false`) for a
house where it does not settle; a value pinned at its bound (−3 K) in the
diagnostics is an over-gained integrator, not a warm house.

Computed points are clamped to the pump's own min/max heating supply (holding
19/20) when those are known, not just the register range 10–80 °C, so a point
is never written above what the firmware will actually use. On the cloud those
limits are not in the curated `/settings` list; the client reads
`min_supply`/`max_supply` from the internal `/values` endpoint (the names the
app itself uses) and aliases them, so the clamp is the same on both transports.
Measured 2026-11-20: a pump whose holdings read 20/60 answered `min_supply` 20
and `max_supply` 60, while the fallback would have allowed 10–80. A knot the baseline
already sits on at that floor — the warm end, after the floor lift — cannot
express a request below it; that is reported as `floor_pinned` (structural,
nothing to adjust) rather than `clamped` (a demand the baseline point should
move to answer). The same is true for a knot the baseline sits **just above**
the floor: a request under the floor cannot be written there either, because a
change below the write dead band (`WRITE_DEAD_BAND_C`, 0.75 K, the same width
that decides whether a knot is rewritten at all) is ignored. That state is
reported as `near_floor` — structural like a pin, but distinguishable from one —
and a clamp more than that band above the floor stays in `clamped` with the side
it hit (`clamped_floor_points` / `clamped_ceiling_points`). Without the split a
warm end half a degree above the floor clamps on every cycle in any weather, and
the `days_clamped` counter fires daily with nothing for the user to change;
measured 2026-12-04, one pool installation carried six such days in a week and
the pool read them as weather.

Entities:

- `sensor.qvantum_adaptive_curve_01_30` … `sensor.qvantum_adaptive_curve_07_minus_30` —
  the computed shadow points, numbered 1–7 (+30 … −30) like the pump's own
  curve numbers so they sort together, with `baseline`, `adjustment`, `trim`,
  `evidence_hours`, `indicated_c`, `indicated_age_hours`, `extrapolated`,
  `clamped`, `near_floor` and `floor_pinned` attributes. `extrapolated` is
  reach-filtered, like the snapshot's `extrapolated_points`: true only for a
  knot the forecast can reach whose trim span does not cover it — a knot
  outside the forecast's reach with zero evidence does **not** report it.
  `evidence_hours` is how many hours the
  trim window holds near that outdoor temperature: **0 means the point gets no
  new correction** — no evidence, no correction — and **not** that its trim is 0,
  because the trims have no leak. `indicated_c` is the correction the fit
  indicates right now, and the pair is what separates a trim pinned near the cap
  from one still being driven. `clamped` is a bool for the card;
  `clamped_points` names the actionable knots, `near_floor_points` the ones the
  write dead band holds just above the floor and `floor_pinned_points` the warm
  end the supply floor itself holds down.
- `sensor.qvantum_adaptive_curve_adjustment` — the shared adjustment, with
  `outdoor_c`, `solar_c` (with `solar_raw_c` — the request before
  `SOLAR_MAX_C` — and `solar_raw_source`: `emitter`, `curve`, or `null` when
  no conversion produced the value), `outdoor_temp_c`
  (the measured air temperature; `outdoor_c` is the *term*, in kelvin and
  clamped ±1 K, so the two must not be read as each other), `load_c`, `cop_c`, `precharge_c`,
  `wind_c`, `terms` (which of the six are switched on), `wind_valid` (the
  coupled fit), `wind_identifiable` (this house's own history holds a usable
  pair — a coupled fit or a stable winter pair; the fleet prior applying alone
  does not count, which is what the card needs since a winter pair can act
  while `wind_valid` is false), the
  evidence counts `wind_cold_hours` / `wind_required_cold_hours` and
  `wind_evidence_days` / `wind_required_days`, `trims`,
  `clamped`, `clamped_points`, `near_floor_points`, `clamped_floor_points`,
  `clamped_ceiling_points` and `floor_pinned_points` attributes, plus the
  load term's own inputs `load_power_mean_w`, `load_power_mean_electrical_w`,
  `air_delta_mean_k` and `load_power_coverage_hours`.
  Those two are the only part of `load_c` a reader cannot infer from the term:
  the mean refuses to publish below 30 minutes of observed evidence, so a
  `load_c` of `0.0` is either an observed balance or a window still filling
  after a restart, and the coverage is what tells them apart. The card
  uses `terms`/`wind_identifiable` to tell "switched on but idle" from
  "switched off", and to show the wind chip while it is off when the house
  has a usable pair of its own — that is the state that decides whether
  switching it on is worth anything locally. `wind_valid` (the coupled fit) is not
  that state: a winter pair can act while it is false.
- `sensor.qvantum_adaptive_curve_deviation` — computed supply at the measured
  outdoor minus `cal_heat_temp` (input 35), with `shadow`, `ready`, `blocker`
  and `baseline_auto` (baseline frozen while the pump was on Auto) attributes,
  plus `median_abs_c`, the signed `median_c`, `p95_abs_c`, `max_abs_c` and
  `window_hours` from the readiness window, `baseline_learned_hours`,
  `baseline_corrected` (whether the last learning attempt applied or was
  refused — the hours count attempts either way), `baseline_outdoor_min_c`,
  `baseline_outdoor_max_c` from the last baseline fit and `room_gain_c_per_c`
  (the pump's room-compensation gain — its own `room_comp_factor` when it
  reports one — removed from the deviation while the pump follows our table),
  plus `room_gain_measured_c_per_c` and `room_gain_measured_age_hours`: the
  **measured** slope and its age in whole hours, because the applied gain above
  may simply be the factor and a reader needs to tell a stale measurement from a
  changed setting.
  `extrapolated_points` lists the reachable curve points the trims cannot
  indicate anything at — more than `TRIM_MAX_DISTANCE_C` outside the span of the
  measured buckets, the same boundary `trim_residuals` damps to zero against —
  so their supply rests on the frozen table and readiness says nothing about
  them yet. It is deliberately **not** "outside the baseline's learning window" —
  that window is frozen at activation, and a winter moves outside it whatever
  the design does (`docs/heating-curve.md`). `pump_room_c` is
  the room value the pump's own compensation term was computed from: the
  configured reading (the external value in the external-sensor mode), with BT2
  standing in only when that reading is missing — and `pump_room_source` says
  which input produced it (`configured`, `bt2` or `none`; `blended` only in rows
  from builds before 2026-11-28), so a figure built on the fallback (an
  unconnected BT2 reports −30 °C) is recognisable in the same attributes.
  The indoor cap's three margins travel too: `indoor_margin_c` (the value the cap
  acts on), `indoor_margin_now_c` (the current reading) and
  `indoor_margin_mean_c` (the 24 h window mean). One number cannot separate a cap
  that **lags** a house that is warming from a cap that is **biased** — the two
  need opposite answers — so all three are published together. Beside them the
  **band** it was tested against: `indoor_cap_floor_c` on a cold house and
  `indoor_cap_ceiling_c` on a warm one (`None` on the idle side). `capped_by_indoor`
  says the adjustment was **moved**; the edge says against what, and it is the
  only thing that separates a real clamp from one that sat on its own edge.
  The `ready`/`blocker` attributes describe the baseline-vs-pump window, not
  this sensor's own value. Diagnostic entity, enabled by default.
  A failed forecast refetch does not immediately turn `blocker` into
  `forecast`: the previous hourly payload stands while it still covers the
  current hour and is under `FORECAST_REUSE_HOURS` old, because Open-Meteo
  answers a small fraction of requests with a 503 well inside its quota and the
  payload barely moves between two 15-minute cycles. `forecast_reused` in the
  config-entry diagnostics says whether the last cycle served that cached
  payload.
- `sensor.qvantum_adaptive_curve_room_error` — the **outcome**: the median
  `|indoor − target|` over the readiness window, with the signed `median_c`,
  `p90_abs_c`, `samples` and the `source` indoor metric as attributes. Readiness
  compares our baseline with the pump, which says nothing about the house once
  the curve is active; this measures whether the rooms actually follow the
  target, on whichever indoor sensor the trims are reading. Diagnostic entity.
- `sensor.qvantum_adaptive_curve_comfort` — the same window as **degree-hours
  below the comfort band** (`°C·h`): the band is the target ±0.5 K
  (`COMFORT_BAND_C`), an hour counts as *under* only below the band's lower
  edge and contributes `max(0, −(error + 0.5))` K for that hour — a room holding
  1.0 K below target accumulates 0.5 K·h per hour. The window is the readiness
  window cut at the last setpoint change (`_push_comfort_regime`): the recorder
  keeps no target history, so pooling hours judged by two targets would be
  wrong, and the stamp is in memory (after a restart the figure is `unknown`
  for ≤ 24 h). Attributes: `band_c`, `median_c`, `hours_under`,
  `hours_total`, `share_under` (%), `target_c`, `source`, and the local
  `[22, 06)` split `night_degree_hours_c_h` / `day_degree_hours_c_h`.
  `unknown` until `READY_MIN_HOURS` (24) usable hours exist inside the regime,
  never 0 in place of no data. Diagnostic entity, enabled by default. The
  comparable figure (`band_c`, `share_under`, `hours_under`, `hours_total`) is
  exported as `curve.comfort` in summary schema 32; raw K·h and the night/day
  split stay local.
- `sensor.qvantum_adaptive_curve_advice` — the same measurement as a **verdict**:
  `reduce` / `ok` / `increase`, from the signed `median_c` with a
  `CURVE_ADVICE_DEAD_BAND_C` (0.3 K) dead band, and `unknown` until
  `CURVE_ADVICE_MIN_HOURS` (24) hours of indoor error exist. It is the only
  curve signal that works **before readiness**: the trims say nothing in shadow
  because they only run while active, and readiness compares our baseline with
  the pump rather than the house with the target. The `applies_to` attribute
  says what the verdict describes: `pump` while the pump runs its own Auto
  curve, `table` when it runs a user-defined table (ours while the curve is
  active, otherwise whatever is configured there). It follows the pump's state,
  not our control mode: a reversion that could not be written leaves our table
  running while the mode is shadow. The deviation sensor's `shadow` attribute
  is the *pump's* state (`true` = holding 22 is Auto), kept under that name for
  the cached card; it is not "the module is in shadow mode".
  Main-UI entity, enabled by default. The state is deliberately untranslated:
  it is something to automate on, and a translated state would move with the UI
  language.
  This replaces the `heating_curve_advisor` that #263 added and #286 removed.
  That one ran a 6 h window with a ±1.0 K threshold, which contradicts what the
  trims are built on — a single mild evening is not evidence, and the
  integrator moves ~0.1 K/day with a two-day half-life. The verdict therefore
  reads the readiness window's median, not a fresh six hours.
- `sensor.qvantum_adaptive_curve_solar_model` — the **applied** trust in %
  (the day-block model's when it is valid, otherwise the hourly one), with the
  hourly coefficients (`a_w_per_k`, `b_m2`, `b_std_err`, `r2_opaque`,
  `r2_solar`) and a `model_daily` block carrying the day-block `a`, `b`, `t`,
  `r2`, `n_days`, the two window halves, the jackknife range, `trust` beside
  `trust_provisional` (what the t-gate alone would have applied — `trust` is 0
  on a refused model, so this is the only place the sensor shows how much
  evidence the window carried; never applied, `None` when no fit ran) and the
  gate `notes` that explain why a term is missing. Diagnostic entity.
- `sensor.qvantum_adaptive_curve_wind_model` — the wind term: state is the
  coefficient it **applies** (W/K per m/s), i.e. the local pair shrunk toward
  the fleet prior, or the fleet prior alone when the house has no usable pair
  of its own, or `unknown` when there is no loss coefficient to convert it
  against (0 would read as "no wind effect", which is a different answer).
  Attributes: `valid` (may the
  evidence pair act alone? — the pair named by `evidence`, not always the
  coupled one; the coupled column's verdict when the prior applies alone),
  `winter_valid` (the winter pair's own verdict), `evidence`
  (`coupled`/`winter`, `null` when the fleet prior applies alone),
  `relative_percent_per_ms`,
  `prior_percent_per_ms`, `term_enabled`, `applied_c`, `cold_hours` /
  `required_cold_hours`, `wind_hours`, and `t_stat`/`std_err`/`vif` **from the
  pair that supplied the evidence** — reading the coupled fields
  unconditionally left them null on exactly the rows a winter pair was acting
  on. `notes` is that pair's gate; `coupled_valid`/`coupled_notes` keep the
  coupled column's verdict readable beside it. This is the one entity that
  answers "is my wind term identified, and what is it using?" without a support
  dump. Diagnostic entity, enabled by default.
- `sensor.qvantum_adaptive_curve_coverage` — the per-point surface in one
  place: state is the number of extrapolated points, attributes carry both
  spans — `baseline_learned_min_c`/`max_c` (the baseline learning window,
  frozen at activation) and `trim_observed_min_c`/`max_c` (the trim buckets'
  span the extrapolated flags are measured against; the two routinely
  differ, and an earlier build published the baseline span under the name
  `observed_outdoor_*`, which made correct flags read as wrong against it)
  — plus `clamped_points`, `floor_pinned_points`,
  `near_floor_points`, `clamped_floor_points`, `clamped_ceiling_points`,
  `trim_evidence`
  and the trim fit's `trim_residual` with `trim_residual_age_hours`. The card
  reads the trim layer from here rather than from the deviation sensor, which
  does not carry it. Deliberately **disabled by default**: the repair issue is
  the notification and this is the detail.
- `switch.qvantum_adaptive_curve_control` — off = shadow, on = active writing.
  `qvantum.set_curve_control` with `mode: shadow|active` does the same from an
  automation.

### Activation and reversion

The switch never turns itself on, and the integration never activates the curve
on its own — it writes to the pump, so that decision is the user's. What it does
instead is **ask**: once `ready` has held for a day in shadow (the gate compares
a rolling window, so it can pass for one cycle and fail the next) it opens a
fixable repair issue with the figures the gate used — median, p95 and the
heating hours behind them — because a marginal pass (median 1.44 against 1.5) is
not the same decision as a comfortable one. The flow offers *activate* (the same
call the switch makes) or *not now*; a decline is remembered until readiness
lapses and returns, and the issue is only raised when the curve's transport can
write (`writable`), since without it the switch is unavailable. The streak's
stamp is persisted with the rest of the curve state (and dumped under
`curve.timestamps.ready_since_ts`), and a decline saves immediately, so
neither a restart inside the day-long hysteresis nor one right after
answering restarts the clock or re-asks. `ready_issue_declined` says which of the two happened — in the diagnostics, and in the summary export beside `writable`, because a pooled `ready: true` row is three installations without it: one whose transport cannot write and was therefore never asked, one that declined, and one that was asked and has not answered yet. The two booleans are policy, not measurement, so they carry nothing about the installation. The issue carries a **Learn more**
link, opened in a new window, to the README section that *describes* the curve —
what it is, how it learns, what it writes and what it does not touch — because
the feature is the integration's own and the explanation has to be ours. The
on/off instructions are in the issue text itself.

**The wind term gets a smaller version of the same invitation.** While the
curve is active and writing, wind evidence opens a fixable repair issue
asking whether to switch the optional wind term on, after it has held for a
day (`WIND_ISSUE_MIN_HOURS`). Evidence is either leg: a usable wind
coefficient of this house's own — a coupled fit or a stable winter pair
blended with the fleet prior, the same `wind_identifiable` state the card
reads (`wind_evidence` set) — or the measured volume behind those fits,
at least `DAILY_MIN_COLD_WIND_HOURS` cold, windy hours over at least
`DAILY_MIN_COLD_WIND_DAYS` days. The volume leg exists because a house can
record a season of such weather and still never produce a stable pair;
without it such a house would never be asked, even though the fleet prior
would apply the moment it said yes. The flow carries the numbers behind it
(the applied relative coefficient in %/ms and the cold, windy hours and days)
and offers *turn on* (the same `async_set_terms(wind=True)` the options box and
the service make) or *not now*. The term stays off by default and the switch
stays the user's; in shadow nothing is asked, because a term toggled there
changes no write. A decline is remembered until the wind evidence lapses —
neither leg holding, e.g. the 60-day window rolling into spring — switching
the curve off or losing write access does not re-ask, and one leg lapsing
while the other holds does not either — and both the
streak stamp and the decline persist (`curve.timestamps.wind_since_ts`,
`curve.wind_issue_declined`, the latter in the diagnostics only: the summary
export keeps its schema, because the invitation is policy rather than a curve
measurement).

`ready` becomes true when the **learned
baseline** — not the adjusted shadow — reproduces the pump over at least three
full local days: a median absolute deviation ≤ 1.5 °C and a 95th percentile
≤ 3.0 °C, over heating hours only (`heatingpower` above the same floor the
baseline fit uses). Idle hours sit at the min-supply clamp and no longer
describe the curve, and the module's own outdoor / solar / load
terms are deliberate — judging them against Auto would block activation
forever. The room-compensation term the firmware adds is removed first, on the
hours the pump followed our table, using the pump's own `room_comp_factor`.

The gates are calibrated to what a ten-degree seven-point table can
represent: even a converged baseline leaves roughly 1 °C of scatter across the
observed outdoor range, so a tighter median gate is unreachable by
construction.

**Readiness is a pre-activation question, so it is assessed in shadow only.**
While the curve writes, `ready` is not evaluated: `blocker` is `active` and no
median/p95 is published. The reason is arithmetic, not caution —
`cal_heat_temp` then follows our own table, so `baseline − cal` **is**
`−(trims + adjustment)`: a large trim (the module doing its job) reads as a
failing gate. Measured 2026-11-12 on the live install: median 1.84 °C against
trims of 1.44–1.50 °C at the two knots in use and a −0.15 °C shared
adjustment, signed median −1.84, p95 2.2 — a level, not a tail. The trims never
feed back into the baseline (`_async_learn_baseline` only runs on Auto), so the
figure could not have improved on its own: one installation had run active for
a month and would never have shown `ready` again.
`sensor.qvantum_adaptive_curve_room_error` is the outcome signal to watch
instead.

**In shadow the deviation still carries the pump's room term.** The term is
deliberately left in (see below), and the learned baseline has itself absorbed
its *linear* profile whenever `corrected_baseline` has run — the correction is
fitted to `cal_heat_temp`, which carries the term. What the deviation then holds
is the part a `slope · outdoor + intercept` correction could not absorb, because
the pump's room term is not linear in the outdoor temperature (and is clamped at
large factors). The term is large enough to matter: the uncorrected deviation
follows the room error with a measured slope of **4.98 °C/°C** against a
configured gain of 5.0, so a 0.5 K room error is 2.5 K of supply. A shadow
failure is therefore not evidence that the baseline is wrong, and a median of
0.61 °C (the uncorrected deviation on the live install, p95 1.36) says the
seven-point table reproduced that pump to well inside the gate. Settling the
shadow case needs a shadow installation's hourly series: the sign of a
correction depends on whether the baseline was corrected, which no exported
field carried before schema 10 added `room_error_median_abs_c`, the signed
`median_c` and `blocker`. It also only covers the outdoor range
the baseline was observed at — on a mild autumn that can be a handful of points
around 0–15 °C, while the cold end is extrapolated from the cached table. The
trims correct those points once the weather gets there, which is why a winter
curve should be watched rather than assumed. The 95th percentile replaces an absolute maximum because single
mode-switch hours are transients, not a curve error. The
`blocker` attribute names a missing required signal (`baseline`, `forecast`,
`window`, `median`, `max`) or one of the two regimes in which the gate is not
assessed: `active` — the curve is writing — and `user_defined` — the pump runs a
user-defined table we did not author. In the second the deviation is
`our baseline − cal_heat_temp` where `cal_heat_temp` follows somebody else's
curve (chosen in the app, the panel or a cloud profile, or left in the pump when
control was switched off), so neither a pass nor a failure describes the
baseline, and a pass must not raise the invitation: accepting it writes our
table. Measured on the pool 2026-11-27: three installations sat there (two had
never been active at all) and all three failed the median gate — 3.20, 1.89 and
19.26 °C — while one of them had passed at 1.27 °C on its own Auto curve seven
days earlier. The pump reports the regime as `curve_type_heating` 1
(`HeatingCurveType.USER_DEFINED`); a shadow installation on Auto reports 0.
A transient forecast failure counts as missing only
when no payload covering the current hour is still cached, so a sporadic
Open-Meteo 503 does not collapse the window. **The solar model is not a
readiness signal.** It is a switchable term: an invalid or absent fit leaves
`solar_c` at 0 and stays visible in `daily_solar_*` / `solar_*`, but it does not
block the startkontroll. Requiring it made a QA-15 without an indoor series sit
on `history` indefinitely even though its curve could run. `ready` is a signal, not an
activation. `ready` needs the recorder running with ≥ 90 % window coverage and
at least 24 heating hours: without hourly statistics the window stays
incomplete and `blocker` is `window`. The deviation sensor is a Diagnostic entity and is enabled by
default; it is informational and no longer feeds the readiness window.

Turning the switch on:

1. writes holding 24–30 while 22 is still Auto (firmware ignores the table, so
   a failed point changes nothing)
2. writes the parallel offset (holding 15) to 0
3. reads back and verifies all seven points
4. only then writes holding 22 to User defined

Active cycles write only points that changed by at least
`MIN_WRITE_DELTA_C` (0.75 K) against the integer the pump holds, one at a
time with a pause — plus a held warm knot that a stale value left breaking
the table's shape (forced down to its ideal rounding instead of dragging
the colder knots up to it), a knot the shape projection still has to raise,
and one outside the pump's limits, which are written whatever the dead band
says. Any failed write, an out-of-range or non-monotone table, or a lost
connection writes holding 22 back to Auto and turns the switch off. If the
pump is instead moved off User defined, the coordinator returns to shadow
without touching holding 22 and opens the `curve_left_user_defined` repair
issue, which is deleted again as soon as we are active and the pump follows us.
A reversion the module caused itself logs its reason at WARNING (INFO when the
user switched control off), so it is not mistaken for an external change in the
log. A revert that cannot be written is latched and
retried, so a lost connection cannot leave the integration claiming control:
the latch is persisted beside the mode, so it also survives a removal (the
hand-back runs when the mode is already `shadow` but the latch is set) and a
restore (a stored `active` mode whose baseline cannot be read back keeps the
revert obligation instead of silently becoming shadow).
Each reversion is also counted under a stable code — `switched_off`,
`write_failed`, `write_not_applied`, `points_unverified`, `point_not_stuck`,
`writes_disabled`, `no_device_id`, `table_invalid`, `pump_left_user_defined`
— beside the total, and the
counts travel in the summary export. The total says how often an installation
was kicked out; the code says whether it was the transport, the pump rejecting
a write, a table we computed wrong or the user switching control off, which are
four different fixes. A manual switch-off is counted under `switched_off` only
and never in the total: it is the user's decision, not a kick-out. Only an
active curve can be reverted, so a shadow coordinator counts neither. The demotion when the pump leaves User defined is
counted as `pump_left_user_defined` even though holding 22 is not written back:
the installation was kicked out, and the code is the only place that says it
was external control rather than a failure of ours.
Optional terms are persisted with the rest of the curve state and have a switch
in the integration's **Configure** dialog as well as in
`qvantum.set_curve_terms`. COP feedback, pre-charge and wind default to off; the
**solar term**, the **room-error integral** and the **load term** default to on
because their inputs are measured on your own history or readings, and each can
be switched off for an A/B (the room error is the outcome to compare). A switch
can silence a valid model, never force an invalid one — so "on" with an
unidentifiable *local* coefficient still applies nothing for the terms whose
coefficient is local. Wind is the exception: switched on, it applies the fleet
prior when the house has no usable pair of its own (below).

**One writer:** disable Home Assistant automations that write the curve offset
(holding 15) while the switch is on, otherwise solar gain is applied twice.
Reversion (active → shadow) writes holding 22 back to Auto and, as the one
exception, restores a parallel offset borrowed by the away hold; it does not
otherwise carry or restore a user's offset; leave the offset-writing
automations off until they are deliberately re-enabled.

**Removing the integration** reverts holding 22 to Auto, so the pump is not
left on a User-defined table with nothing to supervise it (the same guard that
runs when Modbus writes are turned off). This happens only on removal — a
reload, and Home Assistant shutting down, deliberately leave the written table
in place so the pump keeps heating with the last curve while nothing is
running.

**Reconfiguring away from Modbus** (to the cloud) hands it back too. The
destination's write rights are not known at that point — the cloud access level
arrives with the maintenance coordinator at setup — so the pump gets its own Auto
curve and the user activates the curve again on the new transport. A password
change on the **same** cloud account keeps it, like a Modbus→Modbus reconfigure;
switching to a different account hands it back too, because that account may not
be elevated.
The entry survives, so the removal hook would never fire; the reconfigure path
makes the call itself, and it reverts through the live coordinator (its control
lock) rather than a second client. That helper reverts through the entry's **live coordinator** when
there is one: its control lock stops the curve's own writes first, whereas a
temporary Modbus unit beside a loaded coordinator could be overtaken by a
scheduled write — and two clients would race for the pump's single TCP slot.
The temporary unit is only for removal, where nothing is loaded any more. A reconfigure that stays on Modbus with writes enabled keeps the
table, like a reload; unchecking Modbus writes in the same step is the existing
writes-off guard, which reverts it.

### Write policy

The coordinator does not write "whatever changed". Three rules keep the pump's
table stable, because the shared adjustment moves all seven knots together and
the registers hold whole degrees:

- **Only knots the forecast can reach** (`points_in_reach()` in
  `heating_curve.py`). The pump interpolates the table, so
  only the knot pair bracketing the outdoor temperature affects the supply it
  asks for. Knots below the coldest hour ahead in the forecast cannot be used before
  the next forecast arrives (the payload is refetched every cycle, 15
  minutes), so they keep the value already on the pump. Hours that already
  happened are ignored even though the payload carries them. One knot of margin (`REACH_MARGIN_KNOTS`) is kept
  below the coldest forecast hour — a forecast 10 K too warm still leaves every reachable segment
  with both endpoints written. There is no margin on the warm side: a warm
  overshoot only moves the pump onto a flatter, lower part of the curve that the
  supply floor already covers. The scope needs a reading, not a forecast: with
  no forecast it follows the measured outdoor temperature alone (a bracket
  around that reading), and when neither exists the scope is empty — no knot
  is rewritten for weather's sake and no curve-end counter day is marked,
  while a knot that must be written anyway (unreadable, or outside the pump's
  own limits) is still forced. A sensor can therefore show the ideal value for a knot the pump holds
  older — `write_scope` in the diagnostics lists the knots of the last active
  cycle.
- **A dead band per knot** (`MIN_WRITE_DELTA_C` = 0.75 K). A knot is rewritten
  only when the computed value is that far from the integer on the pump. Plain rounding rewrites at 0.5 °C,
  and a knot whose baseline plus trim ends near .5 — or a shared adjustment
  hovering around zero — then flips every cycle. Measured on a live
  installation, the +10 knot changed 32 times in two days that way, and each
  rewrite of the cold end moved a number no weather could read.
- **The table the pump will end up with is the one validated.** Holding a stale
  knot can invert the written table (+30 = 21 beside +20 = 20). When the knot
  that breaks the shape is a held one — out of reach, still inside the pump's
  limits — and its ideal rounding is lower, that knot is forced down to its
  ideal rounding: the warm stale knot is the culprit, not the colder knot it
  would otherwise drag up with it. Any other inversion is projected onto the
  non-decreasing shape by raising the colder knot, and a knot the projection
  has to raise is written even when it is out of reach. A knot left outside the pump's own
  supply limits — a lowered `max_heating_supply` — is brought inside them rather
  than triggering the safety reversion, and an unreadable knot is always
  written. The computed table is validated against the pump's limits and the
  shape *before* any of this; a write the firmware still rejects reverts the
  curve to Auto through the ordinary transport failure path.

**Why a cycle wrote nothing** is a separate field from the readiness `blocker`:
`write_blocked_by` on the deviation sensor (and in the card and diagnostics) is
`None` when a write was made or the module is not controlling, and otherwise
names the first veto of the cycle in code order: `not_writable`,
`no_device_id`, `pump_left_user_defined`, `table_invalid` (the computed table
failed the pump's limits or shape), `no_baseline` (no computed curve this
cycle), `outside_reach` (no knot the forecast can reach) or `dead_band` (the
reachable knots all sit within `MIN_WRITE_DELTA_C` of what the pump holds).
`outside_reach` and `dead_band` are deliberately apart: the first means the
weather cannot move the table, the second means the table is already where it
would be written. A veto that reverts the curve (`not_writable`, `no_device_id`,
`pump_left_user_defined`, `table_invalid`) is carried on the snapshot that lands
the module in shadow, so the card's chip is not gated on `active`; the next
shadow cycle clears it.

**Every applied write is journaled** (`write_journal`): the last 30 entries
inside 7 days, persisted with the curve state and exposed on the adjustment
sensor (newest last) and in diagnostics. Each entry carries the moment, the
knot, the pump's held value before and the written value after (integer
degrees), the delta, the driver — `trim` or `adjustment` for the dominant term,
`baseline` when no term moved (a knot the user edited in the app is walked
back to the frozen baseline), `shape` for a forced/projection repair,
`activation` for the initial table —
and the term breakdown at that cycle (rounded to 1 mK). The cap and the age
window are load-bearing: an unbounded log would grow in `.storage` forever and
push the entity's attributes toward Home Assistant's 16 KB state limit. The
journal never reaches the summary export: its counters rule is "counts, never
a log of when". The card's footer shows the newest entry; a write the transport
refused or reverted is not journaled (the revert counters own that).

### Away hold

The curve can hold the house a little lower while it is empty **without
touching the pump's room target (holding 12) or vacation mode**; the physical
actuator is the pump's heating-curve parallel offset (holding 15). Two local
entities carry it:
the switch `adaptive_curve_away_mode` and the number
`adaptive_curve_away_lowering` (1–6 K in 0.5 K steps, default 2 K). Both are
persisted in the curve store and **created on Modbus only**; they are offered
(available) only while the curve's transport can write **and the curve is
active** — otherwise the hold cannot act (`suspended_by: inactive` in
diagnostics while enabled in shadow). On **cloud**, the pump's own writable
`vacation_mode` switch (already in the switch platform, no elevated write
access needed) is the vacation mechanism instead; away entities, away return
and the DHW lowering number do not exist there, and cleanup removes any
leftover registry entries. A cloud state carried over from an earlier release
is forced off in `async_restore` (`enabled = False`, `ended_ts` set,
`return_ts`/`started_ts` cleared, persisted) so it cannot keep acting
invisibly; a borrowed DHW pair in that state is kept until the first cycle (or
removal) restores it. The room target (holding 12) is never written; the
parallel-offset actuator and the opt-in DHW lowering are the parts that write
pump settings while the hold is active.

**Parallel-offset actuator.** While the hold is active the coordinator borrows
the pump's `indoor_temperature_offset` (holding 15, int16 scale 1.0, range
−9…+9 °C; negative lowers the curve — `curve_offset_total` input 37 =
`cal_heat_temp − table(BT1)` measured −2.5 when the table gave 36.2 and
`cal_heat_temp` 33.6). The offset shift is
`delta = lowering × (f + h_est)`, where `f` is the pump's `room_comp_factor`
when `SensorMode.allows_target_temperature(sensor_mode)` (BT2 or external
sensor; 0 otherwise) and `h_est = |curve_slope(points, outdoor)|` is the local
heating-curve slope standing in for house feedback: equilibrium room lowering
is `delta / (f + h)`, not `delta / f`. Holding 15 is whole degrees, so
`applied = clamp(round(original − delta), −9, 9)`; the estimated actual room
lowering `(original − applied) / (f + h_est)` and `offset_limited_by = "range"`
are reported when the range saturates. A missing/invalid factor while room
compensation is active falls back to the conservative **0.5**; `f + h_est ≤ 0`
suspends with `no_gain_model`. Modes 0/2/3 get `f = 0` and `delta = lowering ×
h_est` (the offset is written; whether firmware applies the room term there is
not measured). An external offset change after ours was seen releases the
override (`external_change`), an unwritable transport keeps the original
persisted, restore happens on return/warm-up, switch off, vacation, shadow
reversion (the one exception to the parallel-offset rule below), reload/restart
and entry removal. Curve activation zeroes holding 15, so an active away hold
re-borrows 0 after activation.

The mechanism is one substitution: while away is on (and the pump's own
`vacation_mode` is off), the curve uses an **effective target**
`min(target, max(target − lowering, 16 °C))` for the load term, the indoor cap,
`room_error`, the room-error series and the comfort window — never lifting a
target already at or below the 16 °C floor. Because the target changes through the same path as a
user setpoint change, the cap window clears and the room integral resets on the
transition, in both directions. The pump's own room term still sees the real
target, and `pump_room_error` is untouched. The pump's `vacation_mode` (cloud
switch or Modbus input 170) suspends the hold: the pump's own vacation then
owns the deviation.

Trims are not learned while the hold is effective (the house is deliberately
below its target, which would read as under-heating), and the seven-day trim
observation window is cut at `away.ended_ts`, so the away hours leave the window
once the hold ends.
A return time is set with the `adaptive_curve_away_return` datetime entity
(`away_return_ts`, persisted with the hold). The hold is released before that
time for a **learned warm-up lead**, not a fixed window:

- **Observed room rate first.** The recorder gives the actual room recovery
  rate per 5 K outdoor bucket: the p75 of the hourly `room_temp_external` rise
  among high-power hours (≥ 70 % of the bucket capacity, at least 24 samples).
  The lead is `lowering / rate`, clamped to 1–72 h. This is the room's response
  and is preferred over the envelope.
- **Envelope fallback.** Without an observed rate the identified envelope gives
  `τ = C / UA`, the full-output equilibrium is
  `T∞ = T_ute + (P + G) / UA` (P = learnt p95 of the hourly **maximum**
  `heatingpower` per 5 K bucket — a duty-cycle mean understates the ceiling;
  G = identified standing gains `thermal_gain_k_per_h · C`), and the lead is
  `τ · ln((T∞ − T_away) / (T∞ − target))` hours. The fallback is gated on at
  least `AWAY_WARMUP_MIN_EPISODES` (5) decay episodes behind `τ`. When `T∞`
  cannot reach the target the cap 72 h is returned and the source says
  `cannot_recover` instead of silently behaving like a normal lead.
- **Fallback and duration cap.** Any missing input — envelope, capacity, rate
  or outdoor — falls back to `AWAY_RETURN_WARMUP_HOURS` (2 h). The lead is
  capped at half the hold's duration (`away.started_ts` → `return_ts`) so a
  trip shorter than the lead still gets a lowered hold before the warm-up;
  `warmup_duration_capped` says so. Note the envelope number is an **upper bound
  for the building mass**, not the room's return: measured live (UA 82.7 W/K,
  τ 289.5 h, C 23.9 kWh/K, p95 peak 2.34 kW) the envelope gives ~62 h for 2 K,
  while the observed room rate gives a much shorter, room-side lead.

During the warm-up window the real target stands and `suspended_by` is
`return_warmup`; once the return time has passed the hold ends and `ended_ts`
is stamped.

**DHW lowering.** The number `adaptive_curve_away_dhw_lowering` (0–10 K in
1 K steps, default 0 = off) shifts the normal tap-water pair down by the same
amount while the hold is active: `start' = start − d`, `stop' = stop − d`, so
the band width and `start < stop` are preserved. The shift is limited by the
datasheet range (`MODBUS_HOLDING_RANGE` holding 56/57, 20–80 °C):
`d ≤ start − 20` and `d ≤ 80 − stop`; the integration's own 50 °C UI floor does
not bind. It writes through `async_set_tap_water` on either transport and
restores the original pair on return/warm-up, switch off, vacation, shadow
reversion, external change or entry removal; reload/shutdown leave the pair
(and restart resumes the hold and restores it). The state machine persists the
original/applied pair in `away` (`dhw_lowering_c`, `dhw_original_pair`,
`dhw_applied_pair`, `dhw_since_ts`, `dhw_seen_applied`, `dhw_released_by`).
The curve store is restored **before** the first main poll so the capacity
override is registered before the issue sync; while the pump holds the shifted
pair the coordinator derives `tap_water_capacity_target` from the original
pair and suppresses the unmapped-pair issue. A pair changed by the app or the
pump after ours was seen releases the override (`external_change`) instead of
fighting it; a cloud poll still reporting the old pair is not an external
change. An unwritable transport releases the override, logs a warning and
keeps the original pair persisted for a later writable cycle. The extra-DHW
pair and `dhw_mode` are never touched. Both actuator state machines run under
one dedicated lock: a switch-off, return, vacation or reversion that arrives
while a pump write is in flight waits for it and then restores from the freshly
read pair, so a release can never clear the original pair an in-flight sync is
about to book as applied.

The diagnostics' curve block carries `away` (`enabled`, `lowering_c`,
`effective_target_c`, `suspended_by`, `ended_ts`, `return_ts`, and the learnt
`warmup_hours` / `warmup_source` / `warmup_duration_capped`; the learnt tables
are `warmup_capacity` (p95 of hourly peaks), `warmup_rate` (observed room K/h)
and their stamp `warmup_capacity_ts` at the curve-block top level, plus the DHW
fields `dhw_lowering_c`, `dhw_original_pair`, `dhw_applied_pair`,
`dhw_since_ts`, `dhw_suspended_by`, `dhw_restore_pending`, `dhw_seen_applied`
and `dhw_released_by`; offset fields `offset_original_c`, `offset_applied_c`,
`offset_delta_c`, `offset_actual_room_lowering_c`, `offset_limited_by`,
`offset_since_ts`, `offset_suspended_by`, `offset_restore_pending`,
`offset_seen_applied`, `offset_released_by`). The deviation sensor exposes the
panel-facing subset as flat `away_*` attributes (`away_enabled`,
`away_lowering_c`, `away_effective_target_c`, `away_suspended_by`, the offset
original/applied/delta/actual-room-lowering/limited-by/suspended-by fields and
the DHW lowering/original-pair/applied-pair/suspended-by fields); the full
state history stays in diagnostics. No summary field and no schema change: this
is local regulation state.

### Internal gains (opt-in)

The opt-in `internal_gain` term lowers the supply in the hours the house
reliably gains internal heat (cooking, TV, people). It is a **diurnal profile**
learned from the installation's own recorder statistics — the last **30 days**
of hourly `room_temp_external` (or the selected indoor series) and
`heatingpower` — plus the archive GHI, sliced in the daily calibration like the
solar model:

- **Qualifying hours:** the pump is heating (`heatingpower >= 50 W`) and the
  archived GHI is at or below 20 W/m²; sunlit hours belong to the solar term
  and are excluded from both the fit and the application (missing GHI is not
  evidence of shade and also suppresses the term).
- **Fit:** each day's own mean residual minus the target is subtracted so only
  within-day structure remains (days with fewer than four qualifying hours are
  skipped); hours are grouped into 24 hourly buckets of the local day, one
  anomaly per day per hour. An hour acts only when it has ≥
  `INTERNAL_GAIN_MIN_DAYS` (21) days, a day-clustered one-sided t-statistic
  ≥ 3.0 (`INTERNAL_GAIN_MIN_T`), and a positive mean in **both** halves of the
  window. An invalid fit still publishes its numbers but acts on nothing and
  replaces any older profile.
- **Application:** one-sided downward:
  `−clamp(room_gain_c · anomaly, 1.5 K, 0)`, where `anomaly` is the current
  hour's bucket or the next hour's when that is larger (`INTERNAL_GAIN_LEAD_HOURS`
  = 1, wrapping at midnight) — the term is clock-driven feed-forward, so the
  reduction starts before the learned gain hour instead of after the room has
  warmed, and a gain confined to 19–21 is applied at its own amplitude in all
  three hours. Gated on the applied reduction reaching
  `INTERNAL_GAIN_MIN_APPLIED_C` (0.25 K) and on the profile being at most 48 h
  old (`INTERNAL_GAIN_PROFILE_MAX_AGE_HOURS`). `room_gain_c` is the pump's own
  factor; without it the term is inert. Sunny current hours (forecast GHI >
  20 W/m²) suppress it, as does an active away hold. A stored profile from the
  earlier 3-hour scheme carries no `"kind": "hourly"` marker and is dropped on
  restore, never reinterpreted (its keys 0, 3, … 21 are valid hours now); the
  term stays inert until the next daily calibration refits it. The
  profile is cleared on a setpoint change and on reversion. Away holds are
  persisted as bounded intervals (`away.intervals`, pruned outside the 30-day
  window, max 8); while a hold is active the fit is skipped, and after it ends
  the timestamps inside those intervals are excluded from the errors/power
  maps (a day split below 4 qualifying hours drops through
  `INTERNAL_GAIN_MIN_DAY_HOURS`), so pre-away data is kept and the profile
  recovers immediately instead of restarting at `away.ended_ts`. There is no
  legacy reconstruction: a state without `intervals` excludes nothing.
- **Surfaces:** `internal_gain_c` in the adjustment breakdown, snapshot,
  deviation sensor attributes, diagnostics (`internal_gain` block with buckets,
  per-bucket t and days, age/stale, excluded sunny hours) and the card term row
  (the kelvin correction while enabled, `ingen giltig profil` instead of "off"
  when enabled without a valid profile, and off only when the switch is off;
  the switch is in the options dialog and `qvantum.set_curve_terms`).
  `qvantum.recalibrate` returns a short summary (`internal_gain_valid`,
  `internal_gain_days`, `internal_gain_t_max`, `internal_gain_buckets_c`,
  `internal_gain_age_hours`) so the profile can be judged without opening the
  dump. The profile is exported in the summary (schema 33, `curve.internal_gain`:
  `valid`, `sample_days`, `t_max`, 24 hourly `buckets_c`, `applied_max_c`,
  `room_gain_c`, `stale`, `ghi_excluded_hours`, `enabled`) even while the term
  is off, so the pool can measure how often a diurnal internal-gain pattern is
  identifiable across installations. Schema 33 changed `buckets_c` from eight
  3-hour block means to 24 hourly buckets (schema 31/32 rows carry the block
  means under the same key).

### Optional terms

Control-loop terms beyond the three forecast terms only act while the curve is
active, and are switched with `qvantum.set_curve_terms` (persisted in the curve
Store). The three caller-supplied terms (COP feedback, pre-charge, room
integral) are sanitised at the `compute_curve` boundary: a non-finite value
reads as 0.0 rather than clamping the shared total to its maximum. The **room-error integral**, the **solar term** and the **load term** are on by default (their inputs are
measured; see *Room-error integral* above) and the rest are off, because they
rest on models that are heuristic or identified per installation:

- **Load term** (`load: false` disables it) is the one-sided reduction when the
  measured heating power (a 2 h mean over whole compressor cycles, idle time
  included) falls below the model demand at the target indoor temperature. It
  is already gated by the hourly model's `r2_opaque ≥ 0.3`; the switch silences
  it on its own so an installation can run an A/B (or stop it explicitly when
  the gate would let it act but the house does not agree).

- **COP feedback** (`cop_feedback: true`) reduces the shared adjustment, by
  at most 1 °C, when the instantaneous heating COP falls below a learned
  reference for the current outdoor temperature bucket (5 °C buckets, EMA).
  The reference needs at least 12 samples in the bucket before the term may
  act; it is learned from `cop_heating` whenever the term is not correcting
  and frozen during a correction so the loop has a stable target. The term is
  one-sided downward, applies only while the pump is heating, and never
  fights the indoor cap or the total clamp. Freezing the reference only
  affects the COP loop; the baseline shape learning is untouched.
- **Cold-snap pre-charge** (`precharge: true`) raises the shared adjustment,
  by at most 1.5 °C, when the forecast drops at least 4 K within the next 8
  hours (the minimum over that horizon, not the last hour; a non-finite hour
  is treated as missing). It is one-sided
  upward and skipped when the previous cycle was already capped or at the
  positive total clamp; the indoor cap remains the final veto for a warm
  house and the pump's max supply bounds every point. The cap needs a **fresh
  indoor reading** to act at all: it is fed from the room error and keeps 24 h
  of samples, so without an indoor sensor (`sensor_mode` DISABLED / BT3 / AUX)
  it is inert and nothing brakes the curve in a warm house. The diagnostics
  report `indoor_cap_armed`, `indoor_margin_c` and its two inputs
  `indoor_margin_now_c` / `indoor_margin_mean_c` so that state is visible rather
  than inferred from a warm room.

  The band is `±(INDOOR_CAP_C + margin)` and only one side applies per cycle:
  a warm house caps the adjustment under a ceiling of `INDOOR_CAP_C − margin`,
  a cold one lifts it over a floor of `−(INDOOR_CAP_C + margin)`, and a margin of
  exactly 0.0 is the middle where neither applies. **`capped_by_indoor` means the
  value moved**, not that it touched the edge: the edge follows the 24 h mean, so
  an adjustment already clamped once sits *on* it next cycle, and the sum of
  seven floats lands within a few ulp of the edge it is compared against.
  Measured 2026-11-26: total `−0.9562499999999993` against a floor of `−0.95625`,
  i.e. 7e-16 — the cap assigned the floor, changed nothing, reported itself
  binding, and paused the trim loop (which stops while the cap binds, because a
  loop cannot integrate toward a target the cap refuses). `CAP_EPSILON_C = 1e-9`
  is the tolerance, and `indoor_cap_floor_c` / `indoor_cap_ceiling_c` are dumped
  beside the flag so the edge can be checked instead of inferred.

  Three rules keep the window honest, each added after a measurement rather
  than in advance. A **setpoint change clears the window**, because averaging
  across it judges the house by a target it no longer has — raising the target
  20.0 → 20.5 left the cap reading +0.35 K warm while the house was 0.4 K cold.
  A **cold house follows the current reading**, not the mean, because refusing
  to cut heat from a house already below target is the cap's protective job and
  a day of smoothing delays it by a day; the warm side keeps the mean, since one
  warm afternoon must not veto the curve. And a reading that **exists but is
  unusable** (a placeholder BT2, a probe the pump reports as absent) **clears
  the window**, because it describes a value the cap refuses and would otherwise
  keep capping on its old mean for a day; a merely missing reading keeps the
  window, since a transient dropout must not wipe a real 24 h mean. The
  configured reading must itself be plausible before it is used, otherwise a
  BT2 that passed its own gates stands in. The first rule mirrors
  `active_since_ts` in the room-gain fit, which refuses to pool hours across a
  table change for the same reason.

### Solar model

The fit uses recorder long-term statistics (`heatingpower`, outdoor and indoor
temperature, 60 days hourly) plus Open-Meteo GHI history, refreshed daily. The
stamp is persisted, so a restart does not refit — the archive read is the
expensive half and the archive itself only changes once a day. The
same requests also carry 10 m wind (`wind_speed_10m`, requested with
`wind_speed_unit=ms` — the API default is km/h and a silent unit mismatch would
read as a calibration result), and the day blocks hold it as `Σ(v·ΔT)` — the form wind
takes physically, since it multiplies the envelope loss instead of shifting it.
The column is fitted as a **fourth regressor** of the same daily balance
(`SolarDailyModel` carries `w_per_ms`, `w_std_err`, `w_t_stat`, `wind_hours`,
`wind_cold_hours`, `wind_evidence_days`, `wind_vif`, `wind_valid`, `wind_notes`
and the half-split `w`) —
`Q = a·ΣΔT + w·Σ(v·ΔT) + c·hours − b·ΣGHI`, because wind multiplies the envelope
loss rather than shifting it — and only where the three-column balance is
already valid. A payload without wind produces the same days with
`wind_hours = 0`, because "not measured" is not "calm".

The column is **persisted with the model** (`_daily_to_state` /
`_daily_from_state`): the calibration runs at most once a day, so a field left
out of the store would silently switch the term off after every restart until
the next attempt, and the dump would report zeros instead of "not measured". An
older payload without the keys restores as "no wind column", which is the
correct reading.

`w` is reported with `wind_valid`, which is false whenever a gate fails: fewer
than `DAILY_MIN_COLD_WIND_HOURS` (200) hours that are both cold
(`WIND_EVIDENCE_MIN_DELTA_T_K` = 15 K) and windy (`WIND_EVIDENCE_MIN_MS` =
4 m/s — a windy mild hour is a reading, not evidence), fewer than
`DAILY_MIN_COLD_WIND_DAYS` (10) **days** carrying at least
`DAILY_MIN_COLD_WIND_HOURS_PER_DAY` (3) such hours, `t < 2.5`, a negative
coefficient, a coefficient that would more than double the loss at
`DAILY_WIND_REFERENCE_MS` (5 m/s) — the fit gate's bound is
`DAILY_MAX_WIND_FRACTION` times the fit's own `a` (the point of use checks the
same bound against the identified envelope loss where efficiency has one) — an
aperture that moved more than
`DAILY_JACKKNIFE_BAND` (±50 %) away from the three-column point estimate (the
wind column absorbing the solar signal), two
window halves that disagree on `w` by more than `DAILY_WIND_HALF_Z` (2.5)
joint standard errors — `|w₁ − w₂| > 2.5·√(se₁² + se₂²)`; a drift rather than
a sensitivity. (Until 2026-12-25 this was a fixed ±50% band on each half,
which refused the pool's ordinary shape — ~30-day halves whose standard
errors exceed their gap — as readily as a real drift; the jackknife band
below is unchanged, because leave-one-out refits share n−1 days and their
spread is not sampling noise of that kind.) Or a solution resting on a single
day. The
collinearity of the interaction column (`wind_vif`) is published with the
coefficient but not gated: measured 1.6–2.2 on real windows, so it is not what
breaks such a fit. At a partial R² ≥ 0.999 the column is too collinear to
quote a VIF for, so the field is `null` rather than infinite — an infinite
value would make the whole summary row unparseable instead of one field
missing. The same finiteness rule holds at the curve's other boundaries: a
non-finite outdoor reading or target gives no deviation, and a restored fit
whose core fields are non-finite is dropped rather than clamped into
evidence. A `t` that cannot be formed because the standard error is
numerically zero is the opposite of a failed gate: the coefficient is exact,
and both the gate and the shrinkage weight treat it as full evidence.

The two evidence counts answer different questions, which is why both exist.
Hours are the **volume** bar. Days are the **degrees-of-freedom** bar: the fit
regresses one point per day block, so 200 h can be 15 days × 13 h (identifiable)
or 4 days × 50 h (one weather episode, with no cross-day variation to identify
`w` from) — and the hour count cannot tell them apart. Measured 2026-11-03: the
owner's QE-6 held 3 cold+windy hours on a **single** day over 60 days, and the
summary pool's median is 4.5 h against the 200 h bar. So the hours gate is a
statement about the climate, not about identifiability; the day gate is the one
that would notice.

#### The winter fit, and why the wind term was unreachable

The coupled fit above runs only where the three-column balance already holds,
and that balance needs day-to-day GHI variation. A Nordic winter does not carry
it: measured 2026-12-02 on the owner's QE-6, mean daily ΣGHI was **0.38 kWh/m²**
in the cold half against 0.93 in the mild one, and 8 of 25 days cleared
0.5 kWh/m². The wind evidence needs the opposite condition — ΔT ≥ 15 K, which
only winter supplies — so the two requirements are nearly **disjoint**, and the
pool shows what that costs: **0 of 26 rows** have an identifiable `w`, median
66.5 cold+windy hours against the 200 h bar. On this installation the window
held **231 hours over 15 days** while the solar balance was refused on
`t 1.54 < 2.5`: the term was unreachable in the only season that carries its
evidence.

`_fit_winter_wind` therefore drops the GHI column entirely and fits

```
Q = a·ΣΔT + c·hours + w·Σ(v·ΔT)
```

so the coefficient no longer waits on an aperture it does not use. The loss
coefficient comes out of the *same* fit that carries `w` — the self-consistency
the coupled version requires — and the plausibility bound against `a` stays,
refusing when there is no positive loss to bound against (the coupled fit never
sees that case, because `fit_daily_solar_model` refuses `a ≤ 0` upstream; this
one runs on exactly those windows), because "wind may at most double the loss at
5 m/s" is a statement about wind, not about the sun. The gates that remain are the ones that need no aperture,
in this order: the two evidence bars, `w ≥ 0`, the `a`-relative bound, both
halves agreeing and the one-day-out band, then t ≥ 2.5
(`DAILY_MIN_WIND_T_STAT`). Stability is judged before significance because a
drifting coefficient is exactly what a low pooled t looks like from the
inside (the misspecified residuals inflate the standard error): checking t
first classified the canonical drift case as mere low significance, and the
shrinkage then applied it at up to ~61 % weight. Only
the "aperture moved" check is gone, because there is no aperture to compare.
Here as in every gate below, a `t` that cannot be formed because the standard
error is numerically zero counts as exact evidence, not as a failed gate.

`w_per_ms_winter`, `w_t_stat_winter`, `a_w_per_k_winter`, `wind_winter_vif`,
`wind_winter_valid`, `wind_winter_unstable` and `wind_winter_notes` sit beside
the coupled pair. `wind_winter_valid` says whether the pair could act
**alone**, and it almost
never does (0 of 9 pool rows) — but from v26 the winter pair is the applied
term's *evidence* whenever the coupled fit failed, because that is the fit that
exists in a window whose solar balance was refused. It acts through the
shrinkage described above, never at its own face value. One refusal is
excepted: a pair refused for *instability* — halves disagreeing beyond their
joint standard error, jackknife disagreement, or a half too short to check
(`wind_winter_unstable`) — is not evidence at any weight and never reaches
the shrinkage (it falls back to the fleet prior alone, like no pair). A
t-refused **and stable** pair still does. Measured on this window
the decoupled fit gives `w = 0.71 ± 1.37` (`t 0.52`, VIF 1.40); that is below
every t-gate, and it is exactly why the term needs the fleet prior rather than a
local decision.

#### The COP column

`_fit_cop_pair` fits the same balance with the pump's daily COP as a fourth
column — the day's heat in kWh over the compressor electricity the counter
recorded for the hours it actually covered, so a day with a recorder gap
does not borrow another hour's energy: publishes
`a_w_per_k_cop`, `b_m2_cop`, `cop_lambda_wh_per_cop`, `cop_lambda_t_stat` and
`cop_days`, and applies none of it. The COP column is dimensionless and the
target is a day's Wh, so its coefficient is **Wh per COP unit**; it was named
`…_w_per_cop` until the unit was written into the name. A future change to the
column's *meaning* must invalidate the whole COP block in the store (`a_cop`,
`b_cop`, `cop_lambda`, `cop_lambda_t`, `cop_days`) together, never one coefficient alone: they
are one identification, and a lambda from another estimator beside an
unchanged `a_cop` cannot be read.

The measurement that motivates it: on the cold half, `a` is **−10.4 W/K**
without the column and **+93.9** with it, against an envelope loss identified
*independently* from the indoor decay (`efficiency.heat_loss_w_per_k`,
89.5 W/K — it never reads the heat meter). Over the whole window the column
gives `a = 97.8`. That agreement is what makes it more than a statistical
repair.

The measurement that withholds it: `b` moves **29–47 %** in the windows the
column rescues (11-25: 3.01 → 2.08 m², 10-28: 3.04 → 1.60), and the column is
partly circular — COP is `Q/electricity`, so it shares a term with the
dependent variable. As a control, the day's compressor **electricity** (which
does not) lifts the number of valid windows from 1/19 to 2/19 where COP lifts
it to 5/19. Until the pool says whether `a_cop` lands on the identified loss
elsewhere *and* whether `b` moves the same way, the pair is evidence, not a
model.

Both pairs ride the same `model_daily` block (diagnostics) and the same curve
block of the summary export (schema 23), and both are computed **before** the
gates, so a refused window carries them too — which is the only kind of window
that exists right now.

The **wind term** is optional and off by default
(`qvantum.set_curve_terms: wind: true`), like the other optional terms. While
the curve is active and wind evidence exists — the house's own usable
coefficient (`wind_evidence` set) or a measured cold+windy volume past the
fits' gates (200 h / 10 days) — the integration asks once through a repair
issue (above); it never switches the term on itself. When enabled, it adds

```
wind_c = −slope · k · v̄ · (indoor_target − outdoor)            0 ≤ wind_c ≤ WIND_MAX_C (2 °C)
```

with `v̄` the mean of the available hours in the next `WIND_SMOOTH_HOURS` (3) (a
missing hour is skipped, never counted as calm), `−slope` because extra loss
raises the supply, and `k` the **relative** coefficient — a fraction of the
envelope loss per m/s. Its denominator is the house's **identified envelope
loss** (`efficiency.heat_loss_w_per_k`) when that exists, else the day-block
fit's own `a`: the fit's `a` is collinear with the wind column and the
intercept in the same balance and sits well below the identified loss when
the day-block energy under-books — pool 2026-12-27, five of eight winter pairs
at 0.30–0.73 of the identified loss and the live window 10.9 against 86.0 W/K
(through-origin slope over the same days 87.8 W/K) — so dividing by it inflated
`w / a` eight-fold (13.2 vs 1.67 %/ms). The double-the-loss-at-5-m/s bound
(`DAILY_MAX_WIND_FRACTION` at `DAILY_WIND_REFERENCE_MS`) uses the same
denominator.

**The prior is a QE figure**: all seven pooled pairs are QE (one carrying `QE-4`,
the rest inferred from the answered metrics on a full Modbus payload). The relative
form normalises house *size*, not envelope *composition* — an exhaust-air QE's
loss includes the ventilation stream, whose wind coupling need not match a
naturally ventilated QA/QH or a QG — so the value is not claimed
family-independent, and no winter pair exists outside QE yet.

`k` is a **shrinkage** of the installation's own fit toward the fleet prior
`WIND_RELATIVE_PRIOR_PER_MS` (0.0194, i.e. 1.94 %/ms), weighted
`t²/(t²+4)` — the same shrinkage the solar aperture uses. This is the one term a
house cannot identify alone: measured 2026-12-09 on the live install, the
day-block fit gave 1.39 W/K per m/s and a night/constant-temperature fit of the
*same* house over 584 overcast night hours gave 0.71 — a factor of two apart at
t 1.34 and 1.17 respectively. The fleet identifies it: seven winter pairs pool
to 1.94 ± 0.46 %/ms at t 4.22 with no detectable heterogeneity (Q 3.25 on 6 df,
re-pooled 2026-12-27 with the relative coefficient divided by the identified
envelope loss — the earlier 2.81 ± 0.72 divided by each fit's own `a` and
inflated every ratio the same way),
so a local pair refines the prior instead of replacing it. The winter pair is
used as evidence whenever it carries numbers and is not unstable — its own
`wind_winter_valid` says whether it may act *alone*, and the weight is what
decides how much of it acts. An unstable pair (`wind_winter_unstable`) is
excluded from the shrinkage outright: shrinkage weights evidence, it does not
rehabilitate a pair its own halves disown.

**With no usable local pair the prior applies alone.** The ±50% halves band
refused every fitted winter pair in the pool — their halves disagree inside
their own noise — and no coupled fit is ever valid, so requiring a local pair
left the term dead on every installation (2 of 210 rows ever carried a
non-zero `wind_c`, both before the instability refusal was repaired). The
band has since been replaced by the standard-error test above, which
classifies those halves stable; the prior-alone rule stays, because some
houses will still hold no usable pair and the fleet figure needs no local
proof. The fleet figure is identified where no house can be, the term
stays off by default, and the user's switch is the consent — so switched on,
a house with no pair of its own gets the prior, and an unstable pair falls
back to it like no pair at all. The invitation above is not repointed at
the prior either: it asks when the house has evidence of its own — a usable
pair, or a season of cold, windy hours past the fits' own volume gates —
and the prior is what then applies when no pair is usable.
It is one-sided and bounded, folded into the shared adjustment, and still subject
to the indoor cap and the total clamp. A payload without wind, or an indoor
target at or below the outdoor temperature, yields 0. The config-entry diagnostics report `forecast_wind_ms` (the
10 m grid value for the current hour, i.e. the site proxy any wind figure
rests on), `forecast_wind_available`, the applied `wind_c`, and the whole wind
column under `model_daily`; the adjustment sensor carries `wind_c` next to the
other terms.

Note what the input is: 10 m wind on a weather-grid cell, not the wind at the
house. Shelter is a site property no payload carries: a local fit measures it
(biased low where the grid over-reports), the fleet prior does not — so a
sheltered house switched on gets the fleet coefficient against grid wind that
overstates its site wind, bounded by the same 2 K cap. The invitation's
volume leg counts grid weather too, so it may ask such a house on volume
its site never felt; declining is then the expected answer, and the flow
shows the fleet figure it would apply.

An attempt that cannot fetch its inputs retries within the hour
(`CALIBRATION_RETRY_HOURS`) instead of waiting the full day, so one network
hiccup does not freeze the model; a completed attempt — fit accepted or
rejected — waits the full interval (`CALIBRATION_REFRESH_HOURS`), because the
inputs cannot change in an hour. An attempt interrupted before it produced an
outcome (a stamp with no result) retries within the hour on the same terms. A
missing HA location is not an attempt at all and stamps nothing, so
configuring one later calibrates on the next cycle. The outcome is persisted
and exposed as `calibration_ok`. If you do not want to wait (you changed the
indoor sensor, filled a data gap, or are checking whether the wind column is
identifiable at all), **Actions → Qvantum: Recalibrate**
(`qvantum.recalibrate`) runs the attempt immediately and answers with the model
state: day count, whether the daily model passed, and the wind column's hours,
validity and notes. It also recomputes the curve snapshot, so the sensors show
the new column immediately instead of at the next 15-minute cycle. It writes
nothing to the pump.
`a` (W/K), `b` (m²) and a continuous trust in [0, 1] from `b`'s t-statistic
are computed from your house's data — nothing is hand-tuned. Weak evidence
keeps the solar term tiny automatically, and GHI is smoothed with an
exponential kernel so one cloud cannot swing the curve.

The aperture is identified from the **daily energy balance**:

```
Q_day ≈ a · ΣΔT + c·hours − b · ΣGHI    (Σ over every hour of the UTC day)
```

`hours` is the day's joined hours: a day whose recorder covered 20 of 24
carries 20 hours of standing loss, not 24. `c` is therefore a loss per hour,
the same meaning the hourly model's intercept has, and the intercept column of
the fit is the hour count itself.

Idle hours contribute `q = 0` instead of being dropped. That matters because
the heating hours are a *selected* sample: on a sunny day the pump's own room
term has already stopped the circuit, so exactly the hours that carry the
solar signal are the ones a heating-hour fit never sees. Identified per hour
the same data even flips the sign (the pump's recovery runs cluster in the
low-sun hours), which is why the day block is the smallest window used.

The day-block model is **gated**: at least 20 usable days (≥ 20 h of data and
≥ 5 heating hours each), a positive loss coefficient and aperture, `b`'s
t-statistic ≥ 2.5 (a `t` that cannot be formed from a numerically zero standard
error is exact evidence, not a missing one), R² ≥ 0.85, a leave-one-day-out check that no single day
moves `b` by more than ±50 % **and that no refit leaves the plausible range
`(0, 10]` m²** — the bound the point estimate is held to applies to the string
too — and a **sign check on the two window halves**: both must be positive,
and an unfittable half refuses too. Sign only, no magnitude band: the older
half of a shoulder-season window is routinely low-information, so a band
would refuse most windows; what a drift breaks is the sign. When a gate fails the model is *invalid*: it
returns zero coefficients, contributes nothing, and never preserves an older
aperture. The solar term does not then go to zero — it **falls back to the
hourly fit** (below), and is 0 only when that fit is unusable too. Because the
evidence is measured in heating days, a fresh install needs a few weeks of
heating season before the day-block term appears.

A window the gates refuse still carries the evidence that refused it: the two
half-window apertures and the leave-one-day-out band are computed **before** the
gates, because they are the fields that separate "unusable everywhere" from
"one stretch of the window". Measured 2026-12-02 on the owner's QE-6: the live
window was refused on `t 1.54 < 2.5` (R² 0.60 also failed) and reported both
halves and both jackknife ends as `null` — a dump could say that the day block
was invalid and nothing about where. The same window's `wind_notes` said only
"the solar balance was not valid", which could not distinguish an unidentifiable
wind term from one that was never attempted; it now names the gate,
`… (t 1.54 < 2.5)`. The wind column is downstream of every solar gate by
design, so this note is the only place a dump can see that ordering.

The two fit-quality gates (`t` and R²) are named **together** when both fail:
`notes` used to carry only the first failing gate, so pool row e4202f
(2026-12-13) read `t 2.04 < 2.5` while R² 0.195 also failed the 0.85 gate — it
looked one gate short of a valid aperture in appearance only, and reopened a
gate question that had been closed. The wind note carries the same combined
reason.

The window is **however long the indoor series is**: `aggregate_days` needs every
hour present in all four series, so a room sensor added mid-window removes the
days before it (`hours = 0` fails `DAILY_MIN_HOURS`). The calibration therefore
asks the indoor picker for a series that *spans* the window (`cover_from_ts`,
with a day of tolerance for the hour boundary) and falls back to BT2 when the
configured sensor starts too late — the picker's
row count alone cannot see this, because a three-week-old sensor has 500 rows.
Measured 2026-12-02: the configured sensor started 10 days into the 60-day
window, leaving 50 usable days and `t = 1.58`, where BT2 covered all 60 and gave
`t = 2.34`; the two windows ending 2026-11-04 and 2026-11-18 were **valid** with
BT2 (`t 5.44` / `4.61`, R² 0.91 / 0.90) and refused with the truncated series.
The choice is scoped to the calibration consumer — the trims, the room-gain fit
and the building metrics keep reading the configured sensor, as they should.

The bound applies to the string, and it had to be added because the band alone
does not reach it: measured on the pool 2026-12-08, 3f63b6 published `b`
9.98 m² with jackknife 9.07–**11.75** m² and passed every gate, since 1.5·`b`
(= 14.97) is above the 10 m² bound once `b` sits near it. That was the only
valid day-block model in the twelve mature windows, so the gate now refuses the
window it was written for; the fleet's honest state is zero valid day-block
models in that sample, not one.

When the day-block model is valid it is the one the term uses (its `b` and its
`a` are converted with each other); the hourly fit remains as the fallback and
still feeds the load term's demand estimate, but only when its stage-1
(opaque-hours) fit explains at least 30 % of the weighted variance
(`r2_opaque ≥ SOLAR_MIN_R2_OPAQUE`). Below that, its `a`/`c` do not define
expected demand (measured live: `a` 23.6 W/K against the building's 84 at
`r2_opaque` 0.032) and the load term stays at 0. (The `r2_opaque` gate
belongs to the load term alone: the solar gain itself never reads it.) The
efficiency coordinator reads these same two models for its solar-gain sensor
(`efficiency.solar_source` in diagnostics says so) — it fits nothing of its
own, so the published gain and the applied offset cannot diverge. The 0.3 was
a named heuristic against one installation's 0.032; since schema 28
`r2_opaque` is exported as `curve.solar_r2_opaque`, so the pool can check the
bar fleet-wide. The hourly fit
itself is replaced on every calibration that runs, valid or not — an invalid
fit switches its consumers off rather than preserving an older aperture
indefinitely (a fetch failure or too few samples, which run no fit at all,
still preserve it). Both are visible in diagnostics
(`curve.model` and `curve.model_daily`) and on the solar-model sensor.

An aperture refused on **sign or size** is also reported from the
**four-column** fit (`a_w_per_k_4col` / `b_m2_4col`, exported as
`daily_solar_a_w_per_k_4col` / `daily_solar_b_m2_4col`). The wind column is
fitted only after every three-column gate passes, so without this the refused
aperture cannot be examined at all — and a clear day is often a windy one, so
the wind loss it carries is exactly what can push `b` below zero. Measured on
the pool 2026-11-27: 3 of 10 mature windows fitted −0.22, −5.25 and −8.47 m² and
none could say whether wind carried the sign. The pair is **reported, never
applied**: `valid` stays false and the term still falls back to the hourly fit.
A window without wind readings leaves it `null` — no wind was measured, which is
not the same as wind not explaining it.

The fallback is a **whole model, not a second opinion**: `effective_solar_model`
returns the day-block pair `(b·trust, a)` when the day block is valid, otherwise
the hourly pair, and the two are never mixed — an aperture is only meaningful
with the loss coefficient it was identified with. It is also much weaker
evidence: the hourly `b` is a one-sided residual fit on the solar hours alone,
accepted from `MIN_FIT_ROWS` rows (3) and then required to clear the day
block's own t ≥ 2.5 bar (`SOLAR_MIN_T_STAT`) before any of it acts; above the bar
it is shrunk by `trust = t²/(t² + 4)`, below it `trust` is 0 — term off, while
`b` and its standard error stay readable in the diagnostics. On a censored
window it is usually 0 in the first place. Measured in the pool (2026-11-02): of
the four installations with a live hourly aperture, two sat at t = 0.75 and 1.39
(now refused) and two at 2.88 and 5.27 (still applied). On the owner's QE-6
(2026-11-03) the day block was invalid (`days 19 < 20`, zero coefficients)
while the hourly fit carried `b = 1.454 m²` at `t = 5.50`, `trust = 0.883`,
`r2_solar = 0.125`, and published `solar_c = −1.35 °C`. The indoor floor capped
the shared adjustment in the same cycle, so the seven supply points moved by
≈ 0.21 K, not by the published 1.35 K — the published term is the term *before*
the cap, and `capped_by_indoor` says whether that gap is live.

### Diagnostics and the snapshot

**Two conversions from watts to supply degrees.** The aperture gives a gain `G`
in W; how far the flow temperature must fall to remove it depends on the emitter,
not on the curve:

```
emitter:  ΔT = −G / (n · Q / (T_supply − T_room))        n = SOLAR_EMITTER_EXPONENT (1.3)
fallback: ΔT = curve_slope · G / a                       a = the fitted loss coefficient
```

The emitter path is tried first and needs the live thermal output `Q`
(`heating_power_mean_w`), the flow temperature the pump is aiming at
(`cal_heat_temp`) and the room it serves (`pump_room_c` — the configured
reading the pump's term is computed from, never the target). Absent,
non-finite, `Q ≤ 0` or
`T_supply ≤ T_room` falls back to the fitted form — absence is not evidence, and
a thermal `Q` is never stood in for by the electrical input.

Measured live 2026-11-26 (`b_eff` 1.1651 m², `a` 53.56 W/K, `Q` 2 000 W,
`T_supply − T_room` 13.1 K): the emitter derivative is **198 W/K**, so a 250 W/m²
gain of 291 W is **−1.47 K** — while the fallback asks **−4.94 K**, because
`curve_slope · b_eff / a` is 0.0198 K per W/m² and therefore reaches
`SOLAR_MAX_C` (2.0 K) already at **102 W/m²**. On real weather the fallback is
saturated for the whole daylight period, which is why the term behaved as a
switch rather than a proportional correction. Both numbers travel:
`solar_raw_c` is the request before the clamp and `solar_raw_source` says which
conversion made it — the two differ by ~3× on a bright hour, so a raw value
without its source cannot be read. `solar_raw_source` is `None` whenever no
conversion produced the value — no identified aperture, or no gain (GHI 0 at
night) — because claiming either path would credit a conversion that never ran.

The clamp itself is unchanged: `SOLAR_MAX_C` bounds how far sunlight may pull the
flow temperature down, and it is deliberately *not* re-derived here. The
measurement that decides whether it should move is the distribution of
`solar_raw_c` by irradiance after this change has run over real weather.

`diagnostics.curve` mirrors the `CurveSnapshot`/`CurveResult` state, so a new
snapshot or persisted field has to be added there in the same PR — a field
missing from the dump cannot be read from a user's report. That rule is now
two tests, not a sentence: `tests/test_curve_coordinator.py` compares the keys
of `_state_payload()` against the dump (a persisted field fails until it is
either dumped, under its own name or via the documented map, or excluded with
a stated reason), and `tests/test_diagnostics.py` iterates
`dataclasses.fields(CurveSnapshot)` the same way, so a snapshot field the dump
cannot show fails CI until it is dumped or mapped. It carries
`write_scope` (the knots of the last active cycle), `forecast_ok`, `forecast_reused` and `forecast_now_c` (the forecast hour's air
temperature — `outdoor_c` beside it is the **term** in kelvin, clamped ±1.0, and
comparing the two is a category error), `forecast_wind_ms`/`forecast_wind_available`, the load term's
`load_power_mean_w`/`load_power_mean_electrical_w`/`load_power_coverage_hours`, the solar term's
`solar_raw_c`/`solar_raw_source` beside the applied `solar_c`, the room term's
`room_gain_active` (with `measured_at`/`age_hours`) and `room_gain_active_attempt` (the last
failed run and why), `timestamps.room_gain_factor_since_ts` (the floor a factor change set),
`indoor_cap_armed` / `indoor_margin_c` (with its two inputs and the band
`indoor_cap_floor_c` / `indoor_cap_ceiling_c`), `bt2_detected`, `pump_room_c`/`pump_room_source`,
`terms` (which optional terms are on), `wind_issue_declined` and
`timestamps.wind_since_ts` (the wind-term invitation's answer and streak
stamp), `cop_reference`/`cop_samples` (the COP
feedback's learned reference and the evidence behind each bucket) and the readiness
gates and the whole model, where `model_daily` holds both the three-column fit
and the four-column one (`a_w_per_k_4col`, `b_m2_4col`) beside the wind column.
The trim layer travels too: `trim_evidence` (hours behind each point's trim, and
`trim_residual` — the correction the fit indicates *now*, with
`trim_residual_age_hours` and the stamp in `timestamps.trim_residual_ts`),
`trim_span_low_c`/`trim_span_high_c` (the qualifying buckets' outdoor span —
the boundary both `extrapolated_points` and the residual taper are measured
against; persisted with the evidence so a restore revives the pair together,
and deliberately separate from the baseline learning span above it),
`trim_cap_since` (when each trim reached `TRIM_MAX_C`, cleared when it leaves —
the trims are attributes on the point sensors, which the recorder does not keep,
so "how long has the cap been binding?" had no answer in the data and two
analyses of the same installation reconstructed it two days apart) and
`trim_seed` — the set the last active period ended with, the baseline it was
learned against, when it was taken and `baseline_matches` against the current
one, which is what decides whether a re-activation may re-apply it.

## Seasonality

The baseline is frozen when the curve is activated; while active it never
re-learns shape from Auto (there is no Auto to compare against). What moves
with the season is the shared adjustment and the trims:

- **Autumn activation:** the cold end of the baseline is partly extrapolated
  from mild weather. The trims converge as soon as cold weather is observed.
- **Winter:** the solar term shrinks with the low sun, the outdoor term
  catches cold snaps, and the trims correct any remaining end-of-curve error
  from the indoor response.
- **Spring and summer:** the solar term grows again, and the load term holds
  the curve back when the house is already warm.

Once the switch is on, no user action is needed; the module adapts by itself.
`baseline_learned_hours` and the observed outdoor span on the deviation sensor
show how much of the curve the baseline fit has actually seen.
`baseline_corrected` on the snapshot (and in diagnostics) says whether the
last attempt applied its correction or was refused — the hours count
attempted hours either way, so without it a refused fit and an applied one
read identically.

## Practical notes

- After Auto from HA, 24–30 may still show the last User defined (or
  last app-generated) table. That cache is stale for control until the
  app regenerates it or you edit points in User defined.
- After User defined, switching Auto in HA immediately uses 23, even if
  the point numbers look unchanged.
- Do not map 23 to DUT or to a temperature unit. Datasheet range is 1–50
  with unit “-”.

## Lovelace card

The integration ships a dependency-free Lovelace card
(`qvantum-curve-card`) that draws the whole adaptive curve in one place:
the frozen baseline, the computed shadow curve, the seven points actually
written to the pump, the ±write-threshold band, the optional operating
point and the shared adjustment term breakdown.

### Enabling the card

The integration serves the module at `/qvantum/qvantum-curve-card.js`.
Add it once as a dashboard resource:

1. **Settings → Dashboards → ⋮ → Resources → Add resource**
2. URL: `/qvantum/qvantum-curve-card.js`
3. Resource type: **JavaScript module**
4. Save and reload the dashboard.

Then add the card (visual picker: "Qvantum Curve Card", or manually):

```yaml
type: custom:qvantum-curve-card
entity: sensor.qvantum_adaptive_curve_adjustment   # any curve entity; optional
title: Värmekurva
min_outdoor: -30
max_outdoor: 30
show_baseline: true
show_shadow: true
show_pump: true
show_band: true
operating_point:
  outdoor: sensor.qvantum_bt1
  supply: sensor.qvantum_cal_heat_temp
language: auto        # auto | sv | en
```

`entity` may be any entity of the pump device; the card resolves the other
curve entities (and the pump's written table via `curve_type_heating`) from
the entity registry. Omitting `entity` auto-discovers the adjustment sensor.

**If the card keeps showing old text after an update**, the browser is still
running the cached module: the resource URL is fixed, so the module is fetched
once and the custom element stays defined for the life of the page. Hard-reload
the dashboard (Ctrl/Cmd+Shift+R), or put a version on the resource once and bump
it per release — `/qvantum/qvantum-curve-card.js?v=2026.11.1` — so the URL
changes and the cache cannot answer. The server side carries an ETag, so a
normal reload is enough *if* the element was not already defined.

Fallback if static serving is unavailable: copy
`custom_components/qvantum/www/qvantum-curve-card.js` to `config/www/` and
use `/local/qvantum-curve-card.js` as the resource URL.

### What the card shows

- **Baseline (frozen)** — dashed; the seven-point table frozen at activation.
- **Computed (shadow)** — solid with dots; what the module would write now.
- **Pump table** — diamonds; holdings 24–30 as currently written (markers
  appear while the select entity is available, i.e. on a transport that may
  write the settings; a read-only link simply shows no markers).
- **±band** — shaded strip of `band` °C around the shadow curve, `0.75` by
default; this is the `MIN_WRITE_DELTA_C` write dead band visualized, not a
  guarantee about any individual knot (the dead band is per knot and against
  the integer the pump holds).
- **Operating point** — ring, only when `operating_point` is configured.
- **Status chips** — Active/Shadow (switch), the **advice** verdict, Ready/blocker,
  Pump User-defined/Auto, clamped to supply limits, **extrapolated knots**,
  indoor cap, solar-model trust. The term row carries every term that is on:
  outdoor, solar, load, trims, the **room-error integral** (on by
  default, with the 24 h mean it is waiting on while it is still zero) and the
  opt-in COP-feedback, pre-charge and wind chips. The advice chip is the only one that says what
  to *do* (`reduce` / `ok` / `increase`, from the signed room error over the last
  day); the rest say why. It is absent — not neutralised — until a day of room
  error exists, and its tooltip carries the median and the sample count. The extrapolation chip counts the knots the chart
  draws as the line fit's shape rather than as a measurement — a knot the
  weather reaches beyond the trims' own reach (`TRIM_MAX_DISTANCE_C` outside
  the measured span). Several of seven is the normal state while the season is narrower
  than the 60 K table, and without the chip that shape reads like any other
  point. Because the baseline is frozen at activation, the chip describes the
  weather, not a defect in a learning window.
  The Ready/blocker chip is **omitted while the curve is active**: the gate is
  a pre-activation question and is not assessed there (`blocker: active`), so
  the chip would read "not assessed" every day without ever carrying
  information.
  **A user-defined pump with the curve off frames the card** in the warning
  colour and adds a notice above the chart: the pump runs a table the
  integration did not author while the module is not writing, so the deviation
  is *our baseline minus their table*, not a readiness verdict. The Pump chip
  turns `warn` instead of green in that state; `active` (our table) stays green
  and the shadow-on-Auto case stays neutral.
- **Term chips** — outdoor, solar, load, trims and total, all in K
  (they are temperature *differences*, not absolute temperatures). The trims
  chip shows the trim **in force** at the current outdoor temperature, not the
  sum over the knots: each knot applies at its own outdoor temperature, so a sum
  has no physical meaning — measured 2026-11-17 the card read `+4.5 K` while the
  trim acting at 1.7 °C was `+2.00` (0 °C and +10 °C at the cap, +20 °C at 0.51).
  The per-knot values and their evidence hours are in the footer: the evidence
  map comes from the **coverage** sensor when it exists (`trim_evidence` is not
  on the deviation one), and the point sensors' own `evidence_hours` carry it
  otherwise, so the footer renders without the opt-in coverage entity too.
- **Footer** — three facts the term chips cannot carry. *Baseline learned*: the
  hours and outdoor span the baseline rests on. *Trim evidence*: the hours
  behind each knot's trim, so "+3.8 K" is readable as 151 measured hours at
  0 °C beside a +0.5 K the line fit produced with none. A knot with 0 hours is
  not left at 0 — it keeps the correction it earned while the evidence existed —
  so the footer pairs the hours with the **indicated** residual (`indicated_c`),
  rendered as `+1.99 K (0 h → +0.00 K)`: an indication of 0 beside a large trim
  means pinned, not being driven. The arrow is the direction the damped step
  pushes toward, not a prediction.
  *Indoor cap*: the 24-hour mean room error, shown while the cap is only
  **armed**; once it bites, the warn chip says so instead. The load chip shows
  its coverage in hours when the term is 0, because the mean is gated on 30
  minutes of evidence and a bare `+0.0 K` cannot say whether the house balances
  or the window is still filling after a restart.

Without the curve entities (no coordinator for the entry, or before the first
curve snapshot) the card degrades to a message instead of failing.

