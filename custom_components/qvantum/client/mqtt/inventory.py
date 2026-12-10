"""The display's MQTT telemetry catalogue (POC).

The display's MQTT API has a **telemetry** section beside ``connection``: a
publisher with an item list and a frequency (minimum 5 s), and a
``get_telemetry_inventory`` call that returns the catalogue. The config document
is ``connection``, ``telemetry`` and ``events`` — commands are served whenever
the broker is configured, not through a section of their own — and a
``get_telemetry`` command reads a selection on demand. The item names below are
that catalogue's — taken from Qvantum's own naming, not invented here.

Two consequences for this transport, and both are why the map exists:

- the feed is a **list of named items**, not the full snapshot the POC's own
  ``state`` topic carries, so an item has to be mapped to the canonical key the
  rest of the integration reads;
- several item names are **not** the canonical ones: the feed says
  ``compressor_energy`` where the register is ``compressorenergy``, and
  ``additional_energy`` where it is ``additionalenergy``.

The display renamed its item keys without a compatibility alias — the QG keys lost
``_temperature``/``_rps``, the relays and valve lost ``_relay``/``_position``,
and ``fan_control_voltage`` became ``fan_speed`` (relative %, not volts). Both
generations are listed, because a display in the field may run either.

Items whose key is already the canonical name map to themselves. Anything the
map does not know is passed through unchanged, so a firmware that adds an item
does not require a client release to read it. Two items are deliberately left
unmapped: ``display_firmware_version`` (a *string*, and a device-metadata field
the maintenance coordinator owns rather than a reading) and ``uptime`` (a
display counter with no register behind it). Older images call them
``display_fw_version`` and ``uptime_us``. Both arrive only if the selection asks
for them; neither has an entity, and neither should become one.

The pump keys had a catalogue bug: older images advertise ``gp1`` for **both**
``gp1_speed`` and ``gp2_speed``, so a consumer keyed on names cannot tell them
apart. The current feed carries a distinct ``gp2``; the map handles both —
``gp1`` → ``gp1_speed`` and ``gp2`` → ``gp2_speed``. On an older image GP2 still
arrives as ``gp1`` and cannot be distinguished.
"""

from __future__ import annotations

#: Telemetry item -> canonical metric key. Only names whose spelling differs are
#: here; the plain register names (``bt1``, ``bt11``, ``heatingenergy``, …) are
#: the same in both vocabularies and therefore absent by design.
TELEMETRY_ITEM_KEYS: dict[str, str] = {
    # Energy counters: current names first, the *_kwh spelling older images use.
    "compressor_energy": "compressorenergy",
    "compressor_energy_kwh": "compressorenergy",
    "additional_energy": "additionalenergy",
    "additional_energy_kwh": "additionalenergy",
    "calculated_heating_supply_temperature": "cal_heat_temp",
    # Heater relays and the mixing valve: current names, then the older ones.
    "heater_l1": "picpin_relay_heat_l1",
    "heater_l2": "picpin_relay_heat_l2",
    "heater_l3": "picpin_relay_heat_l3",
    "heater_relay_l1": "picpin_relay_heat_l1",
    "heater_relay_l2": "picpin_relay_heat_l2",
    "heater_relay_l3": "picpin_relay_heat_l3",
    "qm10": "picpin_relay_qm10",
    "qm10_relay": "picpin_relay_qm10",
    "qn8": "qn8position",
    "qn8_position": "qn8position",
    # Degree minutes: the register map's canonical key for input 34, which the
    # firmware's telemetry calls ``dm``.
    "dm": "degree_minute",
    # Older images carry ``gp1`` for both pumps; the current feed has ``gp2``.
    "gp1": "gp1_speed",
    "gp2": "gp2_speed",
}

#: Per-compressor-unit items (QG only) map to the register names the same way.
for _unit in ("qg1", "qg2"):
    TELEMETRY_ITEM_KEYS.update(
        {
            f"{_unit}_bp1": f"{_unit}_bp1_pressure",
            f"{_unit}_bp2": f"{_unit}_bp2_pressure",
            f"{_unit}_bp1_temperature": f"{_unit}_bp1_pressure",
            f"{_unit}_bp2_temperature": f"{_unit}_bp2_pressure",
            f"{_unit}_bt10": f"{_unit}_bt10",
            f"{_unit}_bt13": f"{_unit}_bt13",
            f"{_unit}_bt14": f"{_unit}_bt14",
            f"{_unit}_bt15": f"{_unit}_bt15",
            f"{_unit}_bt20": f"{_unit}_bt20",
            f"{_unit}_bt23": f"{_unit}_bt23",
            f"{_unit}_gp4_pwm": f"{_unit}_gp4_pwm",
            f"{_unit}_compressor_speed": f"{_unit}_compressor_rpm",
            f"{_unit}_compressor_speed_rps": f"{_unit}_compressor_rpm",
        }
    )


def canonical_key(item: str) -> str:
    """Return the canonical metric key for a telemetry item name."""
    return TELEMETRY_ITEM_KEYS.get(item, item)
