"""Constants for the Qvantum Heat Pump Integration."""

from enum import IntEnum
from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

from qvantum_client.constants import (
    BASE_SYSTEM_POWER_W as BASE_SYSTEM_POWER_W,
    DHW_MODE_ECO as DHW_MODE_ECO,
    DHW_MODE_EXTRA as DHW_MODE_EXTRA,
    DHW_MODE_NORMAL as DHW_MODE_NORMAL,
    DHW_MODE_SMART as DHW_MODE_SMART,
    FAN_SPEED_STATE_EXTRA as FAN_SPEED_STATE_EXTRA,
    FAN_SPEED_STATE_NORMAL as FAN_SPEED_STATE_NORMAL,
    FAN_SPEED_STATE_OFF as FAN_SPEED_STATE_OFF,
    FAN_SPEED_VALUE_EXTRA as FAN_SPEED_VALUE_EXTRA,
    FAN_SPEED_VALUE_NORMAL as FAN_SPEED_VALUE_NORMAL,
    FAN_SPEED_VALUE_OFF as FAN_SPEED_VALUE_OFF,
    HEATING_CURVE_HTTP_KEYS as HEATING_CURVE_HTTP_KEYS,
    RELAY_HEAT_L1_POWER_W as RELAY_HEAT_L1_POWER_W,
    RELAY_HEAT_L2_POWER_W as RELAY_HEAT_L2_POWER_W,
    RELAY_HEAT_L3_POWER_W as RELAY_HEAT_L3_POWER_W,
    RELAY_STAGE_POWER_MAP as RELAY_STAGE_POWER_MAP,
    SETTING_UPDATE_APPLIED as SETTING_UPDATE_APPLIED,
    TAP_WATER_CAPACITY_MAPPINGS as TAP_WATER_CAPACITY_MAPPINGS,
    TAP_WATER_CAPACITY_START_STOP as TAP_WATER_CAPACITY_START_STOP,
)

DOMAIN = "qvantum"

# Device automation: ventilation filter is "soon due" when hours remaining
# fall below this threshold (see device_trigger / device_condition).
FILTER_SOON_DUE_HOURS = 48
# Filter calendar (Modbus only): the "replacement due" event covers this many
# whole days, and a jump up in the remaining hours larger than the reset
# threshold means a new filter was fitted and the due event must be re-anchored.
FILTER_CALENDAR_EVENT_DAYS = 1
FILTER_CALENDAR_RESET_JUMP_HOURS = 1.0
DEFAULT_SCAN_INTERVAL = 120
MIN_SCAN_INTERVAL = 60
# Modbus poll interval. Default matches the previous hard cap.
DEFAULT_MODBUS_SCAN_INTERVAL = 15
MIN_MODBUS_SCAN_INTERVAL = 5

# Heat pump status values (hp_status metric)
HP_STATUS_IDLE = 0
HP_STATUS_DEFROSTING = 1
HP_STATUS_HOT_WATER = 2
HP_STATUS_HEATING = 3
HP_STATUS_COOLING = 4

# Cloud/HTTP `sensor_mode` setting names (same meanings as SensorMode).
SENSOR_MODE_HTTP_BT2 = "bt2"
SENSOR_MODE_HTTP_EXT_ROOM_SENSOR = "ext_room_sensor"


class HeatingCurveType(IntEnum):
    """Heating curve source. Holding 22 / cloud ``curve_type_heating``."""

    AUTO = 0
    USER_DEFINED = 1


class SensorMode(IntEnum):
    """Indoor sensor source. Modbus holding 9 (`use_operation_sensor`)."""

    DISABLED = 0
    BT2 = 1
    BT3 = 2
    AUX = 3
    EXTERNAL = 4

    @classmethod
    def allows_target_temperature(cls, value: object) -> bool:
        """True when indoor setpoint is used (BT2 or external room sensor).

        Cloud/HTTP reports string names; Modbus reports the integer register value.
        Reject bool explicitly: ``True == 1`` / ``False == 0`` would otherwise match.
        """
        if isinstance(value, bool):
            return False
        if isinstance(value, str):
            return value in (
                SENSOR_MODE_HTTP_BT2,
                SENSOR_MODE_HTTP_EXT_ROOM_SENSOR,
            )
        if isinstance(value, int):
            return value in (cls.BT2, cls.EXTERNAL)
        return False

    @classmethod
    def current_temperature_keys(cls, value: object) -> tuple[str, ...]:
        """Coordinator value keys for climate current temperature.

        BT2 uses ``bt2``. External room sensor uses the Modbus holding
        ``room_temp_external`` or the HTTP metric ``room_temp_ext``.
        Missing ``sensor_mode`` falls back to BT2. Other modes have no indoor reading.
        """
        if isinstance(value, bool):
            return ()
        if value is None or value in (cls.BT2, SENSOR_MODE_HTTP_BT2):
            return ("bt2",)
        if value in (cls.EXTERNAL, SENSOR_MODE_HTTP_EXT_ROOM_SENSOR):
            return ("room_temp_external", "room_temp_ext")
        return ()


VERSION = "2026.12.19"
CONFIG_VERSION = 7
# Shared Modbus units (`async_get_unit`) shipped in Home Assistant 2026.9.
MIN_HA_VERSION = "2026.9.0"

# Modbus TCP configuration
CONF_MODBUS_TCP = "modbus_tcp"
CONF_MODBUS_WRITE = "modbus_write"
CONF_MODBUS_HOST = "modbus_host"
CONF_MODBUS_PORT = "modbus_port"
CONF_MODBUS_UNIT_ID = "modbus_unit_id"
CONF_MODBUS_SCAN_INTERVAL = "modbus_scan_interval"

# Transport vocabulary, so platform code can ask "is this the cloud" instead of
# reading `modbus_enabled` as "not cloud" — two different questions that one flag
# cannot answer once a third transport exists. An entry without
# `CONF_TRANSPORT` keeps working: the resolver falls back to `CONF_MODBUS_TCP`,
# which is all that existed before.
CONF_TRANSPORT = "transport"
TRANSPORT_CLOUD = "cloud"
TRANSPORT_MODBUS = "modbus"
# HA sensor the integration feeds to holding 14 (room_temp_external) every
# poll while Modbus writing is enabled. Realizes the app's "ext modbus" sensor
# mode: the pump drops the mode and raises alarm 8 when the fed value is older
# than ~5 minutes.
CONF_EXTERNAL_ROOM_TEMP_ENTITY = "external_room_temp_entity"
#: Per-sensor user calibration in kelvin, ``{entity_id: offset}``; positive
#: means the sensor over-reads and its value is used as ``raw − offset``.
CONF_ROOM_SENSOR_OFFSETS = "room_sensor_offsets"
CONF_TELEMETRY = "telemetry"
# Options-dialog field names for the optional curve terms. They are *not*
# persisted in the options payload: the curve coordinator owns the flags in its
# own store, so the dialog reads them from there and writes back through
# ``async_set_terms`` — one source of truth, and the service keeps working.
CONF_CURVE_SOLAR = "curve_solar_term"
CONF_CURVE_COP = "curve_cop_feedback_term"
CONF_CURVE_PRECHARGE = "curve_precharge_term"
CONF_CURVE_ROOM_INTEGRAL = "curve_room_integral_term"
CONF_CURVE_WIND = "curve_wind_term"
CONF_CURVE_LOAD = "curve_load_term"
CONF_CURVE_INTERNAL_GAIN = "curve_internal_gain_term"

#: Stable codes for the curve's revert counter. The log keeps the human sentence
#: (which write failed, which knot did not stick); the pool needs a fixed set it
#: can count, because "why does this installation keep reverting" has a different
#: answer per code: a transport failure, a pump that rejects the write, a table we
#: computed wrong and a user switching control off lead to different fixes. A code
#: is only ever added here, never renamed: the pool groups by it.
REVERT_REASONS: tuple[str, ...] = (
    "switched_off",
    "write_failed",
    "write_not_applied",
    "points_unverified",
    "point_not_stuck",
    "writes_disabled",
    "no_device_id",
    "table_invalid",
    "pump_left_user_defined",
    "other",
)
# EMA time constant (seconds) for the fed value: smooths sensor noise while
# still following the room temperature within minutes.
EXTERNAL_ROOM_TEMP_EMA_TAU = 300.0
# Upper bound (seconds) for the feed cadence. The pump treats the external
# sensor as unavailable when the value is older than ~5 minutes, so the feed
# must never be slower than this even if the poll interval is set slower.
EXTERNAL_ROOM_TEMP_MAX_FEED_INTERVAL = 240.0
DEFAULT_MODBUS_HOST = "Qvantum-HP"
DEFAULT_MODBUS_PORT = 502
DEFAULT_MODBUS_UNIT_ID = 1
# Bound cloud lookups so a down HTTP API cannot stall Modbus startup.
HTTP_CLOUD_LOOKUP_TIMEOUT = 15
# Display firmware (input registers 191-193) only changes on a display update,
# so the Modbus identity island is re-probed at most this often.
MODBUS_SW_VERSION_REFRESH_INTERVAL = 3600

# Metrics available in both HTTP and Modbus modes
#: The picpin relay status bits, in register order. Both the poll's metric list
#: and the binary sensors read this, so a relay added to one is never missing
#: from the other.
PICPIN_RELAY_KEYS: tuple[str, ...] = (
    "picpin_relay_heat_l1",
    "picpin_relay_heat_l2",
    "picpin_relay_heat_l3",
    "picpin_relay_gp10",
    "picpin_relay_qm10",
    "picpin_relay_qn8_1",
    "picpin_relay_qn8_2",
    "picpin_relay_gp3",
    "picpin_relay_ha12",
)

DEFAULT_ENABLED_METRICS = [
    "bf1_l_min",
    "bt1",
    "bt10",
    "bt11",
    "bt13",
    "bt14",
    "bt15",
    "bt2",
    "bt20",
    "bt21",
    "bt22",
    "bt23",
    "bt30",
    "bt31",
    "bt33",
    "bt34",
    "ventilation_filter_time_left",
    "compressor_run_time",
    "compressor_starts",
    "ventilation_fan_run_time",
    "cal_heat_temp",
    "compressormeasuredspeed",
    "fanrpm",
    "gp1_speed",
    "gp2_speed",
    "hp_status",
    *PICPIN_RELAY_KEYS,
    "qn8position",
    "compressorenergy",
    "additionalenergy",
    "heatingenergy",
    "dhwenergy",
    "powertotal",
]

# Additional metrics only available via Modbus input registers (not the HTTP API)
DEFAULT_ENABLED_MODBUS_ONLY_METRICS = [
    # Derived from the heatingenergy delta on both transports; listed here
    # because the cloud API does not return it, not because it is uncomputed.
    # The load term still needs the instantaneous figure, which only a fast
    # poll gives, and the load term is Modbus-only.
    "heatingpower",
    "dhwpower",  # Derived from bf1_l_min/bt33/bt34; only computed in Modbus mode
    "tap_water_cap",  # Derived from bt30/bt33/bf1_l_min; only computed in Modbus mode
    "tap_water_minutes",  # Minutes of hot water remaining; companion to tap_water_cap
    "smart_dhw_control_status",
    "compressor_state",
    # Input 3, 36, 37 and 38 sit inside the 0-104 block the client already
    # reads (max_gap 16), so they cost no extra Modbus traffic. curve_offset_total
    # is the pump's own sum of the curve terms and cross-checks what the
    # adaptive curve infers from cal_heat_temp.
    "room_temp_filtered",
    "cooling_supply_temp_calc",
    "curve_offset_total",
    "cooling_offset_total",
    # Input 173/174 as a char[4]: the bidding zone the pump price-optimises
    # against ("se3"). The only local source — the cloud key of the same name
    # is HTTP-only. Input 165, which the register guide labels "Electricity
    # price region", read 0 with both SE3 and SE4.
    "price_region",
    # Input 166 ("Energy Prices Available"): whether the pump holds a
    # SmartControl price list. It must be in this list, not only in
    # ``MODBUS_ONLY_BINARY_SENSORS``, because these lists are also the **fetch
    # universe**: `build_metrics_payload` drops every key that is not in the
    # metrics the coordinator asks for, and the binary-sensor platform skips an
    # enabled-by-default key that is absent from the payload. Without this line
    # the two rules close a loop with nothing in the log — not fetched, so not in
    # the payload, so no entity, so not in the registry, so not fetched. Measured
    # 2026-11-27 in 2026.11.14: the sensor never appeared, on a pump that answers
    # the 150-175 block (its neighbour, Smart DHW Control Status at 162, did).
    "energy_prices_available",
    "picpin_relay_pump",
    "freeze_protection_active",
    "compressor_blocked",
    "wifi_connected",
    "cloud_connected",
    "vacation_mode",
    "active_alarms",
    "alarm_1_code",
    "alarm_2_code",
    "alarm_3_code",
    "alarm_4_code",
    "alarm_5_code",
    # Per-compressor-unit values (QG models, input registers 119-148).
    # Only a pump that answers the optional block publishes them.
    "ep10_bt10",
    "ep10_bt13",
    "ep10_bt14",
    "ep10_bt15",
    "ep10_bt20",
    "ep10_bt23",
    "ep10_bp1_pressure",
    "ep10_bp2_pressure",
    "ep10_compressor_rpm",
    "ep11_bt10",
    "ep11_bt13",
    "ep11_bt14",
    "ep11_bt15",
    "ep11_bt20",
    "ep11_bt23",
    "ep11_bp1_pressure",
    "ep11_bp2_pressure",
    "ep11_compressor_rpm",
    "ep10_brine_pump",
    "ep11_brine_pump",
]

# Holding register keys that should be exposed as sensor entities in Modbus mode
DEFAULT_ENABLED_MODBUS_HOLDING_METRICS = [
    "start_cooling_temp",
]

# Additional metrics only available via the HTTP API (not Modbus input registers)
DEFAULT_ENABLED_HTTP_ONLY_METRICS = [
    "bp1_pressure",
    "bp1_temp",
    "bp2_pressure",
    "bp2_temp",
    "fan0_10v",
    # Epoch timestamp for when extra hot water ends; powers QvantumTimerEntity
    "tap_stop",
    # The cloud external room temperature. Enabled by default because the
    # building heat loss and the solar fit resolve the indoor sensor from it
    # once the pump runs an external room sensor, and a disabled entity
    # records no statistics. The API only returns the metric when such a
    # sensor exists, so BT2 installs get no entity from it.
    "room_temp_ext",
]

DEFAULT_ENABLED_MODBUS_METRICS = (
    DEFAULT_ENABLED_METRICS
    + DEFAULT_ENABLED_MODBUS_ONLY_METRICS
    + DEFAULT_ENABLED_MODBUS_HOLDING_METRICS
)
DEFAULT_ENABLED_HTTP_METRICS = (
    DEFAULT_ENABLED_METRICS + DEFAULT_ENABLED_HTTP_ONLY_METRICS
)

DEFAULT_DISABLED_HTTP_METRICS = [
    "calc_suppy_cpr",  # Note: Typo is in the original data
    "btx",
    "bt12",
    "bt4",
    "cooling_enabled",
    "dhw_outl_temp_15",
    "dhw_outl_temp_5",
    "dhw_outl_temp_max",
    "dhw_prioritytime",
    "guide_des_temp",
    "guide_he",
    "op_man_cooling",
    "op_mode_sensor",
    "price_region",
    # ``room_temp_ext`` is deliberately absent: the statistics-based figures
    # (building heat loss, solar fit) resolve the indoor sensor from it once
    # the pump runs an external room sensor, and a disabled entity records no
    # statistics. The API only returns it when such a sensor exists, so
    # enabling it by default adds no entity for BT2 installs.
    "dhwdemand",
    "heatingdemand",
    "coolingdemand",
    # ``heatingpower`` is deliberately absent: it is derived on both transports
    # now, because the efficiency coordinator's heat-loss and thermal fits read
    # its hourly means and they are transport-agnostic. A disabled entity
    # records no statistics, so leaving it here silenced every envelope figure
    # on a cloud installation — measured: heat loss, time constant, mass and
    # standing loss all null with ``building_fit_rows: 0`` while the power
    # series was the only one missing.
    "dhwpower",
    "heatingreleased",
    "coolingreleased",
    "compressorreleased",
    "additionreleased",
    "dhw_prioritytimeleft",
    "heating_prioritytimeleft",
    "switch_state",
    "filtered60sec_outdoortemp",
    "max_freq_env",
    "dhw_set",
    "bp1_temp_20min_filter",
    "max_bp2_env",
    "inputcurrent1",
    "inputcurrent2",
    "inputcurrent3",
    "picpin_mask",
    "tap_water_cap",
    # Binary sensors the cloud `/values` payload may not answer: the Modbus
    # inputs exist (40/67/71/87/168/169) and are fetched there, but the curated
    # cloud list is unverified for these names. Disabled by default so the
    # entity exists as an opt-in registry entry instead of sitting in the
    # fetch-universe loop (not fetched -> no entity -> never fetched).
    # `time_to_defrost` is the exception since the fan regulation: it is also
    # in REQUIRED_METRICS (requested on cloud too). Measured on the dev QE-6
    # cloud entry 2026-12-30: `/values` answers bt14, bt15, fan_speed_2,
    # fanrpm, hp_status and fanspeedselector (raw int 1) but NOT
    # time_to_defrost — the fan gate and tick therefore fall back to
    # hp_status == 1 (defrosting), which is measured to track the flag.
    "unit_state",
    "time_to_defrost",
    "compressor_blocked",
    "freeze_protection_active",
    "wifi_connected",
    "cloud_connected",
]

DEFAULT_DISABLED_MODBUS_METRICS = [
    "bf1_rpm",
    "bt12",
    "bt4",
    "dhwdemand",
    "heatingdemand",
    "coolingdemand",
    "additiondemand",
    "additiondhwdemand",
    "dhw_prioritytimeleft",
    "heating_prioritytimeleft",
    "cooling_prioritytimeleft",
    "degree_minute",
    "time_to_defrost",  # binary flag: the pump requests a defrost (not a countdown, not "defrosting now")
    "heatingreleased",
    "coolingreleased",
    "compressorreleased",
    "additionreleased",
    "unit_state",
    "compressor_blocked_sec",
    # No Modbus input register carries it (it is a cloud/settings flag).
    "cooling_enabled",
]

# Metrics that must always be fetched regardless of entity enablement (HTTP and Modbus).
# HA *controls* (number/select/switch/fan/climate writes) that live on HTTP /values
# must be listed here so they exist in coordinator data on first setup; otherwise
# platforms skip creating the entity. tap_water_start/stop are settings (HTTP
# settings API / Modbus holdings), not /values — requesting them as HTTP metrics
# logs "Metric X not found in response data".
REQUIRED_METRICS = [
    "bt2",  # Required by climate when sensor_mode is BT2
    # Required by climate when sensor_mode is external (HTTP), and enabled by
    # default so the recorder has the series the building metrics read (see
    # DEFAULT_DISABLED_HTTP_METRICS).
    "room_temp_ext",
    "man_mode",  # Required by switch component
    "op_man_addition",  # Required by switch component
    "op_man_dhw",  # Required by switch component
    "op_mode",  # Required by switch components for availability checks
    "smart_sh_mode",  # Required by select component
    "smart_dhw_mode",  # Required by select component
    "use_adaptive",  # Required by select component and switch components
    "room_comp_factor",  # Required by number component
    "fan_normal",  # Required by number component
    "fan_speed_2",  # Required by number component
    "stop_heating",  # Required by number component
    "enable_sc_dhw",
    "enable_sc_sh",
    "compressorenergy",
    "additionalenergy",
    "heatingenergy",
    "dhwenergy",
    "powertotal",
    "fanspeedselector",
    "curve_type_heating",
    # Required by the instantaneous COP's mode attribution. The immersion
    # heater can charge the DHW tank while the compressor is stopped (the pump
    # then reports Idle) or while it heats the house (Heating), so hp_status
    # alone books that energy as heating input. All three flags are also binary
    # sensors that can be disabled, and a disabled entity is not fetched.
    "dhwdemand",
    "additiondemand",
    # The element's own DHW flag: measured 2026-10-21, the demand flags read at
    # the moment the coarse energy counters step have almost always cleared, so
    # this is what attributes element energy to the tank instead of losing it.
    "additiondhwdemand",
    # Required by the adaptive fan regulation's defrost gate on both
    # transports: the binary sensor itself is disabled by default, so
    # without this the flag never reaches the payload and a cloud entry's
    # gate would be blind (the gate also requires the flag to be answered
    # before it creates the fan entities at all).
    "time_to_defrost",
    # The adaptive fan regulation's signals: required so disabling the BT15
    # or BT14 sensor entity cannot blind the regulation with the fan left at
    # an adapted speed (the coordinator restores the base on a missing BT15,
    # and BT14 is the house-side half of the extraction index
    # flow × (BT14 − BT15) the effect gate reads).
    "bt15",
    "bt14",
    *HEATING_CURVE_HTTP_KEYS.values(),
]

# Modbus-only intermediate metrics required to compute derived values (e.g. energy totals
# like compressorenergy, and powertotal). These are NOT available via the HTTP API and must
# only be included in the fetch list when Modbus is enabled to avoid noisy "missing metric"
# warnings and a larger HTTP query string.
REQUIRED_MODBUS_METRICS = [
    "compressor_power",  # Used to compute powertotal
    "smart_dhw_control_status",
    "compressor_mwh",
    "compressor_kwh",
    "additional_mwh",
    "additional_kwh",
    "heating_mwh",
    "heating_kwh",
    "cooling_mwh",
    "cooling_kwh",
    "dhw_mwh",
    "dhw_kwh",
    # Required by tap_water_cap derived metric calculation in Modbus mode
    "bt30",  # Tank temperature
    "bt33",  # Cold water inlet temperature
    "bf1_l_min",  # DHW flow rate
    # Required by dhwpower (instantaneous draw power = bf1 · (bt34 − bt33)) and
    # by the DHW heat-meter window. bf1/bt33 are above; a user who disables the
    # bt34 entity would otherwise silently take both figures with it.
    "bt34",  # Hot water outlet temperature
    # Required by the custom heating curve coordinator in Modbus mode.
    # bt2 is already in REQUIRED_METRICS, and indoor_temperature_target comes
    # from the holding-register settings that are always read.
    "hp_status",
    "bt1",
    # Required by the always-created filter calendar; the diagnostic sensor
    # that also exposes this metric can be disabled independently.
    "ventilation_filter_time_left",
    # "BT2 Detected" (input 86): the curve's fallback must see it even though
    # no entity exposes it, because the payload is filtered by the enabled
    # metrics and an unread bit silently turns a missing probe into a -30 C
    # room temperature.
    "bt2_detected",
]

# Sensor type classification (substring match in _get_sensor_type).
# Energy Dashboard one-click: ENERGY_METRICS ("energy") → ENERGY + TOTAL_INCREASING + kWh
# (compressorenergy, heatingenergy, dhwenergy, additionalenergy, totalenergy, coolingenergy).
# POWER_METRICS are instantaneous power in WATTS (not kW): powertotal, heatingpower, dhwpower.
TEMPERATURE_METRICS = [
    "temp",
    "bt",
    "tap_water_start",
    "tap_water_stop",
]
ENERGY_METRICS = ["energy"]
POWER_METRICS = ["powertotal", "heatingpower", "dhwpower"]
CURRENT_METRICS = ["current"]
PRESSURE_METRICS = ["pressure"]

# Firmware component keys
FIRMWARE_KEYS = ["display_fw_version", "cc_fw_version", "inv_fw_version"]

# Compressor state values
DHW_COMPRESSOR_STATE_HOT_WATER = (
    8  # compressor_state value indicating active DHW heating
)

# DHW Normal start/stop (holdings 56/57), °C. Start must stay below stop.
TAP_WATER_TEMP_MIN = 50
TAP_WATER_TEMP_MAX = 80
TAP_WATER_TEMP_STEP = 1


def ensure_tap_water_start_below_stop(start: object, stop: object) -> None:
    """Reject writes that would make DHW start >= stop."""
    if start is None or stop is None:
        return
    try:
        start_int = int(start)
        stop_int = int(stop)
    except (TypeError, ValueError):
        return
    if start_int >= stop_int:
        raise HomeAssistantError(
            f"DHW start temperature ({start_int} °C) must be below stop ({stop_int} °C)"
        )


def nearest_tap_water_capacity_level(stop: object) -> int | None:
    """Return the capacity level whose stop temperature is closest to ``stop``.

    Only used to describe an unmapped pair (the repair issue's hint); it is
    never presented as the entity's state. ``None`` when ``stop`` is missing or
    not a number, so a caller does not have to convert first.
    """
    if isinstance(stop, bool) or not isinstance(stop, (int, float)):
        return None
    nearest_pair = min(TAP_WATER_CAPACITY_MAPPINGS, key=lambda pair: abs(pair[1] - stop))
    return TAP_WATER_CAPACITY_MAPPINGS[nearest_pair]


# DHW capacity calculation defaults
DHW_SHOWER_TEMP_C = 38.0  # Target shower temperature (°C) — +2°C from Qvantum app
DHW_TANK_VOLUME_L = 175  # buffer tank of the floor-standing models (QE, QG, QG-C, QH-175)
# The DHW COP recovers production from the tank balance `bt30 · V · c`, so the
# volume is a linear factor on the result. The datasheet figure covers the
# floor-standing models but not every install: the wall-mounted QH100 of the QGM
# apartment unit is a smaller store whose volume Qvantum does not publish (135-145
# L tap volume against 235 L for the 175 L units), and `bt30` reads the top of a
# stratified tank, so how much energy one kelvin represents depends on how the
# charge mixes it. Measured on a QE-6 (2026-10-21), an element-only charge gave
# 1.60 kWh over 7.7 K => 179 L, i.e. the nameplate holds there; an earlier
# assumption that the top reading over-counts by a wide margin (123 L) was not
# borne out. The volume is therefore identified from element-only charges
# instead of assumed.
DHW_TANK_LITERS_MIN = 50.0  # Reject an identification outside a plausible tank
DHW_TANK_LITERS_MAX = 500.0
DHW_TANK_LITERS_ALPHA = 0.25  # EMA weight of a new identification
DHW_TANK_ID_MIN_KWH = 1.5  # Stored energy one identification must measure
DHW_TANK_ID_MIN_RISE_C = 3.0  # Tank rise one identification must measure
DHW_CHARGE_MAX_SECONDS = 3 * 3600  # Longer than any charge; restart the baseline
DHW_DEFAULT_FLOW_LPM = 7.0  # Default shower flow rate when no recent observation (L/min)
DHW_FLOW_SNAPSHOT_THRESHOLD_LPM = 0.1  # Minimum flow used to sample cold/flow values for tap_water_cap
DHW_MIN_SHOWER_FLOW_LPM = (
    3.0  # Minimum flow threshold used to open/continue shower sessions and to qualify completed sessions for EMA learning
)
DHW_TANK_LOW_SHOWERS = (
    2.0  # Remaining showers below which the tank-low device trigger/condition fires
)
DHW_DEFAULT_COLD_TEMP_C = (
    8.0  # Default cold water temperature when no recent observation (°C)
)
DHW_OUTLET_TEMP_THRESHOLD_DELTA_C = (
    5.0  # Minimum warm-water temperature rise above cold inlet before using outlet temp
)
DHW_MIN_TEMPERATURE_DELTA_C = 5.0  # Minimum spread between tank and cold water before a tap-water capacity estimate is valid
DHW_CAP_HYSTERESIS_C = 0.3
DHW_ROLLING_BUFFER_WINDOW_SEC = (
    60.0  # Rolling buffer window for cold/flow readings during active flow
)
DHW_MIN_SHOWER_DURATION_MIN = 1.0  # Minimum event duration to count as a shower
DHW_SHOWER_DURATION_MIN = 6.0  # Duration of one shower in minutes
DHW_SESSION_GAP_SEC = (
    90.0  # Max pause between flow bursts to still treat as one shower session (90 s)
)
DHW_SHOWER_TEMP_STABLE_MAX_OFFSET_SEC = (
    180  # Maximum seconds since shower onset for the temperature-stability check (s)
)
DHW_SHOWER_TEMP_STABLE_MIN_OFFSET_SEC = (
    60  # Minimum seconds since shower onset for the temperature-stability check (s)
)
# Backward-compatible alias for existing references; prefer DHW_SHOWER_TEMP_STABLE_MAX_OFFSET_SEC.
DHW_SHOWER_TEMP_STABLE_WINDOW_SEC = DHW_SHOWER_TEMP_STABLE_MAX_OFFSET_SEC
DHW_MAX_SHOWER_HISTORY_SIZE = (
    10  # Maximum number of completed shower events retained in history
)
DHW_EMA_ALPHA = (
    0.3  # EMA smoothing factor for tap_water_cap (0=no change, 1=no smoothing)
)

# Binary sensor names
BINARY_SENSOR_NAMES = [
    "cooling_enabled",
    *PICPIN_RELAY_KEYS,
    "dhwdemand",
    "heatingdemand",
    "coolingdemand",
    "additiondemand",
    "additiondhwdemand",
    "time_to_defrost",  # binary flag: the pump requests a defrost (not a countdown, not "defrosting now")
    "heatingreleased",
    "coolingreleased",
    "compressorreleased",
    "additionreleased",
    "unit_state",
    "freeze_protection_active",
    "compressor_blocked",
    "wifi_connected",
    "cloud_connected",
]

# Read-only on Modbus (input 170). HTTP keeps the writable vacation_mode switch.
# picpin_relay_pump is bit 8 of input 33; HTTP has no equivalent metric.
MODBUS_ONLY_BINARY_SENSORS = [
    "vacation_mode",
    # Input 166: the pump holds a SmartControl price list.
    "energy_prices_available",
    "picpin_relay_pump",
    "alarm_active",
    "ep10_brine_pump",
    "ep11_brine_pump",
]

# Sensor filtering: substring patterns vs exact binary-sensor metric names.
EXCLUDED_METRIC_PATTERNS = [
    "op_man_",
    "enable",
    "smart_sh_mode",
    "smart_dhw_mode",
    "picpin_",
    "use_",
]
EXCLUDED_METRIC_NAMES = frozenset(BINARY_SENSOR_NAMES + MODBUS_ONLY_BINARY_SENSORS)


def default_metric_creates_entity(metric: str) -> bool:
    """Return True if a default-enabled metric can appear in the entity registry.

    Numeric sensors skip EXCLUDED_METRIC_PATTERNS. Binary sensors are created
    anyway and are listed in EXCLUDED_METRIC_NAMES.
    """
    if metric in EXCLUDED_METRIC_NAMES:
        return True
    return not any(pattern in metric for pattern in EXCLUDED_METRIC_PATTERNS)


def modbus_link_settings(config_entry: ConfigEntry) -> tuple[bool, str, int, int]:
    """Return (enabled, host, port, unit_id) from entry options/data."""
    enabled = bool(
        config_entry.options.get(
            CONF_MODBUS_TCP,
            config_entry.data.get(CONF_MODBUS_TCP, False),
        )
    )
    host = str(
        config_entry.options.get(
            CONF_MODBUS_HOST,
            config_entry.data.get(CONF_MODBUS_HOST, DEFAULT_MODBUS_HOST),
        )
    )
    port = int(
        config_entry.options.get(
            CONF_MODBUS_PORT,
            config_entry.data.get(CONF_MODBUS_PORT, DEFAULT_MODBUS_PORT),
        )
    )
    unit_id = int(
        config_entry.options.get(
            CONF_MODBUS_UNIT_ID,
            config_entry.data.get(CONF_MODBUS_UNIT_ID, DEFAULT_MODBUS_UNIT_ID),
        )
    )
    return enabled, host, port, unit_id
