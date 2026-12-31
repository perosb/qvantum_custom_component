[![qvantum_custom_component](https://img.shields.io/github/release/perosb/qvantum_custom_component/all.svg?label=current%20release)](https://github.com/perosb/qvantum_custom_component) [![downloads](https://img.shields.io/github/downloads/perosb/qvantum_custom_component/total?label=downloads)](https://github.com/perosb/qvantum_custom_component)

## Qvantum Heat Pump Integration for Home Assistant

Connect a Qvantum heat pump to Home Assistant using either the Qvantum cloud API or a direct local Modbus TCP connection.

Tested on **QE** (exhaust air) and **QG** (ground source). It uses Qvantum's shared cloud API and Modbus register map and is expected to work with **QA+QH** (air source) where the same metrics and settings exist; the QE-specific details in [docs/qe-architecture.md](docs/qe-architecture.md) do not necessarily apply to other models.

- **Cloud mode (HTTP):** Uses your Qvantum account for live metrics, firmware details, SmartControl and cloud settings.
- **Local Modbus mode:** Connects directly on your LAN without an account or cloud session, with faster local polling.

### Installation

Requires Home Assistant **2026.9** or newer.

1. **HACS (recommended):** Search for **Qvantum Heat Pump** and install it.
   [![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=perosb&repository=qvantum_custom_component&category=integration)
2. **Manual:** Extract the latest release to `custom_components/qvantum/`.
3. **Add the integration:** **Settings → Devices & Services → Add Integration → Qvantum Heat Pump**, then choose **Qvantum cloud (HTTP)** or **Local Modbus (offline)**.

Only one Qvantum instance can be configured; use **Reconfigure** to switch modes later. Entity IDs in this README are examples — Home Assistant prefixes them with your device name.

#### Cloud setup

Sign in with your Qvantum account email and password.

> [!CAUTION]
> Cloud mode uses the same internal API as the Qvantum app. It is experimental and runs at your own risk.

#### Local Modbus setup

1. In the Qvantum app, enable **Modbus external** (Installer → Service mode → Connectivity).
2. Enter the host (default `Qvantum-HP`), port, unit ID and poll interval (default 15 s, minimum 5 s).

> [!IMPORTANT]
> Local Modbus is read-only until **Enable writing via Modbus** is enabled. Incorrect or out-of-range writes may affect performance, warranty and system lifecycle.

### Features

- **Adaptive heating curve:** Learns your house from the forecast, sun, delivered heat and room response, then writes its own curve back. Starts in shadow mode, takes over only once ready, and hands control back on failure. Supports multiple room sensors with individual offsets, an away hold with learned warm-up, a comfort sensor, write diagnostics/journal, and optional wind, COP-feedback, pre-charge, load and internal-gain adjustments. Runs on Modbus or cloud with write access. [How it works →](docs/heating-curve.md)
- **Curve card:** Bundled Lovelace card (`qvantum-curve-card`) showing baseline, shadow curve, written table, write band and adjustment terms.
- **Monitoring:** Temperatures, pressure, energy, power, status, defrost, connectivity, filter time and more. Machine-internal values live under **Diagnostics**; alarms carry Qvantum's friendly name.
- **Efficiency analytics:** COP and rolling SCOP, auxiliary-heat share, heat-loss coefficient, degree hours, weather-normalized consumption, DHW standing loss, DHW heat-meter check, compressor cycling/speed/power and an A–F health grade — no extra hardware. [Details →](docs/derived-metrics.md)
- **Thermal mass:** Envelope time constant and heat capacity identified from cool-downs.
- **Solar:** Current irradiance and a self-calibrated solar-gain estimate from Open-Meteo; no PV system required.
- **Control and hot water:** Operation modes, targets, vacation mode, ventilation (incl. adaptive fan regulation on QE that holds BT15 around its working point with a self-calibrating feed-forward model), settings, and a `water_heater` entity with Normal/Extra modes (plus Off where manual DHW control is available).
- **Energy Dashboard:** Compressor, heating, DHW, additional and total energy sensors are ready for one-click setup.
- **Device automations:** Triggers and conditions for defrost, compressor blocking, freeze protection, connectivity, ventilation filter time, alarms, extra DHW, shower and low tank capacity.
- **External room temperature feed:** Sends one or more Home Assistant room sensors (with per-sensor offsets) to the pump as its external room temperature.
- **Modbus writes:** Optional local writes for supported targets, DHW, fan, operation, room compensation and sensor settings.

### Adaptive heating curve

**The pump's Auto curve is a fixed table. This one learns your house.**

It starts in **shadow mode**: nothing is written until the deviation from the pump's own curve passes the readiness gate, then `sensor.qvantum_adaptive_curve_deviation` reports `ready` and you can enable `switch.qvantum_adaptive_curve_control`. The integration never enables it itself; once readiness has held for a day it opens a repair issue that asks.

It requires a transport that can write settings: **Local Modbus** with **Enable writing via Modbus**, or **cloud** with **Elevate Access**. While active it writes only points the forecast can reach, with a 0.75 K dead band, and never overrides the indoor cap or the pump's supply limits. If the pump leaves the curve, the integration drops to shadow and asks rather than fighting the choice. Switching the integration's control off hands the pump back to its own Auto curve.

Restarting Home Assistant does **not** hand back: the pump keeps running the last table written until supervision returns.

**Get started:** enable Modbus writing (or Elevated cloud access), let it run in shadow mode until `ready`, then turn on the adaptive-curve switch. Add `/qvantum/qvantum-curve-card.js` as a JavaScript module dashboard resource and add:

```yaml
type: custom:qvantum-curve-card
```

Optional curve terms are configured in the integration settings or via `qvantum.set_curve_terms`: solar, room-error integral and load are on by default; wind, COP feedback, cold-snap pre-charge and the learned internal-gain pattern are off by default. When the house has wind evidence — a usable coefficient of its own, or a season of cold, windy hours past the fits' gates — a repair issue offers to enable wind; it is never enabled automatically. `qvantum.recalibrate` re-runs the day-block calibration and internal-gain profile without writing to the pump.

### Adaptive fan regulation (QE)

On QE exhaust-air pumps the integration can regulate the extract-air fan around the commissioned speed to keep BT15 (air leaving the evaporator) inside −1…+1 °C. Enable `switch.qvantum_adaptive_fan_control` (entity IDs may carry the device prefix); it captures the current `fan_speed_2` as the base and steps it in 5 % increments up to `number.qvantum_adaptive_fan_ceiling` (default `min(100, max(90, base+5))`). Base and ceiling are attributes on the switch, and switching off or removing the integration restores the base. Keep the ceiling within the pump model's documented ventilation range.

- Runs while the compressor runs in heating or DHW charging, pauses under defrost and for 10 minutes after it, keeps its level across compressor stops shorter than 15 minutes, returns one step toward the base after BT15 stays above +0.3 °C for 15 minutes, and restores the base on disable, unload, removal or a longer stop.
- A step is kept only when BT15 rises at least 0.3 °C **and** the air-side extraction index (flow × (BT14 − BT15)) rises at least 3 % without a confounding compressor-rpm move; an ineffective step is reverted and not retried until BT15 falls 1 °C below the trial level. No step is taken while BT15 is still rising.
- Learns the installation's own BT15 model while the fan sits on the base in heating and uses it to anticipate steps before BT15 falls (feed-forward); the reactive effect gate remains the judge. The step-effect prior and rpm guard are self-calibrated from the installation's own trials and model slope, falling back to the QE-6 figures until local evidence exists.
- Switch attributes `model`, `step_effect` and `rpm_guard` show model health and self-calibration state; the summary exports `plant.fan_adapt` (schema 36+, with `step_effect` and `rpm_guard` from schema 37). Behaviour, measurements and limits: [docs/qe-architecture.md](docs/qe-architecture.md).

### External room temperature feed

The Qvantum app's sensor setting can use an external room temperature supplied by Home Assistant. In Modbus mode with writing enabled, open **Configure**, pick one or more room sensors under **External room temperature source**, and select **External** as the pump's indoor temperature source. With several sensors, each gets an offset entity and the coldest plausible adjusted reading is fed.

The integration refreshes the value at least every 4 minutes so the pump's watchdog stays satisfied; manual writes to the feed number are overwritten while the feed is active. Clear the selection to turn it off. The pump's external room temperature is also exposed as a sensor.

### Services

- `qvantum.extra_hot_water` — schedule extra hot water (`device_id`, `minutes` 0–480).
- `qvantum.set_curve_control` — switch the adaptive curve between `shadow` and `active`.
- `qvantum.set_curve_terms` — toggle the optional curve terms.
- `qvantum.recalibrate` — re-run calibration now (writes nothing to the pump).
- `qvantum.export_summary` — write and return the anonymous summary.
- `qvantum.telemetry_upload` / `qvantum.telemetry_delete` — send or erase opt-in shared summaries.

### Summary export and anonymous sharing (opt-in)

`qvantum.export_summary` produces a compact, whitelist-built summary: pump model and firmware, settings (incl. adaptive fan state, model health and self-calibration source), identified envelope/curve figures and counters. It contains no entity ids, names, coordinates, energy totals, schedules or series, and sends nothing by itself. Download it from `/api/qvantum/summary` or find `config/qvantum_summary.json`.

Sharing is **opt-in and never implied**: after a week a repair issue asks once, and accepting uploads the same summary every five days. Declining changes nothing else, including the adaptive curve. Details, field list and erasure: [docs/telemetry.md](docs/telemetry.md).

### Elevate Access

Cloud HTTP only: the **Elevate Access** button grants temporary advanced settings and maintenance access. Use it only when needed.

> [!WARNING]
> Elevate Access creates a Qvantum “Remote Service” access for your user and effectively grants service/installer-level permissions.

Entities: an **Elevate Access** button and an **Elevated access expiration** timestamp sensor (diagnostic) on the device; the button is cloud-only.

### Documentation

- [QE architecture](docs/qe-architecture.md) — buffer tank, through-flow DHW, immersion heater, draw power and sensor map.
- [QE quick reference](docs/qe-architecture-quick-reference.md) — compact version.
- [QG per-compressor registers](docs/compressor-units.md) — two-unit block and why legacy values are means.
- [Alarm codes](docs/alarm-codes.md) — friendly names and the English-only policy.
- [Heating curve](docs/heating-curve.md) — Auto vs User defined, registers and the adaptive curve.
- [Derived metrics](docs/derived-metrics.md) — power, COP and DHW calculations.
- [Tap-water capacity](docs/tap-water-capacity.md) — the 1–7 preset and start/stop pair.
- [Telemetry](docs/telemetry.md) — opt-in summary contents and storage.

### Getting help

Open an issue in the [issue tracker](https://github.com/perosb/qvantum_custom_component/issues); a diagnostics download (**Settings → Devices & Services → Qvantum → ⋮ → Download diagnostics**) answers most questions and is redacted before it leaves your system.

The adaptive curve is this integration's feature, not a Qvantum one: questions about it belong here, not with Qvantum support.

### Changelog

Per-release notes live in [`docs/releases/`](docs/releases/); the latest are linked from the GitHub release page.
