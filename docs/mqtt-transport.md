# MQTT transport — proof of concept

A third transport beside cloud HTTP and local Modbus, on the same
`QvantumClient` contract. It exists to answer one question: what does a third
transport cost, and does the existing architecture absorb it? ~640 lines of
production code, and yes.

**Not a shipped feature, and not on `main`.** The protocol below is still
**ours**: it assumes the pump carries the whole snapshot — metrics, settings and
commands — which is what the display's own MQTT API does not do. That API
publishes a telemetry feed and, when events are enabled, a set of event
packages; the path is a display publishing to a broker, and the one thing still
missing is a capture of its real topics. The event-topic literals this branch
followed were withdrawn in the current image, so the capture is now the only
source for that half of the contract.

## Protocol

Everything rides one envelope, matching the shape the display's own MQTT API
uses (`{"hpid": ..., "p": ...}`):

```
qvantum/<serial>/state         retained   {"metrics": {...}, "settings": {...}}
qvantum/<serial>/cmd           write      {"set": {name: value, ...}}
                                          {"cmd": {"name": ..., "args": {...}}}
qvantum/<serial>/cmd-res       ack        {"ok": true, "applied": {...}}
                                          {"ok": true, "result": {...}}
qvantum/<serial>/availability  retained   online / offline (last will, from the pump;
                                          this client only subscribes)
```

The names live in one place, `topics.TopicLayout`. `POC_LAYOUT` is the shape
above; `DISPLAY_LAYOUT` is the display's, and it currently has **no event
topics**: the suffixes it used before (`events/parameters`, `events/alarms`,
`events/compressor_state`) are not in the image any more. A caller can still
name a suffix of its own — the client subscribes to whatever the layout lists
and keeps the last document per topic in `events` — but that is a probe, not a
contract, until a broker capture supplies the replacement.

Nothing from an event is merged into `metrics` or `settings`: the settings names
and the alarm/compressor packages still need a mapping decision. The config flow
builds `POC_LAYOUT` until the capture says what the display's telemetry and
command topics actually are.

The three verbs are the three things a transport has to carry: **metrics**
(read), **settings** (read and write) and **commands** (operations that are
neither, such as the setpoint list or the compressor speed cap). Qvantum signs
their responses with a certificate in the display; we cannot, so the ack is a
plain `p` and the difference is documented rather than faked.

Reads are served from the last pushed snapshot. Writes and commands are
request/response with a timeout, one at a time. A new snapshot asks the
coordinator for a refresh, so derived metrics still go through the one path they
always did.

**The transport does not poll.** `resolve_poll_interval` returns `None` for MQTT,
so the coordinator runs no timer at all: freshness comes from the broker and
liveness comes from the availability topic. That is the point of a push
transport, and it is why the availability handling is not optional — without it
a dead pump would serve its last snapshot forever, and nothing would say so.

## How the code is arranged

The client side lives in the standalone package repository
`perosb/qvantum-client` on branch `poc/mqtt-transport-v2`
(`src/qvantum_client/mqtt/` there); this branch carries the Home Assistant
side.

- `qvantum_client/mqtt/topics.py` — topic layout and envelope.
- `qvantum_client/mqtt/client.py` — `QvantumMqttClient`. Home-Assistant-free:
  the broker is reached through two injected coroutines.
- `qvantum_client/mqtt/inventory.py` — telemetry item → canonical metric key.
- The HA layer (`__init__.py`) wires those two coroutines to
  `mqtt.async_subscribe` / `mqtt.async_publish`.
- **The adaptive curve runs here too**, for the same reason it does on the
  cloud: its writes are settings, and `write_access` asks the link's own flag.
  Left out for now: the external-room-temperature feed, which writes holding 14
  on a Modbus timer.
- `config_flow.py` — the transport is chosen with `CONF_TRANSPORT`, which falls
  back to `CONF_MODBUS_TCP`, so no entry needs migrating. Both the setup menu and
  reconfigure offer it: an existing entry can be moved onto the broker without
  being deleted and recreated (which would also revert the curve to Auto on the
  way out).

## Running it

The target is a display publishing to a broker: nothing in this branch connects
to the display, and the display is configured on its own panel (**Host**,
**Status**, **Telemetry**, **Telemetry interval**, **Events**).

1. **Install this branch** into the instance's `custom_components/qvantum/`
   (HACS → custom repository → this repo → this branch, or copy the folder).
   The published `qvantum-client` wheel does not carry the MQTT module yet, so
   install the client branch into the Home Assistant environment as well (its
   version matches the manifest requirement, so HA keeps it):
   `pip install --no-deps "qvantum-client @ git+https://github.com/perosb/qvantum-client@poc/mqtt-transport-v2"`
   — in the dev container `docker exec hassdev pip install --no-deps ...` before
   restarting the container. Home Assistant's MQTT integration must be
   configured on the same broker.
2. **Add the entry**: Settings → Devices & Services → Add integration → Qvantum
   → **MQTT**, topic prefix `qvantum`, serial = the display's, writes on if you
   want the write path.
3. **Point the display at the broker** and watch what it actually publishes.
   The only literals left in the image are `qvantum/` (telemetry prefix) and
   `availability`; the event suffixes are gone, so the rest of each topic is
   composed at runtime and has not been measured. A capture comes before the
   client's topic table is final:

   ```sh
   mosquitto_sub -h <broker> -v -t '#'
   ```

   The client already reads the display's **flat telemetry document**
   (`inventory.py` maps the names that differ from the canonical keys) beside
   this POC's own snapshot shape, so the payload half is in place; the topic
   names are the open item.

**`single_config_entry` is still on.** If the instance already has a Qvantum
entry, the flow aborts; remove it, or test on an instance without one.

**Entity ids get a suffix.** A second entry on an instance that already has one
produces `sensor.qvantum_…_2` for every entity whose name collides.

## What this branch adds to `main`

`main` already carries the transport vocabulary (`transport_kind`, `is_cloud`,
`is_full_payload`, `write_access`) and runs the adaptive curve on every transport
that can write. This branch adds only the transport itself:

- the `qvantum_client.mqtt` package on the `perosb/qvantum-client` branch
  `poc/mqtt-transport-v2` (client, topics, envelope, inventory);
- `CONF_TRANSPORT = "mqtt"` and the `CONF_MQTT_*` options, with `transport_kind`
  and `resolve_transport` accepting the third value;
- no poll interval (`resolve_poll_interval` returns `None`), plus the one-shot
  offline retry that replaces it when an update fails;
- the config flow's MQTT step and reconfigure step, and the options dialog's
  curve terms without an interval.

## What is proven, and what is not

The transport is proven against Home Assistant's own broker with unit tests
(`tests/test_mqtt_client.py` in `perosb/qvantum-client`, `tests/test_mqtt_transport.py`
here): reads served from the pushed snapshot, writes as request/response with
a timeout, the tap-water capacity mapping, the flat telemetry document through
`inventory.py`, and the three-way availability document (online / deliberate
offline / last will).

It was also exercised end to end — 99 metrics and 31 settings read, `curve_10`
30 → 31 round-tripped, an unknown key rejected, the entry loading with 129
entities, a `number.set_value` 15 → 16 from the UI through the broker — against
a simulator that stood in for the pump. **That simulator has been removed**: it
published a snapshot shape the display does not, and keeping it working would
have meant maintaining a fiction beside the real contract.

Two requirements therefore sit on the publisher (the display, once it is
configured against a broker): it must set a retained `offline` last will (or its
death is invisible) and republish a retained `online` on connect (or its return
is). **The payload is a JSON document**
(`{"status": "online"}` / `{"status": "offline", "client_initiated_disconnect":
<bool>}`), which is what `topics.encode_availability` / `decode_availability`
speak; the bare words are still read, so a retained message from an older run
does not strand an installation after an upgrade. This client only subscribes —
publishing `online` on the pump's topic would hide a dead pump and feed our own
message back as if it were the pump's.

Because a lost `online` would otherwise strand the entities until Home
Assistant restarts, a **failed** update arms a single retry five minutes out
(`_OFFLINE_RETRY_SECONDS`). It exists only in the failure state: the first
success cancels it, and it is never armed on a transport that has a poll
interval to retry on its own. So working installations still run no timer —
the timer is what happens *instead of* polling only when something is already
broken.

Not proven: that the feed carries the **Modbus equivalents**. It publishes a
named telemetry list to a configured broker and can enable event packages (the
parameter event is not in the current image), and the working assumption is that
the rest follows — `heatingenergy` above all, because the COP is derived from
counters. Until `get_telemetry_inventory` shows them, read an absent item as
"not in this image", not as "not planned".
`send_command` is still shaped from the display's own command set
(`read_all_setpoints`, `set_setpoint`, `limit_max_compressor_speed`) rather than
from a response we have seen.

## The display's MQTT API

It is configured on the panel (host, status, telemetry, events) and speaks a
configuration document with three sections — `{connection, telemetry, events}`.
Commands are served whenever the broker is configured rather than through a
section of their own:

The three sections are:

- `connection` — `enabled`, `host`, `port`, `tls`, `keep_alive` (seconds,
  1–65535) and `auth_type` (`username` with `username`/`password`, or `cert`
  with a client certificate);
- **`telemetry`** — `enabled`, `frequency` (seconds, **minimum 5**) and `items`
  (`"default"`, **`"all"`**, or an explicit list). It publishes on a topic under
  the prefix **`qvantum/`**, and `get_telemetry_inventory` returns the catalogue.
- commands are **not a section any more**: `Modbus::MqttAPI::CommandConfig`,
  `Command JSON must contain 'enabled' field of type bool` and the log
  `Commands: enabled=%s` are gone from that build, so the channel is served
  whenever the broker is configured. The allowlist is unchanged — a command
  that is not exposed still answers `Command is not exposed over MQTT API` —
  and a request is still `heatpump_command_id`, version 1 and an `arguments`
  object, with `status_code` in the response.

  **Version 2 exists beside it and the envelope is now normalised.** The version
  field is read from the outer command object (an inner one is ignored with a
  warning) and validated as **1 or 2**; the command must carry a non-empty name
  and an `args` object, and a normalisation step maps the older form onto the
  current one (`Failed to normalize MQTT command`). v2 **rejects the target
  id** (`Version 2 does not accept a target id`) while v1 still requires it
  (`Expected an unsigned heatpump_command_id`). A v1 request — what this client
  sends — is therefore unchanged; sending 2 is the new option, not a
  replacement. Measure against a display before changing `send_command`.

  **Settings are a separate surface from commands.** `get_settings` and
  `update_settings` require API version 2. The settings table now carries its
  allowed values, so a setting can be sent as a named value or a number, and the
  heating curve is an object: `heating_curve_type` (`predefined`/`manual`, or
  0/1) together with `heating_curve`, which is either a manual curve object
  containing exactly `-30`, `-20`, `-10`, `0`, `10`, `20` and `30` or a
  predefined curve given as a number (`heating_curve must be a manual curve
  defined in an object or a predefined curve defined by a number`). The old
  flat `heating_curve_at_*` names are not in the image, and the legacy setting
  alias is gone: `unit_on` is no longer in the image, the setting is `unit`, and
  the legacy-name error (`Supply only one of the current and legacy setting
  names`) is gone with it. `bt1_mode` accepts `local_sensor`,
  `local_sensor_shared`, `cloud`, `forecast` and `override` (or 0–4), and
  `op_mode` accepts `auto`, `manual` and `only_addition` (or 0–2). Value
  validation answers with typed errors (`Expected bool`, `Expected string
  enum`, `Unknown string enum`, `Unsupported value type`, `Value outside
  supported range`, `Can not find parameter`, `Insufficient access level`) —
  error text only, no envelope change. The controller setpoint list is a
  separate namespace: each entry carries an id and a `decimals` field
  (`sp_whethertheupperunitallowsdefrost` carries 0), so a client that formats
  setpoints must read that field rather than assume integers.
- **`events`** — `enabled`. The topic suffixes this branch used to follow
  (`events/parameters`, `events/alarms`, `events/compressor_state`) are **not in
  the current image**; the event names and the packages remain, with the base
  `qvantum/` composed in code. Whether the parameter event was renamed or
  withdrawn, and where the alarm/compressor packages now land, needs a broker
  capture. When they return, their keys are names, never positions.

The catalogue is a list of **named items**, not the whole snapshot this POC's own
`state` topic carries. Some of them are readings the Modbus map does not have:
`bt24` crank-case temperature, `bp1_pressure`/`bp2_pressure` (low- and high-side
refrigerant pressure, unitless in the catalogue) and `compressor_current`, beside
`bt12` (external heating supply) and `dm` (degree minutes). A renamed
description is not a renamed item: `bt14`/`bt15` are now "heat-source
inlet/outlet", the heater relays carry their wattage, and
`compressormeasuredspeed` is documented as the **maximum** of two units rather
than their sum.

**The item keys changed without a compatibility alias.** The QG keys lost
`_temperature`/`_rps` (`qg2_bp1_temperature` → `qg2_bp1`,
`qg1_compressor_speed_rps` → `qg1_compressor_speed`), the energy counters lost
`_kwh` (`compressor_energy`, `additional_energy`), and the relays and valve are
`heater_l1`…`heater_l3`, `qm10`, `qn8`; `fan_control_voltage` became
`fan_speed` and now reports a relative percentage rather than volts. The
`display_fw_version`/`uptime_us` items are `display_firmware_version`/`uptime`.
`qvantum_client/mqtt/inventory.py` keeps both generations, so a display on either image
reads, and passes anything it does not know straight through. The pump keys had
a catalogue bug: an older image advertised the key **`gp1` for both**
`gp1_speed` and `gp2_speed`; the current feed carries a distinct `gp2`, and the
map handles both (on the older image GP2 still arrives as `gp1`). The client
accepts both payload shapes: this POC's `{"metrics", "settings"}` snapshot and
the firmware's flat item document.

**The feed carries the heating counter and the pump status.** The catalogue
lists `heatingenergy` under the key `heating_energy` ("Cumulative heating
energy", kWh, number, three decimals) and `hp_status` under `heatpump_status`
("Current heat pump operating status", a string with no unit). The heating
counter is a register read like the other energy counters; the status item has
a value-provider pointer and is composed in display code. Both keys differ from
the canonical register names, so `qvantum_client/mqtt/inventory.py` maps
`heating_energy` → `heatingenergy` and `heatpump_status` → `hp_status`. An
older image without them simply does not list the items, and an unknown item is
passed through unchanged.

**Still outside the feed:** there is no flow and no heating-power item —
`heatingpower` stays a counter rate derived from `heatingenergy`, so the
heating-energy question (the counter reads below the compressor's own input) is
untouched. The feed does repeat `compressor_power` (input 94, validated against
a whole-house meter at a 0.95 ratio over 135 defrosts) and, of the energy
counters, `compressor_energy` and `additional_energy` (the older `_kwh` names).
The working assumption remains that everything the Modbus transport reads is
expected to appear in the feed: `get_telemetry_inventory` has to be checked
against the Modbus map rather than assumed, and `inventory.py` is where an item
name becomes the key the coordinator reads.

### Availability and the pull read

Two parts of the contract beside the telemetry selection:

- **`availability`** — the display now publishes its own liveness as a document
  (`{"status": "online"}`, `{"status": "offline", "client_initiated_disconnect":
  <bool>}`), with `Availability publish failed` and `Offline availability publish
  was not acknowledged before stopping MQTT` in its log. The
  `client_initiated_disconnect` flag is `true` for a deliberate shutdown and
  `false` for a last will — the split the display makes, and the reason this
  client never publishes availability itself.
  The key `mqtt_client_connected` persists the state across reboots.
- **`get_telemetry`** — a second, on-demand telemetry command beside
  `get_telemetry_inventory`, taking `{"items": "default" | "all" | [keys]}`. It
  is a **pull beside the push**, not a replacement: the interval publish is still
  the transport, and this is for the first value without waiting out `frequency`,
  for items outside the published selection, and for a re-sync after a reconnect.
  Each call is a command round-trip and the response queue is bounded
  (`Command response queue is full`). `QvantumMqttClient.get_telemetry()` wraps
  it and validates the selection the way the firmware does.

Still blocked: QT (Qvantum's own) configuration cannot be read or written
through the third-party MQTT API, advanced settings need `AL30`/`AL20` with a
service-access token, and some commands require `developer_mode`.
