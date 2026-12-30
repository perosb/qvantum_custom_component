# Derived metrics — power, COP and DHW

What the integration computes on top of the poll payload, and the traps in each
figure. The physics behind the QE's tank and through-flow DHW is in
[QE architecture](qe-architecture.md) §7; this file is about the numbers Home
Assistant publishes.

Every metric here is computed **after** the poll, in `calculations.py` and the
efficiency coordinator. They are never part of the fetch universe: adding one to
`DEFAULT_ENABLED_*` / `DEFAULT_DISABLED_*` would make the client request a
metric the API does not return. Create the entity explicitly in its platform and
list the key in `special_sensor_keys`, so registry cleanup keeps it.

## Power

`dhwpower` is the instantaneous draw power `4.186/60 · BF1 · (BT34 − BT33)` in
Modbus mode. `powertotal` is the pump's **own** total from input 92 on firmware
1.12+, and an estimate (base load + active relay stages + `compressor_power`)
when that address reads 0 — which is what 1.11.10 answers, and also what a unit
that is off reports. The estimate is not a calibrated measurement, but the
register validated it to the watt in two element states (element off
`546 = 160 + 0 + 386`, element on `3889 = 160 + 3000 + 729`), and the register is
preferred because it carries the real fan and pump draw instead of a fixed base.

`heatingpower` **cannot** be measured that way, and the difference matters
before reaching for the same fix. The only flow register is `bf1_l_min` (the DHW
draw); the heating circuit carries temperatures (BT10/BT11/BT12) but no water
flow, so there is no `flow × ΔT` for space heating and `heatingenergy`
(input 99/100) is the only thermal measurement the hardware offers.

**And it meters the condenser-to-circuit path, not the house.** The counter is
the pump's own accounting of the heat the condenser delivers **to the heating
circuit**; a tank charge, where the condenser heats the buffer instead, stays
near zero by design, and heat that enters the circuit *after* that point is
invisible to it. The
element-only test on 2026-12-11 measured that directly: with the pump in
Addition only and the compressor stopped for the whole window, the element put
0.5 kWh into the buffer and the buffer released 2.03 kWh through QN8 while BT11
held 38.7 °C against a 38.9 °C target — roughly 2.5 kWh reached the house over
47 minutes — and `heatingenergy` advanced **0.00 kWh**. The condenser pair read
0.5 K across the window while the circuit read 8.2 K (`bt11 − bt13`): the heat
entered after the meter. A tank-fed or element-only hour is therefore not a low
COP — it is a window the counter cannot see at all.

The same pair also under-reads the heat it *does* see, on at least one night,
and the cause is not identified. Two consecutive nights, both 100 % heating
mode with QN8 closed and a similar buffer-to-circuit gap (median 17.5 K and
18.9 K):

| Night 22:00–06:00 | `heatingenergy` | `compressorenergy` | Booked ratio | Outdoors (median) |
|---|---:|---:|---:|---:|
| 10 → 11 Dec | 7.8 kWh | 10.0 kWh | **0.78** | −6.2 °C |
| 11 → 12 Dec | 15.2 kWh | 8.1 kWh | **1.88** | −2.6 °C |

The same counter, the same house and the same gap band give 0.78 and 1.88, so
the buffer gap does not explain the difference and no fixed factor can
"correct" it — but the colder night reads *lower*, which is the direction a
temperature-dependent under-read would predict, so two nights neither
establish nor refute a cold-regime property. A single night must not be
generalised into one, and the cause stays unidentified. On the 10 → 11 night the house's own load from the fitted
envelope (`heat_loss_w_per_k` 86.9 W/K × 26 K) was about 2.3 kW, which puts the
booked figure near 0.4–0.5× the house's heat. That is the **house**
denominator, net of the defrost loss. The calorimeter table below divides by the
**gross** output (electricity + air) instead, and the night's data cannot be
converted to that denominator without a measured airflow — so the two figures
must not be compared with each other. The same counter gave
0.5–1.7 with the buffer at 61.7 °C against a 38.3 °C circuit, and 3.1–4.1 with
the buffer at circuit temperature. The 30-day SCOP still lands at a plausible
2.22 (2.48 over 90 days), and `heatingpower` must never be "corrected" with a
fixed factor.

A compressor cannot deliver less heat than the electricity it draws, so a
booked heating ratio below 1.0 is never published: `cop_heating` holds its last
valid figure and the window reports its own sums beside it — `ratio`,
`window_thermal_kwh`, `window_electrical_kwh` and `heating_window_ratio` in the
dump. The held figure is persisted, and a stored `cop_heating` below the floor
is **discarded at restore** rather than republished — otherwise an upgrade from
a build that still published sub-1.0 ratios would carry the old figure
forward. Exactly 1.0 is the boundary itself and does publish. A low-but-possible
figure — 1.0–1.7 with the buffer ≥ 5 K above the circuit — publishes and carries
`low_ratio_note: buffer_above_circuit` and the measured
`buffer_above_circuit_k`. That note records the measured temperature regime
associated with low booked ratios; it does not prove a flow path. Read
`cop_heating` as the space-heating counter's booked heat per kWh drawn in
heating-labelled intervals, never as the house's heat or the heat pump's COP.

That counter advances in 0.1 kWh steps, so `heatingpower` is the **average since
the previous step, held until the next one**: measured on a live installation
over 36 h it changed every ~225 s at a median 1.6 kW. Read it as a **~3–4 minute
average, not instantaneous power**, and note that its granularity follows the
poll interval — the same 0.1 kWh step is 6 kW at a 60 s poll and 24 kW at 15 s,
and the jitter of the step observation grows with the interval too. It still
tracks the load a counter-derived draw figure could not: only 2 % of the polls
inside a heating phase read 0 W and 1.5 % exceed twice the median, where the
old counter-derived `dhwpower` sat at 0 W on 24 % of its draw polls.

The sensor says what it is: **`quality: counter_rate`** with **`counter:
heatingenergy`**, so a card can present it as a rate rather than a wattmeter —
a measured power (`powertotal`) carries no such attribute. `cop_heating` carries
**`quality: lower_bound`** for the same reason: the counter's under-read makes
the ratio a floor on the machine's COP, never a measurement of it.

**Read the mean, not the step.** `heating_power_mean_w` is the same counter's
**two-hour rolling mean over the intervals the compressor served the house** —
heating output, plus idle coasting booked as 0 W because coasting *is* the
shortfall being measured; a defrost keeps the mode at Heating with the
compressor standing still, so those minutes are booked as 0 W too. Only DHW,
cooling and element-demanded polls are dropped. Published only once 30 minutes of evidence
exists and carrying its `coverage_seconds`. It is the
figure the curve's load term already reads, and it is the one a card should
show: the instantaneous value is a held 0.1 kWh step, so a 15 s poll makes one
step look like 24 kW and a stalled counter look like a fault. The mean is still
the pump's computed energy — a lower bound — but it no longer jumps.

The window behind it is **persisted with the COP snapshot**: a restart resumes
the buckets it already has (pruned to the two-hour window) instead of waiting
the coverage gate out, and the outage is never booked as observed seconds
(`last_ts` is not restored). Diagnostics shows each of the three windows
(thermal, compressor electrical, air-side drop) as `buckets` / `seconds` /
`mean_w`.

It is derived on **both** transports, and so is the curve's load term: that term
reads the two-hour mean once 30 minutes of evidence exists (the gate is not the
window), not the instantaneous figure, so the cloud's
counter staircase aliases it no more than it aliases the hourly means the
efficiency coordinator's heat-loss and thermal fits consume. Measured 2026-11-20
on a cloud entry: `heatingpower` derived 1465.7 W and 2368.2 W from 0.1 kWh
steps at a 120 s poll. At the cloud's 120 s poll the series is a
coarse staircase (one 0.1 kWh step reads 3 kW) while the hourly mean is still the
energy over that hour, which is exactly what the fits consume. Measured on a
cloud installation before this: `heat_loss_w_per_k`, `thermal_time_constant`,
`thermal_mass_kwh_per_k` and `dhw_standing_loss` were all null with
`building_fit_rows: 0`, because `heatingpower` was the one series the fit needs
and cloud mode never produced it — the entity existed but was disabled by
default, and a disabled entity records no statistics.

A step that implies a physically impossible rate is **rejected**: the previous
value is held and the anchors advance, so the next step measures a normal
interval instead of inheriting the flush. The counter can step several 0.1 kWh
increments in consecutive polls when the pump flushes a lagging register, and
because the anchor moves on every step each increment is divided by a single
poll interval — one step per 15 s poll reads 24 kW. Measured on a QE-4
(issue #499): 0.1–0.4 kWh per poll for six minutes, 24–96 kW, which pushed the
load term's mean from 3.5 to 9.8 kW and silenced it for hours; measured on a
QE-6: single 11–12 kW polls, the same mechanism at a smaller flush. The ceiling
is `compressor_power × 6` — a physical bound (Carnot near 8 at these
temperatures, real COP 3–5), scaled by the pump's own electrical input because
`device.model` is null on Modbus and there is no model to key a fixed ceiling
on. Without a compressor reading there is no ceiling and the previous behaviour
stands. The counter itself is untouched, so the energy totals and the COP
windows keep whatever the pump reported.

The hold is only allowed **while the compressor is turning** (`compressormeasuredspeed`
input 31, falling back to `compressor_power` input 93). `hp_status` is the pump's
*mode*, not a running signal: it is derived from `compressor_state`, which reports
6 (heating) with the compressor at 0 rpm and 0 W electrical, so a night-time off
period held the last running figure for the whole stop — measured 1846 W held at
0 rpm while `powertotal` read 160 W. The same hold fed `heating_power_mean_w`, the
load term's input, so the bias was not cosmetic. Without either metric the mode
alone still decides, which keeps a transport that reports neither unchanged.

Do not "fix" it the way `dhwpower` was fixed — there is nothing to switch to. A
rolling counter window smooths the staircase but lags, and it loses energy at
every stop (a 600 s window gave up 7 % over the same measurement window); the
curve's load term already consumes `heatingpower` through its own two-hour
rolling mean, so a second average would only stack. For an instantaneous figure
use `compressor_power` (input 93), which is a real electrical measurement.

Both are documented with their measurements in
[QE architecture §7.5 and §7.7](qe-architecture.md#75-dhwpower-in-home-assistant)
— including why `dhwpower` must never be integrated for energy.

## The heating COP window

`cop_heating` is one rolling hour (`COP_WINDOW_SECONDS`, stretched up to
`COP_WINDOW_MAX_SECONDS` when an hour cannot clear its floors) of counter
deltas, and it publishes only when the window holds **both** 1.0 kWh of
electrical input (`COP_MIN_HEATING_ELECTRICAL_KWH`) and 1.0 kWh of delivered
heat (`COP_MIN_THERMAL_KWH`).

**When an hour cannot clear the floors, the window is stretched — not the
figure held.** The search starts at the one-hour window and walks back through
the retained samples (up to `COP_WINDOW_MAX_SECONDS`, three hours), publishing
the **shortest** window that clears both floors. An hour that clears them is
priced exactly as before, so the common case is unchanged; the stretch only
covers the regime where the pump runs lightly and the one-hour floor is out of
reach. Holding the last figure through that regime is what the sensor did
before, and it was measurably wrong on a mild day (2026-11-29, live QE-6):
20:33–23:02 the pump heated without pause — 2.2 kWh/h delivered to the circuit —
at 0.7–0.9 kWh/h of compressor input, so an hour held 7–8 counter steps against
the 10 the floor needs. The sensor sat at **2.0** for 2.5 h while the three-hour
ratio was **2.73** (6.0 kWh heat / 2.2 kWh electricity). Lowering the floor
instead would have bought a ±20 % error on the electrical leg alone
(`0.1 / 0.5`), which is why the window grows and the bound does not.

The entity reports the window it used: `window_seconds` is the actual span
(3600 when an hour sufficed, up to 10800) and `window_thermal_kwh` /
`window_electrical_kwh` are the two sums, so a held figure explains itself
("0.8 of 1.0 kWh"). `window_heating_seconds` is how much of that span was
actually spent heating **with the compressor turning** — a DHW charge inside
the window adds span and freezes the sums (its energy is attributed to the DHW
ratio), a defrost stop is not heating time even though `hp_status` stays
Heating while the compressor is at 0 rpm, and an interval longer than five
minutes — or twice the configured poll interval, so a slow installation keeps
its time — books its counter deltas but not its minutes: the time was not
observed. So a growing `window_seconds` during
a charge says nothing about the evidence; measured over the night of
2026-11-30: a span of 7 156 s held 73 min of heating, the rest a charge.
Diagnostics carries the same four values plus `heating_window_meets_floors`.
The window is **persisted with the COP snapshot** — resampled to two-minute
buckets (the oldest and newest samples always kept, so the stored span and its
counter delta stay exact) and written at most every five minutes. A restart
recomputes the figure from that evidence on the first poll instead of waiting up
to three hours for new samples; rows older than the window are dropped at
restore, and the gap between the last stored sample and the first poll books its
counter deltas as one interval with the first poll's mode. A gap longer than the
cap credits **no** heating seconds (an outage is not observed heating); a shorter
one is treated like any poll interval and bounded by its own length. The first poll's timestamp
is judged by the **gap's own energy**, not by a sum comparison: the stored copy
is resampled, so the recomputed window can shift its start without one kWh
arriving. A restart that carried no energy keeps `cop_heating_updated_at`; one
that did moves it. The dump carries
`heating_history_samples` and `heating_history_span_seconds`, so a post-restart
report shows how much of the window came back. The held figure's own
`age_seconds` still says how old its evidence is.

**`age_seconds` dates the evidence, not the arithmetic.** The timestamp behind
it moves only when the window's two sums move — when new energy entered it.
Re-walking a window whose sums are frozen derives the same number again, and
stamping that no-op is what made the attribute read 0 through a DHW charge
(measured 2026-11-30 05:44–06:30: 2.5 kWh / 1.0 kWh frozen for 46 min while
`age_seconds` said "now"). So a charge ages the figure instead of refreshing
it, and a figure that is re-derived from old evidence reports the age of that
evidence.

**The floors are set by quantisation, not by a "plausible" level.** Both counters
step in 0.1 kWh, so a ratio of the two carries a relative error of roughly
`0.1 / E + 0.1 / T`. At the two-step floors the sensor carried earlier (0.2 kWh
each) that is **±100 %**, and exactly 1.0 is the smallest value it can reach
(0.2 / 0.2). Measured over ten days on a live QE-6: **15 % of 9 634**
`cop_heating` values were exact integers and **42 %** sat on the 0.1 kWh grid —
the signature of a small denominator, and what made a one-hour drop look like a
fault on a dashboard. At 1.0 kWh each the same bound is ±20 %, which lets the
figure distinguish 1.7 from 2.5. There is deliberately no higher floor: at
2.0 kWh most night hours would fall out and the sensor would become a daytime
one, where the pump's electrical input runs 0.9–1.4 kWh/h.

**Raising the floors does not make the figure correct.** The floors bound one
error (quantisation); they say nothing about the level. A single reading swings
between 0.4 and 3.4 kW on an unchanged pump, while the **hour mean** lands within
10–20 % of an independent tank-and-air balance — see *the tank as a calorimeter*
below for the measurements.

The thermal half was added after a night hour on a live QE-6 with a hot
61.7 °C buffer while the delivered-heat counter stood still: an hour that would
otherwise publish a ratio of 0. That night also produced 1.4 kWh of booked heat
from 3.0 kWh of electricity — 0.47 — which was read as a real figure for the
regime. It cannot be accepted as that window's COP: the 2026-12-11 repeat
showed the same booked shape while the buffer **lost** heat, QN8 stayed
closed and BT10 remained below BT30. Those observations do not identify why
the counter booked less than the electrical input, and they do not support
attributing the shortfall to a tank path. Such a window is still
reported — its sums, its own ratio and the buffer gap are on the sensor and in
the dump — but it is not published as a COP, because no compressor delivers less
heat than it draws. The floors stay quantisation bounds; the physical bound is
`IMPLIED_COMPRESSOR_COP_FLOOR`, and it gates publication, not evidence.

The **DHW charge** keeps its own, lower floor (`DHW_CHARGE_MIN_ELECTRICAL_KWH`
0.2): a charge accumulates over its whole segment, so a short element top-up is
a real measurement at two counter steps, and the two gates answer different
questions.

Defrost is **not** part of that explanation, although it looks like it. The same
window ran 15 defrosts of exactly 5 minutes each — every 50 minutes, 8 % duty —
and they were distributed evenly across both regimes: the hours that scored 3.1–4.1
carried the same 8 %. A constant duty cannot explain a fivefold difference, so the
electrical side was checked instead: the integral of `powertotal` matched
`compressorenergy + additionalenergy` within 0.1–0.2 kWh every hour (04:00:
1.63 kWh measured against 1.50 kWh counted), which puts the quantisation of three
0.1 kWh counters and an assumed tank volume on the same order as what is left.
It does bound the figure in two ways: a defrost's heat comes out of the heating
water (BT11 39.0 → 32.2 °C over 5 min, measured 2026-11-06), so the counter —
which cannot run backwards — books the re-warm after it but not the loss, and
`window_heating_seconds` counts only the intervals with the compressor turning,
so the stop itself is never evidence time.

## The tank as a calorimeter

`heatingenergy` is not a validated heat meter. Its reading can be checked against
the buffer tank, which is a calorimeter: energy in is `ΔBT30 · V · c`, the volume
is identified at **177.9 L** from an element-only charge (1.60 kWh, measured two
independent ways, 0.6 % apart), and the electricity that produced the rise is on
`compressorenergy` + `additionalenergy`. What the electricity does not explain
came from the exhaust air, which yields an implied airflow from `BT14 − BT15` —
an independent check that the balance is real rather than arithmetic.

**Measured on 2026-11-24** (outdoor −1.2 °C, a full charge after a draw, one
defrost inside the window split out):

| Window | BT30 | Tank | Electrical | Air | Implied airflow | COP |
|---|---|---:|---:|---:|---:|---:|
| pre-defrost, 0.63 h | 39.5 → 47.5 °C | 1.61 kWh | 0.80 kWh | 0.81 kWh | 167 m³/h | 2.01 |
| post-defrost, 0.83 h | 48 → 59 °C | 2.30 kWh | 1.10 kWh | 1.20 kWh | 191 m³/h | 2.09 |

That is **2.56 kW thermal from 1.27 kW electrical**. The airflow is what
corroborates it: 167–191 m³/h against a designed ventilation of roughly 190 m³/h
for the house. A number that falls out of an energy balance and lands on an
independently known quantity is a measurement; one that merely looks plausible is
not.

**A charge window cannot judge the counter.** During a charge the compressor's
work goes into the tank, so `heatingenergy` stays near zero *by design* — reading
that as an under-reading is the same mistake as reading `dhwenergy` as missing
during a charge. Compare the counter with the balance over a **heating** window
instead.

**What the counter actually does, measured 2026-11-25 over heating windows:**

| Window | `heatingenergy` | Electrical | Ratio | Physical (el + air) | Counter/physical |
|---|---:|---:|---:|---:|---:|
| 60 min | 2.20 kWh | 0.80 kWh | 2.75 | 2.49 kW | 88 % |
| 42 min | 1.50 | 0.60 | 2.50 | 2.59 kW | 83 % |
| 30 min | 1.00 | 0.40 | 2.50 | 2.48 kW | 81 % |

The `Ratio` column divides by the electrical input and `Counter/physical` by the
**gross** output (electricity + air) — neither denominator is the house, and the
defrost loss sits between the house and the gross figure. That is why the cold
night's 0.4–0.5× (house) is not directly comparable with the 81–88 % here,
which rests on the assumed airflow: converting the night would need that
airflow measured, and it was not.

So the **mean** is within 10–20 % of an independent balance — inside the
uncertainty of the assumed airflow — while a **single reading** is not: the
counter steps 0.1 kWh at a time, so the derived power swings between 0.4 and
3.4 kW within minutes on an unchanged pump. Read means; never read an instant.

**One limit on the tank figure.** It is **one operating point**, at the *hard*
end: a 62 °C charge forces condensing near 65 °C, whereas space heating runs at
35–40 °C supply and scores higher (2.27–2.75 measured). A cold-weather repeat is
what would make it two points rather than one.

**The 81–88 % does not generalise.** Those windows were compressor heating with
the tank at circuit temperature. Another night booked 0.4–0.5× the house's heat
(10 → 11 Dec), while the next one booked 1.88 of the compressor's electricity
(11 → 12 Dec) at a similar gap — so no single figure is the scale factor. A
window whose heat comes from the element through the buffer books nothing at
all: the counter meters the condenser-to-circuit path (see *Power*). Read the
table as the best case.

**How a window has to be cut** if this is repeated. It opens when the tank
bottoms out, not when the draw counter's last step arrives — the tank keeps
mixing, and booking that tail books a deficit. It closes at the first
`heatingenergy` step, which is where DHW priority releases. It is void if a
second draw, a defrost, a heating step or an open addition shunt lands inside:
`defrost_count` supplies the timestamps, and the counter is what makes an hour
comparable at all.

## `air_delta_mean_k` — how hard the air side is working

`BT14 − BT15` is the evaporator's air-side drop. Over the same intervals as the
load term's two power means it gives the air-side contribution:

```
Q_air / P_elec = (P_thermal − P_elec) / P_elec
```

A pump starved of air — a blocked filter, a low fan setting, a ducted
installation — has to pull a **larger drop** out of the air it gets, so it shows a
low air-side contribution per unit of compressor work. Measured on the owner's
QE-6: 26–33 K at 0.9–1.4 kW of input, i.e. roughly **0.8–1.1** kW from the air per
kW of electricity.

Two limits. The mean is accumulated over the load term's counted intervals only —
heating and idle, with DHW, defrost and element-demanded polls excluded — so it
describes steady heating and not the cycles that do something else. And it is
**not booked on the ground-source family**, where those two sensors are water
temperatures.

## The electrical split

The counters (`compressorenergy` + `additionalenergy`) are **shared between
modes**, so each poll's delta is attributed by `_split_electrical_input`:

| Pump state | Compressor energy → | Element energy → |
|---|---|---|
| hot water | DHW | DHW |
| heating | space heating | DHW, when its own flag is set (parallel top-up) |
| idle / defrosting | — | DHW (the pump reports `Idle` when only the element runs) |

The **element is attributed by `additiondhwdemand`**, its own DHW flag. Measured
on a live install, 2026-10-21: the counters step late (compressor every ~9 min,
the element a handful of times a day) and in all 1 087 step intervals of a
10-day window both `dhwdemand` and `additiondemand` had already cleared, so a
demand-gated split booked the element's DHW energy nowhere — 3.7 kWh of 4.2 kWh
in that window, 8 % of the DHW electrical — and it also left `charge.element_kwh`
at zero, so the tank-volume identification below could never fire.

All three flags are disabled-by-default binary sensors and therefore sit in
`REQUIRED_METRICS`: a disabled entity is not fetched. Energy that still cannot
be attributed (an element step with no flag, or a compressor step that landed in
an idle interval) is **never dropped silently** — it is returned separately and
counted in `cop.unattributed_kwh`, because a vanishing kWh is how a COP drifts.

## The efficiency health grade

A letter from three components, `health_grade` in `plant_analytics.py`:

| Component | Weight | Scored |
|---|---:|---|
| `scop` | 0.5 | 2.0 → 0.0, 5.0 → 1.0 |
| `aux_share` | 0.25 | lower is better |
| `cycling` | 0.25 | starts per running hour (24 h), net of defrost restarts |

Missing components are excluded and the remaining weights renormalise, so
`coverage` says how much of the picture a letter rests on; nothing available
means no letter rather than a fabricated F. Letters: A ≥ 0.85, B ≥ 0.7,
C ≥ 0.55, D ≥ 0.4, else F.

**A counter that did not move is zero, not missing.** The four counters are
aligned to their common span; a flat series — the element heater never fired, or
no DHW was drawn — contributes **0 kWh**, so the ratio is still
`(heating + DHW) / (compressor + element)` with the zero in place. Only a series
with no rows, or a window made solely of downward steps (a restored recorder),
leaves the figure unknown. Treating a flat counter as missing nulled
`scop_total`, `aux_heat_share` and the health letter for every installation that
had not used the element in 30 days: measured on a QA-15 whose earlier row
carried SCOP 3.40 with `aux_heat_share: 0.0`, while the row after the alignment
change carried `null` for both at `scop_coverage_days` 29.8.

**Which window the letter measures.** SCOP enters as the **30-day**
`scop_total`, while the 2.0–5.0 range it is scored against is the *seasonal*
air-source one. The two are deliberately not matched: matching them would mean
calibrating a 30-day range, which nothing has done, and a fixed yardstick at
least makes two installations comparable. The cost is that the letter is **not a
stable property of a house** — measured 2026-11-20 over 26 pooled installations
with two or more rows, the 30-day figure moved **0.27** (median), 0.64 (p90) and
**1.18** (max) within one installation, and one letter step is 0.9 SCOP (weight
0.5 across a 3.0-wide range), so a single swing crosses two steps for an
unchanged house. Read it as a recent snapshot.

**Both windows travel, each with its own coverage.** `scop_total` (30 days) and
`scop_total_90d` are computed from the same counters over different windows, and
the summary carries `scop_coverage_days` / `scop_coverage_days_90d` beside them —
without the second, a 90-day SCOP over nine observed days reads exactly like one
over ninety. The letter still reads the 30-day figure; the pair is what makes the
window question answerable from the data instead of from an argument.

**One reader for the counter points.** Both coordinators read a counter's
hourly rows through `statistics.counter_points`, which validates the column — a
numeric value under a numeric `start`, with booleans and non-finite values
dropped — and sorts it. Only the *interpretation* differs: the efficiency
window sums the points over a shared span, the curve coordinator differences
them into hourly energy. They have to agree about what an unmeasured hour is,
because the same series feeds both, and they did not: measured 2026-12-04, one
row carried `scop_compressor_kwh` 693.3 beside `daily_solar_cop_days` 0 — the
efficiency reader saw the series and the curve reader saw no hours at all,
which is why the points now come from one place.

**The sensor says which window it covers.** The grade sensor's `window_days`
attribute names the lookback per component — SCOP and the auxiliary share 30
days, cycling **one** — because that difference is what makes an unchanged house
move a step between weeks (30-day components) or between days (cycling). The
`attribution` string says the same in words. A bare letter invites the reading
that the pump changed, and nothing else in the entity says otherwise.

**A flat cycling counter is not automatically 0 %.** The one-day run-time
counter is published as `0.0` when it is flat, because a genuinely idle day must
not lose its cycling value. When the compressor's energy counter moved over the
same day, however, a flat run-time is a stalled or missing measurement, not an
idle day: `cycling_counter_stalled` is `true` and the run-time, duty-cycle and
starts fields are `null`. A missing series (a cloud installation whose
`compressor`/`compressorstart` values do not resolve) is also `null`, with the
flag `null`; it must not be read as a zero. This is independent of
`compressor_counter_stalled`, which checks the 30-day energy counters.

**The rate is defrost-corrected (schema 29).** Every completed defrost stops
the compressor and the restart after it counts as a start, so in frosty
weather nearly every start is a post-defrost restart and the raw rate
measures the pump's frost-protection cadence, not cycling: measured
2026-12-07..14 on a live QE-6, 210 defrosts against 198 starts in 7.4 days,
timestamps coinciding — a defrost every ~50 minutes while the compressor ran
near-continuously. The one-day delta of `defrost_count` (see *The defrost
count* below) is therefore subtracted from the starts delta before the
division, clamped at zero: the defrost counter counts cycle *requests*, so
it can exceed starts, and a clamped 0.0 publishes as measured rather than
`null` (which would drop the component and renormalise the letter downward
for a healthy pump). A missing series subtracts nothing — a cloud payload
without the flag never advances the counter, so the rate keeps its pre-v29
meaning there. `defrosts_24h` travels beside the rate in the export and the
diagnostics dump: a ratio is auditable only beside its inputs.

**Two-unit QG run-time is scaled ×2 (schema 36).** On a two-unit QG the
legacy run-time counter (input 88) advances only ~0.5 h per clock hour
whenever the compressor runs at all — identical rates for single-unit and
dual-unit hours (measured on a QG-14, issue #459: 0.47–0.50 h/h across
1485 hours) — while the energy counter next to it sums both units. The
run-time delta is therefore doubled for two-unit pumps before the rate
and the duty cycle are computed, where two-unit means both per-unit speed
series answered with the second unit actually running, or the model is
QG-14/QG-12. Pre-36 QG rows read duty ~half and starts ~double; the
energy-derived figures (SCOP, aux share, electricity per degree-hour)
were never affected. The applied factor travels beside the figures in the
diagnostics dump: `compressor_runtime_scale` (1.0 or 2.0) and
`compressor_runtime_scale_source` (`model` or `series`, null when
unscaled), so a support dump cannot confuse a rescaled pump with an
unscaled one.

**This letter is not the EU energy label's letter.** The EU label declares a
heat pump's class from its **seasonal space heating energy efficiency**
`ηs = SCOP / CC · 100` with `CC = 2.5` (Regulation 811/2013), scored against
A+++ ≥ 150 % down to G < 30 % — i.e. roughly SCOP 0.9–3.75. Our range is 2.0–5.0,
so the two letters are not comparable: the same window that scores **D** here is
an **A+** there. The SCOP sensor therefore carries both readings side by side —
`eta_s_percent` / `eu_class` and their `_90d` twins — so a measured installation
can be compared with the class its product was declared with. The corrections the
regulation then subtracts (temperature-control class, standby, crankcase heating)
are not applied, which makes the derived figure conservative, and it is a window
of measured operation rather than the reference season.

**It is a SCOP grade with two tie-breakers.** Over the same 28 graded
installations, **21** moved up at least one letter when the SCOP component was
removed. The 90-day figure (`scop_total_90d`) travels beside the letter in the
summary export precisely so the longer window can be read *without* the letter
being computed from it — switching the grade to it would make the letter lag a
fix by three months and leave it `null` on every installation younger than that.
The component is also withheld — not scored — when the counter pair behind it
contradicts itself, so a letter with `efficiency_health_coverage` 0.5 is the two
tie-breakers alone (see *The implied compressor COP*).

## The implied compressor COP, and what `scop_total` is not

Two different statements, and they are easy to confuse:

**What `scop_total` is.** Delivered heat over consumed electricity — heat
*metered at the water side*, not heat the house received. The buffer tank's
standing loss has its electricity in the denominator and no numerator anywhere:
measured 2.82 kWh/d at the 40 K reference, against 6.9 kWh/d of DHW draw over the
same 30 days. For the house that heat is often not lost (the pump stands inside
the conditioned envelope); for the meter it is. So the figure is
*tap-delivered* efficiency, and comparing it with a declaration that counts
useful heat is comparing two questions.

**What the compressor's own COP is.** `scop_compressor_implied` =
`(heating + DHW − auxiliary) / compressor`, the same four counter deltas
rearranged. The element's heat sits in the delivered counters and its
electricity in the auxiliary one, so taking it out of the numerator leaves what
the compressor contributed. It is an **identity check, not a second
measurement**: it needs no new series, and its whole purpose is that a pair of
counters which contradicts itself becomes visible. Measured on the pool
2026-12-02: four rows implied **10.01, 6.02, 1.15 and 0.83**, none of which the
pump that published them can produce over 30 days.

The flag beside it speaks only of **possibility**:

| value | flag | why |
|---|---|---|
| ≤ 1.0 | `low` | a month at or below resistive heating means every hour was element-only |
| ≥ 6.0 | `high` | the ceiling is the **identity bound**, `heat ≤ 6 × compressor + element` — the same `HEATING_POWER_COP_CEILING` the heating-power guard uses, so past it the four deltas contradict each other whatever the machine could do |
| 1.0 < value < 6.0 | — | the merely improbable stays unflagged and readable; 5.4 is high for an air-source unit in December and still a number a machine produces |

The ceiling was 8.0 (a Carnot-relative machine limit) until 2026-12-09, and that
described the wrong thing: a row implying **7.37** — heat 5230 kWh against a
ceiling of 4504 — kept its SCOP weighted into the health letter although its own
counters already failed the identity. The flag exists to protect the letter from
a broken counter pair, so it has to name the counters' contradiction, not the
machine's impossibility.

**A flagged pair is withheld from the letter, not scored.** The flag marks a
contradiction, and a contradiction is not an efficiency: scoring it turns the
broken measurement into half the letter's weight. Measured on the pool
2026-12-03, that is what happened in both directions — the two rows implying
0.83 and 0.93 (SCOP 0.92 and 0.94 beside an element share of 51 % and 24 %)
carried **F**, and the row implying 8.04 carried **A**. So `scop_for_grade`
(`efficiency.py`) returns `None` whenever the flag is set, the grade renormalises
over the auxiliary and cycling components, and `efficiency_health_coverage` falls
to 0.5: the same rule the letter already applies to a component that is simply
missing. The raw `scop_total` and its deltas stay in the export, because a reader
has to be able to see the figure beside the flag.

That withholding is the correct reading for the *low* side in particular: the
ratio's numerator omits the buffer tank's standing loss (measured 5.67 and 3.15
kWh/day at the 40 K reference on those two rows), and adding it back puts both at
**1.03 and 1.02** — the whole contradiction, to a tenth. Below that the
compressor's metered heat equals its own electricity, which no machine produces,
so the pair is still not a measurement — but the letter no longer calls it a
verdict on the house.

### Telling a stalled counter from an idle window

A flat cumulative counter reads as **0.0**, and that is the correct rule: measured
on a QA-15, treating flat as missing blanked the SCOP, the auxiliary share and the
health letter on every installation without an element over 30 days. The cost is
that a *stalled* counter and an idle window look identical in the export, and the
two need opposite conclusions — the first makes the ratio a lie, the second makes
it zero.

`fitted.compressor_counter_stalled` is the second signal the rule needs: the
compressor's own speed (`compressormeasuredspeed`, which every transport reports,
unlike `compressor_power`). A counter that did not move while the pump was
turning is a contradiction. `null` when either input is missing — a transport
that reports no speed must not look like a stall.

The pool's 1.5–6.0 band is deliberately **not** used: a ground-source QG sits
above 5 by design and an air-source unit in a cold climate near 2.0, so that band
would flag families rather than contradictions.

## `electricity_per_degree_hour_wh` — the normalised running cost

```text
(compressor_kwh + additional_kwh) × 1000 / heating_degree_hours   [Wh/K·h]
```

The pump's electricity counters in the 30-day SCOP window — compressor plus
element, covering heating, tap water and the element — divided by the heating
demand over the same period. Lower is better.
It exists because `scop_total` cannot answer "is this week better than last
week": that ratio moves with the season, and a homeowner comparing two of their
own months reads the weather. Normalising by the degree-hours removes the
*how much heat the house needed* half of that.

Four things the figure is not, and the name does not say:

- **Not house-size normalised.** Only the weather is. Two houses at the same
  outdoor temperature still differ by floor area and envelope.
- **Not DHW-free.** The numerator carries tap water as well, while the
  denominator is *heating* demand — a house with heavy draw reads worse for a
  reason that is not the heater.
- **Not the whole grid draw.** The counters are the compressor's and the
  element's; the standby floor is missing from them — `powertotal` reads about
  160 W with the compressor at 0 W, and the counters ran 0.1–0.2 kWh per hour
  below the `powertotal` integral (measured 1.63 vs 1.50 kWh). About 3 kWh a day
  is therefore absent from the numerator, which understates a mild window more
  than a cold one because the denominator is small there.
- **Not weather-free either.** Cold hours need more heat per degree-hour *and*
  the compressor delivers it at a lower COP, so the figure still rises in a cold
  spell. It is a running cost, not an efficiency.
- **Not `weather_normalized_heating`.** That field is **heat** per heating
  degree-**day** (`kWh/HDD`); this one is **electricity** per degree-**hour**.
  Both use `DEFAULT_BASE_TEMP_C` = 15 °C — the Swedish degree-day convention's
  17 is *not* used, and a reader who assumes it is will mis-scale the number.
  The two also disagree in kind with `heat_loss_w_per_k` (W/K), which is a
  physical property of the envelope: measured on the pool 2026-12-07, the
  weather-normalised heat figure runs 1.2–1.7× the loss-derived one purely
  because of the base difference.

**The two windows are aligned to different series, on purpose.** The numerator
is the SCOP window's counters (all four aligned to their common span), the
denominator is the heating meter's own alignment — the definition the pool site
has used since it started deriving this by hand. Changing the alignment would
step every installation's series in the pool, so the field reproduces it; when
this was computed in two places, the two could drift and the base temperature
was written down only in a tooltip (which said 17 °C until 2026-12-07).

`None` when an input is missing, when the degree-hours are zero or negative,
or when the window carried no electricity at all. A flat counter is not free
heating, and a zero here would rank first in a lower-is-better comparison —
measured on the pool the same day: one row published `0 Wh/K·h` and led the
"best" sort while its compressor counter had never stepped.

Diagnostic entity (`sensor.*_electricity_per_degree_hour`), exported as
`fitted.electricity_per_degree_hour_wh`. The pool site reads the field and keeps
its own arithmetic only for rows that predate it.

## `cop_heating`

A rolling one-hour window of counter deltas over **heating-mode electrical
only**, stretched up to three hours (`COP_WINDOW_MAX_SECONDS`) when an hour
cannot clear the quantisation floors — see *The heating COP window* above for
the measurement behind it. There is no short-window system COP:
`heatingenergy` is space-heating output while `dhwenergy` meters the DHW *draw*
on the secondary side, so the two cannot be combined into one ratio.

## `cop_dhw`

**One charge segment** (`_update_dhw_charge`), not draw power over compressor
power:

- The segment opens on DHW demand **or on the element's DHW flag**, with the
  previous poll's tank level as its baseline. An element top-up after the demand
  cleared is still DHW production, and without it the segment never carried the
  element energy the volume identification reads.
- It publishes live and finalises on the first poll with neither flag.
- Production = draw since the charge started + tank change against that
  baseline; a segment with no compressor work is element-only and capped at
  COP 1.0.

Two invariants that are easy to break in review:

1. The interval that clears the demand is **not** booked — the closing publish
   uses `charge.last_tank`.
2. Element-only evidence checks the **compressor counter** delta
   (`interval_dhw_compressor` is zero for every status but hot water), so a
   defrost cannot read as element heat.

A counter reset drops the window and the open charge; a charge older than
`DHW_CHARGE_MAX_SECONDS` restarts its baseline.

## The defrost count

`defrost_count` counts **completed defrosts** on the falling edge of the pump's
flag (input 67). The flag is not a countdown: the pump raises it when it
requests a defrost and clears it when the cycle ends — measured `on` for exactly
five minutes every ~50, 7 cycles in 6 h on a live QE-6 — so one `on → off`
transition is one defrost.

**Why a counter is needed at all.** The flag is exposed as a `binary_sensor`,
which records no long-term statistics, and raw states are purged after ~10 days.
Any past window's defrost count is therefore unrecoverable, and the two proxies
tried for it failed badly: hourly `bt15` maximum above 5 °C and a `bt15` sawtooth
of more than 3 K with the compressor running, calibrated against 11 days of
truth (264 defrosts), found **15 of 264 (6 %)**.

**How to read it.** It is `total_increasing`, persisted in the COP store and
restored on start, so its **hourly statistics delta is the defrosts per hour** —
which is what makes an hour comparable: a window containing a defrost is not
comparable with one that does not. The one-day delta also feeds the cycling
rate: it is subtracted from the compressor-starts delta before
`starts_per_hour`, so a defrost restart does not read as compressor cycling
(schema 29; see *The efficiency health grade*).

Two limits worth knowing:

- **A poll that carries no flag is not a defrost ending.** The last state is
  forgotten rather than compared, so a gap cannot manufacture a count. On a
  transport whose payload has no `time_to_defrost`, the counter simply never
  advances.
- **A cleared request counts, whether or not the pump then ran a cycle.** Input
  67 says "the pump wants a defrost"; a request raised and withdrawn without a
  cycle would still add one. It is a cycle *request* count, and the measured
  cadence matches the observed 4–5 minute stops.

The counter is a diagnostic entity created explicitly, so it is in no
`DEFAULT_ENABLED_*` list and in `special_sensor_keys`.

## The DHW charging counters

The pump has **no meter for charging the tank**. `dhwenergy` meters the *draw* on
the secondary side (BT33 → BT34 × BF1), so it reads **0.00 kWh while a charge
runs** — that is the design, not a missing counter ([qe-architecture §11](qe-architecture.md#11-what-the-temperatures-mean)).
The compressor's charging work therefore lands in `compressorenergy` alone, and
a naive `heatingenergy / compressorenergy` ratio collapses below 1 for exactly
those hours. Measured 2026-11-24 03:00–06:00: BT30 rose 53.7 → 63.5 °C while the
two counters reported 0.8 / 0.5 / 0.8 kWh of heat against 1.4 / 1.2 / 1.4 kWh of
compressor work, and the ratio returned to 2.4–2.7 the moment the charge ended.
Such a window is not published as a heating COP (see *Power* above); the two
counters below are what make the work those hours spent visible.

Two sensors make that electricity visible:

| Sensor | What it sums |
|---|---|
| `dhw_charge_electrical_energy` | every kWh the electrical split **attributed to hot water** — compressor and element together |
| `dhw_charge_element_energy` | the **element's** share of that, and only while the addition shunt is closed |

Both are `total_increasing` kWh counters, persisted in the COP store and restored
on start: a counter that restarts at zero is read as a reset in the statistics.
They are **diagnostic** entities and derived keys, so they are created explicitly
and are deliberately absent from every `DEFAULT_ENABLED_*` list.

**One classifier, two questions.** Both read `_split_electrical_input`, the same
function the COP ratios use — a second mode test keyed on `hp_status` would be a
copy that drifts from the ratios it is supposed to explain. Only the newest
interval is booked, because the COP window is re-walked on every poll.

**Why the element counter is gated on the shunt.** `qn8position` open means the
addition shunt blends tank water into the heating circuit, so the element's heat
is delivered to the house and belongs to the heating ratio. The electrical
counter still books the kWh (the electricity was consumed either way); the
element counter does not, because it claims the heat stayed in the tank. The
gate is `shunt_blends_into_heating` — one spelling of the rule, shared with
`element_only_tank_balance`. A missing `qn8position` is not evidence of heat
flow, so an install without it behaves as before.

**Not in the summary export, on purpose.** Both figures are lifetime totals with
no window of their own, so a cross-install comparison would compare counters of
different ages — the reason `compressorenergy` is not pooled either. They are in
the config-entry diagnostics (`cop.charge_electrical_kwh` /
`cop.charge_element_kwh`) and as entities, where a dump is taken at one instant.

## `dhw_standing_loss`

An EMA persisted in `qvantum.efficiency.<entry_id>` and restored before the first
refresh, so a restart no longer blanks it. The **open free-cooling window is
deliberately not persisted**: the tank went unsampled across the restart, and
resuming would book an unobserved draw as standing loss. A fresh window starts
on the next idle poll.

What the EMA holds is a **coefficient, not a daily figure**: windows are
normalised by the tank-to-ambient difference and the published kWh/d is the
coefficient quoted at `REFERENCE_DELTA_K` (40 K). Without that normalisation the
number tracked the tank temperature rather than the insulation — one window
after a 69 °C extra-hot-water run moved a live install from 2.5 to 5.1 kWh/d.
The volume is the identified one when present, and the store key is
`dhw_standing_loss_per_k`; a snapshot written under the old key is ignored,
never reinterpreted. The newest window's evidence (hours, drop, tank mean,
ambient and its source, ΔT, volume) travels as sensor attributes, and the
**number of accepted windows and their total hours** (`dhw_standing_episodes`,
`dhw_standing_hours`, both persisted) travel with the summary: the coefficient is
an EMA, so a single night and twenty publish the same figure, and a pooled row
cannot weigh what it cannot count.

Both are **`null` until something is counted**, never `0`. An installation that
upgrades keeps the coefficient it learnt before the counters existed, and `0`
beside a non-null coefficient would read as "measured, nothing there" — a state
that cannot occur, since every accepted window produces one. `0` therefore only
ever appears with a null coefficient.

The ambient is only a BT2 that is a **temperature**. BT2 is a wired room-air
sensor whose room the installer picks, so it proxies the tank's surroundings
rather than measuring them; an install whose tank stands colder than BT2's room
gets a biased figure that no payload can flag. Without a probe the sensor holds
the firmware's placeholder (a QE4 owner reported a fixed −30 °C, 2026-10-23), and
the pump's room value then comes from the configured sensor.

`bt2` is therefore skipped when `BT2 Detected` (input 86) says it is not fitted,
or when it reads at or below `BT2_PLACEHOLDER_MAX_C` (−25 °C — the cloud carries
no bit, so the value has to say it). The bound is deliberately lower than the
curve's room band: a tank in an unheated garage at −5 °C is a valid window, while
averaging a placeholder in would divide by 85 K instead of ~34 K and publish
~40 % of the true coefficient. The window then falls through to
`room_temp_external` / `room_temp_ext`, or is discarded when neither exists.

The statistics picker applies the same rule: `pick_indoor_metric_key` skips a
candidate whose series median is not a room temperature
(`INDOOR_SERIES_MIN_C` / `INDOOR_SERIES_MAX_C`, −10…45 °C — a placeholder records
−30 °C as an ordinary series), and skips BT2 outright when the pump reports no
probe. That matters because the picker's fallback exists for a newly configured
sensor with no history: without the guard it selected the placeholder, and a
−50 K room error puts the curve trims on their clamp and inflates the heat-loss
coefficient, the time constant and the solar aperture. No series beats a
plausible wrong one.

## The DHW heat-meter comparison

`dhw_heat_meter_deviation` is a **poll-resolution integral**, not a statistics
product: `mean(flow) · mean(ΔT)` is not the integral of `flow · ΔT`. On a live
install the product read 0.7 kWh against a 17.3 kWh meter over three days, where
the poll integral landed within 2.8 %.

`plant_analytics.DhwMeterWindow` accumulates it (hourly buckets, a week long, gap
and counter-reset guarded) where the interval is known — the main coordinator's
poll — publishes `dhw_meter_estimated_kwh` / `dhw_meter_metered_kwh` /
`dhw_meter_draw_hours` in `values`, and is persisted under `dhw_meter` in the COP
store. The efficiency coordinator applies the gates (draw time and metered
energy) and raises the warning, so the figure also works without a recorder.
Diagnostics dump it as `cop.dhw_meter`.

**The warning tracks movement, not the level.** The level carries a structural
bias: an integral over poll instants misses whatever part of a short draw falls
between two polls. Measured on the owner's QE-6 (2026-11-23): a steady **−23 %**
with 3.0 h of draw over 7 days, unchanged for three weeks — the metered side
agreeing with its own monthly counter (6.8 kWh/day both ways), so the shortfall
was the estimate. A ±20 % level threshold was therefore permanently on, which
teaches a user to ignore the sensor.

Two things raise it instead:

- the level moved more than **5 points** between the window's two halves. A
  7-day window's daily mean spans ±0.2 points when nothing changes (measured
  4–22 Nov), and the one documented change ramped at ~4 points/day as the window
  slid over it — so 5 points in a day cannot be sampling noise. The dump carries
  both halves (`dhw_heat_meter_deviation_recent` / `_prior`) so a report shows
  *why* it fired.
- the level is beyond **±40 %**, which no sampling bias explains in either
  direction — the case a change test cannot see, an installation where the two
  never agreed.

`plant_analytics.DhwMeterWindow.split_totals` supplies the two halves from the
same buckets, so no extra state is persisted.

## The identified buffer-tank volume

The volume in that balance is **identified, not assumed**. With the compressor
idle and nothing drawn, the element is the only heat source, so

```
V = Σelement_kWh / (ΣΔbt30 · c)        gates: ≥ 1.5 kWh, ≥ 3 K, 50–500 L
```

An interval only counts when **nothing else** can take heat out of the tank
either: `element_only_tank_balance` also requires the addition shunt closed
(`qn8position` = 0) and **no step of the `heatingenergy` counter** in the
interval. The counter is the signal, not the derived `heatingpower`: that one is
computed after the COP pass and reads zero whenever the compressor is not
heating, which is exactly the state being guarded, so it could never fire.

Both guards were missing once. Measured on a QE-6 (2026-10-21) an
extra-hot-water run sat *idle with the element demanded* while `qn8position` had
been 7 and the heating circuit was taking 2.3 kW — tank water was heating the
house, so the element's energy would have been divided by a rise it did not
fully cause, inflating the volume and, linearly, the DHW COP. A payload that
carries neither metric keeps identifying as before (absence is not heat flow),
and neither reading may enter the COP window's counter-reset check: they are not
energy counters.

The datasheet 175 L (QE/QG/QG-C/QH-175; the QGM wall unit QH100 is smaller and
unpublished) is only the fallback. It is a fair fallback: `bt30` is one point in
the stratified tank, so how much energy one kelvin represents depends on how the
charge mixes it, and measured on a QE-6 (2026-10-21) an element-only charge gave
1.60 kWh over 7.7 K → **179 L**, i.e. the nameplate holds there. It is
EMA-smoothed, persisted as `dhw_tank_liters` with the COP snapshot, used for the
live ratio of its own charge, exposed on `cop_dhw` (`charge_open`,
`tank_liters`) and in the diagnostics `cop` block — a new COP-store field belongs
there in the same PR.

## Diagnostics

The dump carries an `efficiency` block beside `curve`: a **fixed list** of the
snapshot's headline figures — not every attribute, so a field absent from this
list is absent rather than null — plus two inputs of its own:
`building_fit_rows` and `building_indoor_key`, the four figures the export
*derives* rather than stores: `eta_s_percent` / `eu_class` and their `_90d`
twins, the health-grade components, and the solar models the gain figure
reads — `solar_source` (`curve`) with `solar_b_m2` / `solar_trust` /
`solar_valid` (hourly) and `daily_solar_b_m2` / `daily_solar_trust` /
`daily_solar_valid` / `daily_solar_n_days` (day-block), all `null` when no
model is identified. The models are the curve coordinator's; the block names
their source so a dump cannot be read as a second, divergent fit. The derivation is `plant_analytics.eu_label`, called by the sensor
attributes, the summary export and the dump, so a report can answer "why is my
class A+?" instead of pointing at a figure it cannot see. `tests/test_diagnostics.py`
pins the parity: every key in `summary.FITTED_EFFICIENCY_KEYS` must appear in the
dump, so the two whitelists cannot drift apart again. A null `heat_loss_w_per_k` has two very different causes —
too few hours where indoor, outdoor and power coincide, or a slope that is not
positive — and the published figure cannot say which. Measured on an installation
whose dump showed `building_coverage_days` 24.79 with the coefficient null and
`building_fit_rows` 3: the window was ample and the fit starved, which is the
opposite conclusion to the one the null alone suggests. A field that is missing
from the dump cannot be read from a user's report, which is why the curve
snapshot already works this way.

## The two tap-water comfort sensors

Both are **estimates from a tank model**, and their names say what they are:

- `tap_water_minutes` → *Remaining shower minutes*:
  `(V/flow)·ln((tank − cold)/(38 − cold))` — the time until the tap falls to the
  38 °C shower temperature at the EMA of the observed shower flow.
- `tap_water_cap` → *Showers remaining*: those minutes divided by the EMA shower
  duration.

Neither is a volume, an energy or the capacity *level*
(`tap_water_capacity_target`, which is the app's 1–7 — see
[tap-water capacity](tap-water-capacity.md)). The flow and duration only update
while water runs, so the figures hold their last shower's values.
