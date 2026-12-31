"""Interfaces with the Qvantum Heat Pump api sensors."""

import logging
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_utils
from qvantum_client.modbus.maps import HEATING_CURVE_OUTDOOR_TEMPS

from . import MyConfigEntry
from .alarm_codes import alarm_description
from .const import (
    CURRENT_METRICS,
    DEFAULT_DISABLED_HTTP_METRICS,
    DEFAULT_DISABLED_MODBUS_METRICS,
    DEFAULT_ENABLED_HTTP_METRICS,
    DEFAULT_ENABLED_MODBUS_METRICS,
    ENERGY_METRICS,
    EXCLUDED_METRIC_NAMES,
    EXCLUDED_METRIC_PATTERNS,
    POWER_METRICS,
    PRESSURE_METRICS,
    TEMPERATURE_METRICS,
)
from .coordinator import QvantumDataUpdateCoordinator, is_cloud, is_full_payload
from .curve_coordinator import (
    CURVE_ADVICE_DEAD_BAND_C,
    CURVE_ADVICE_MIN_HOURS,
    READY_WINDOW_DAYS,
    QvantumCurveCoordinator,
)
from .dhw_loss import REFERENCE_DELTA_K
from .efficiency import (
    COP_WINDOW_SECONDS,
    CopHeatingWindow,
    cop_heating_low_note,
    cop_ratio,
    heating_ratio_below_floor,
)
from .efficiency_coordinator import (
    CYCLING_WINDOW_DAYS,
    SCOP_WINDOW_DAYS,
    QvantumEfficiencyCoordinator,
)
from .entity import QvantumEntity, finalize_platform_setup, resolve_device_id
from .heating_curve import WIND_RELATIVE_PRIOR_PER_MS
from .maintenance_coordinator import QvantumMaintenanceCoordinator
from .plant_analytics import (
    HEATING_POWER_WINDOW_SECONDS,
    eu_label,
)
from .solar_gain import (
    DAILY_MIN_COLD_WIND_DAYS as _MIN_COLD_WIND_DAYS,
    DAILY_MIN_COLD_WIND_HOURS as _MIN_COLD_WIND_HOURS,
)

_LOGGER = logging.getLogger(__name__)

# Countdown / remaining-life and lifetime counters belong under Diagnostics.
_ALARM_CODE_SENSORS = frozenset(
    {f"alarm_{index}_code" for index in range(1, 6)}
)
# Supply-target offsets from the pump's own curve arithmetic (input 37/38).
# They are temperature *differences*, so the entity carries kelvin and no
# temperature device class.
_OFFSET_KELVIN_SENSORS = frozenset({"curve_offset_total", "cooling_offset_total"})

#: Metrics whose register holds the pump's supply ceiling while the feature is
#: idle, rather than a computed target. Input 36 read exactly
#: ``max_heating_supply`` (60.0 °C) with ``coolingdemand = 0``, ``coolingenergy``
#: 0 and the shunt closed, so a 60 °C "cooling supply" is the ceiling and not a
#: number. The gate is the ceiling, not the demand flag: a demand-keyed gate
#: would blank the value between compressor cycles all through the cooling
#: season, while the ceiling test only hides a reading that is provably not a
#: cooling target (they sit at 7-18 °C).
_COOLING_CEILING_SENSORS = frozenset({"cooling_supply_temp_calc"})

#: Metrics the pump stores in a casing the UI should not show. The bidding zone
#: is a read-only input register (173/174) that both transports return lowercase
#: ("se3", measured on Modbus and on the cloud /values payload) while the app and
#: the Nord Pool convention show "SE3". Nothing writes it back, so there is no
#: round-trip to keep in sync — and the uppercase happens here rather than in the
#: client, so coordinator.values and the support dump keep the register's own
#: spelling. A casing table in the translations would be a whitelist that quietly
#: falls back to lowercase for a zone nobody has measured yet.
_UPPERCASE_SENSORS = frozenset({"price_region"})

#: Machine-internal telemetry and settings read-backs belong under
#: Diagnostics. Primary temperatures (outdoor/indoor/tank/flow), the energy
#: counters, the tap-water comfort figures and the derived COP/efficiency
#: headlines stay in the main UI.
#: Electrical input attributed to charging the tank, and the element's share of
#: it. Derived on both transports from the counters the COP split already reads
#: (``calculations._split_electrical_input``), so they are created explicitly
#: rather than fetched — a derived key must never enter ``DEFAULT_ENABLED_*``.
#: Both names carry ``energy``, so ``_get_sensor_type`` gives them the kWh /
#: TOTAL_INCREASING energy class without another branch.
_DHW_CHARGE_KEYS = frozenset(
    {"dhw_charge_electrical_energy", "dhw_charge_element_energy"}
)
#: Defrosts completed, counted on the falling edge of the pump's flag (input 67).
#: Derived and created explicitly: the flag is a binary_sensor with no
#: long-term statistics, so this counter is the only durable record.
_DEFROST_COUNT_KEY = "defrost_count"

_DIAGNOSTIC_SENSORS = frozenset(
    {
        # Lifetime counters and countdowns
        "ventilation_filter_time_left",
        "compressor_blocked_sec",
        "compressor_run_time",
        "compressor_starts",
        "ventilation_fan_run_time",
        "active_alarms",
        *_ALARM_CODE_SENSORS,
        # Charging the tank is machine-internal accounting the pump has no meter
        # for; it explains a COP rather than reporting a comfort value.
        *_DHW_CHARGE_KEYS,
        # A lifetime cycle count, beside compressor_starts for the same reason.
        _DEFROST_COUNT_KEY,
        # Per-compressor-unit QG block (input 119-148): one refrigerant circuit
        # per unit, so these are machine-internal even though the legacy
        # averaged bt10/bt13/... are listed below for the same reason.
        *(
            f"ep{unit}_{name}"
            for unit in ("10", "11")
            for name in (
                "bt10",
                "bt13",
                "bt14",
                "bt15",
                "bt20",
                "bt23",
                "bp1_pressure",
                "bp2_pressure",
                "compressor_rpm",
            )
        ),
        # Refrigerant circuit, air side and pressures
        "bt4",
        "bt10",
        "bt13",
        "bt14",
        "bt15",
        "bt20",
        "bt21",
        "bt22",
        "bt23",
        "bt31",
        "btx",
        "bp1_pressure",
        "bp1_temp",
        "bp2_pressure",
        "bp2_temp",
        # Machine speeds, flows and valve position
        "bf1_l_min",
        "bf1_rpm",
        "fanrpm",
        "fan0_10v",
        "gp1_speed",
        "gp2_speed",
        "compressormeasuredspeed",
        "qn8position",
        # Settings read-backs and raw informational fields
        "start_cooling_temp",
        "room_temp_external",
        "price_region",
        "op_mode_sensor",
        "smart_dhw_control_status",
        "dhw_prioritytime",
        "dhw_prioritytimeleft",
        "heating_prioritytimeleft",
        "cooling_prioritytimeleft",
        "degree_minute",
        # Input 36-38 and 3: the pump's own curve arithmetic and its filtered
        # room reading. Machine-internal, so diagnostics.
        "cooling_supply_temp_calc",
        "curve_offset_total",
        "cooling_offset_total",
        "room_temp_filtered",
        "calc_suppy_cpr",
        "guide_des_temp",
        "guide_he",
        "filtered60sec_outdoortemp",
        "bp1_temp_20min_filter",
        "max_freq_env",
        "max_bp2_env",
        "dhw_set",
        "dhw_outl_temp_15",
        "dhw_outl_temp_5",
        "dhw_outl_temp_max",
        "switch_state",
        "picpin_mask",
        "inputcurrent1",
        "inputcurrent2",
        "inputcurrent3",
    }
)
_DURATION_HOURS_SENSORS = frozenset(
    {
        "ventilation_filter_time_left",
        "compressor_run_time",
        "ventilation_fan_run_time",
    }
)
_TOTAL_INCREASING_SENSORS = frozenset(
    {
        "compressor_run_time",
        "compressor_starts",
        "ventilation_fan_run_time",
    }
)

# Custom-curve sensor keys (translation/unique-id/slug) mapped to the pump's
# canonical curve point keys used in coordinator snapshots. Stable English
# slugs keep dashboards and automations working across locales.
_CURVE_POINT_METRICS: dict[str, str] = {
    (
        f"adaptive_curve_minus_{abs(outdoor)}" if outdoor < 0 else f"adaptive_curve_{outdoor}"
    ): metric_key
    for metric_key, outdoor in HEATING_CURVE_OUTDOOR_TEMPS.items()
}
_CURVE_SENSOR_KEYS = frozenset(
    {
        *_CURVE_POINT_METRICS,
        "adaptive_curve_adjustment",
        "adaptive_curve_deviation",
        "adaptive_curve_room_error",
        "adaptive_curve_comfort",
        "adaptive_curve_advice",
        "adaptive_curve_solar_model",
        "adaptive_curve_wind_model",
        "adaptive_curve_coverage",
    }
)

# COP lives on the main coordinator values (counter deltas). The space-heating
# figure attributes the shared electrical counters by mode; the DHW figure
# combines the draw meter with the tank energy balance, because dhwenergy alone
# meters the draw (secondary side), not the compressor's output. There is no
# short-window system figure — drawn DHW energy only balances production over
# the 30-day scop_total window.
_COP_SENSOR_KEYS = frozenset({"cop_heating", "cop_dhw"})
#: Derived from the heatingenergy counter in both transports; created explicitly
#: so the cloud side gets an entity (and therefore statistics) without putting a
#: derived key into the fetch lists.
_HEATING_POWER_KEY = "heatingpower"
#: The 2 h rolling mean of `heatingpower` (the figure the curve's load term
#: reads). Stable where the instantaneous counter rate is a held step.
_HEATING_POWER_MEAN_KEY = "heating_power_mean_w"
_COP_ICONS: dict[str, str] = {
    "cop_heating": "mdi:heat-pump",
    "cop_dhw": "mdi:water-boiler",
}
# Rolling efficiency figures come from the efficiency coordinator (recorder
# stats). key -> icon, unit, display scale, precision. All are enabled by
# default; a config may set "enabled": False for an opt-in diagnostic, and
# "modbus_only": True keeps an entity out of cloud mode entirely.
_EFFICIENCY_SENSOR_CONFIG: dict[str, dict[str, object]] = {
    "scop_total": {
        "icon": "mdi:chart-line",
        "unit": None,
        "scale": 1.0,
        "precision": 2,
    },
    "aux_heat_share": {
        "icon": "mdi:lightning-bolt-outline",
        "unit": PERCENTAGE,
        "scale": 100.0,
        "precision": 1,
    },
    "heat_loss_coefficient": {
        "icon": "mdi:home-thermometer-outline",
        "unit": "W/K",
        "scale": 1.0,
        "precision": 1,
        "field": "heat_loss_w_per_k",
        "diagnostic": True,
    },
    "heating_degree_hours": {
        "icon": "mdi:thermometer-lines",
        "unit": "°C·h",
        "scale": 1.0,
        "precision": 0,
        "diagnostic": True,
    },
    "weather_normalized_heating": {
        "icon": "mdi:chart-timeline-variant",
        "unit": "kWh/HDD",
        "scale": 1.0,
        "precision": 3,
        "diagnostic": True,
    },
    # All electricity per heating degree-hour: the pool's climate-normalised
    # comparison, and the one figure that makes a house's own weeks comparable
    # without waiting for the season. Diagnostic like its heat-normalised
    # sibling above, and a separate field from it on purpose — see the summary.
    "electricity_per_degree_hour": {
        "icon": "mdi:lightning-bolt-outline",
        "unit": "Wh/K·h",
        "scale": 1.0,
        "precision": 0,
        "field": "electricity_per_degree_hour_wh",
        "diagnostic": True,
    },
    # Identified from the room decay while the pump is not heating.
    "thermal_time_constant": {
        "icon": "mdi:timer-sand",
        "unit": "h",
        "scale": 1.0,
        "precision": 1,
        "diagnostic": True,
    },
    "thermal_mass": {
        "icon": "mdi:wall",
        "unit": "kWh/K",
        "scale": 1.0,
        "precision": 1,
        "field": "thermal_mass_kwh_per_k",
        "diagnostic": True,
    },
    "dhw_standing_loss": {
        "icon": "mdi:water-boiler-alert",
        "unit": "kWh/d",
        "scale": 1.0,
        "precision": 2,
        "diagnostic": True,
    },
    # "1/h" is per *running* hour over the last 24 h (the translations say so
    # in full), net of post-defrost restarts since schema 29 — the unit alone
    # reads as per clock hour, which it is not.
    "compressor_starts_per_hour": {
        "icon": "mdi:restart",
        "unit": "1/h",
        "scale": 1.0,
        "precision": 2,
        "modbus_only": True,
        "diagnostic": True,
    },
    "compressor_run_hours_24h": {
        "icon": "mdi:timer-outline",
        "unit": "h",
        "scale": 1.0,
        "precision": 1,
        "modbus_only": True,
        "diagnostic": True,
    },
    "compressor_speed_avg": {
        "icon": "mdi:speedometer",
        "unit": "rpm",
        "scale": 1.0,
        "precision": 0,
        "diagnostic": True,
    },
    "compressor_power_avg": {
        "icon": "mdi:lightning-bolt",
        "unit": "W",
        "scale": 1.0,
        "precision": 0,
        "modbus_only": True,
        "diagnostic": True,
    },
    "compressor_duty_cycle": {
        "icon": "mdi:timer-sand",
        "unit": PERCENTAGE,
        "scale": 100.0,
        "precision": 0,
        "modbus_only": True,
        "diagnostic": True,
    },
    "exhaust_fan_speed_avg": {
        "icon": "mdi:fan",
        "unit": "rpm",
        "scale": 1.0,
        "precision": 0,
        "diagnostic": True,
    },
    "dhw_heat_meter_deviation": {
        "icon": "mdi:scale-unbalanced",
        "unit": PERCENTAGE,
        "scale": 1.0,
        "precision": 1,
        "diagnostic": True,
    },
    "solar_ghi_now": {
        "icon": "mdi:weather-sunny",
        "unit": "W/m²",
        "scale": 1.0,
        "precision": 0,
        "enabled": True,
    },
    "solar_gain_now_w": {
        "icon": "mdi:solar-power",
        "unit": "W",
        "scale": 1.0,
        "precision": 0,
        "enabled": True,
    },
}
#: Letter-grade heuristic; its own entity because the state is not numeric.
_EFFICIENCY_HEALTH_KEY = "efficiency_health"
# Figures whose coverage comes from the building series, not the energy counters.
_BUILDING_SENSOR_KEYS = frozenset(
    {
        "heat_loss_coefficient",
        "heating_degree_hours",
        "weather_normalized_heating",
        "thermal_time_constant",
        "thermal_mass",
    }
)

# Numeric prefix so the seven points sort 1→7 (+30 … −30) like the pump's own
# curve numbers in any entity list, independent of locale.
_CURVE_POINT_SLUGS: dict[str, str] = {
    sensor_key: f"adaptive_curve_{index:02d}_{sensor_key.removeprefix('adaptive_curve_')}"
    for index, sensor_key in enumerate(_CURVE_POINT_METRICS, start=1)
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MyConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """Set up the Sensors."""
    coordinator: QvantumDataUpdateCoordinator = config_entry.runtime_data.coordinator
    device: DeviceInfo | dict = config_entry.runtime_data.device

    _LOGGER.debug("Setting up platform SENSOR")

    sensors = []

    values = coordinator.data.get("values", {})
    disabled_metrics = (
        DEFAULT_DISABLED_MODBUS_METRICS
        if is_full_payload(coordinator)
        else DEFAULT_DISABLED_HTTP_METRICS
    )

    # Define possible metrics for the current mode
    if is_full_payload(coordinator):
        possible_metrics = set(
            DEFAULT_ENABLED_MODBUS_METRICS + DEFAULT_DISABLED_MODBUS_METRICS
        )
    else:
        possible_metrics = set(
            DEFAULT_ENABLED_HTTP_METRICS + DEFAULT_DISABLED_HTTP_METRICS
        )

    # Special metrics that have dedicated sensor classes (created explicitly
    # below). ``heatingpower`` belongs here because it is derived on **both**
    # transports — the efficiency coordinator's envelope fits read its hourly
    # means — while a derived key must not sit in the fetch lists. It is still
    # in ``DEFAULT_ENABLED_MODBUS_ONLY_METRICS`` because the cloud API does not
    # return it, and that list is what the Modbus payload filters on.
    special_metrics = {"latency", "hpid", "tap_stop", _HEATING_POWER_KEY}

    # Create entities using a hybrid approach:
    # - Disabled-by-default metrics: always create so they appear in the entity registry
    #   and users can enable them from the UI. They show as unavailable until fetched.
    # - Enabled-by-default metrics: only create if present in current values to avoid
    #   permanently unavailable entities for mode-specific metrics (e.g., HTTP-only
    #   metrics like fan0_10v and tap_water_cap that don't exist in Modbus mode).
    for metric in sorted(possible_metrics):
        if _should_exclude_metric(metric) or metric in special_metrics:
            continue

        enabled_by_default = metric not in disabled_metrics
        if enabled_by_default and metric not in values:
            _LOGGER.debug(
                "Skipping creation of enabled-by-default sensor for metric '%s' because it's not in current values. It will be created when the metric appears in the data.",
                metric,
            )
            continue

        sensor_class = _get_sensor_type(metric)

        sensors.append(
            sensor_class(
                coordinator,
                metric,
                device,
                enabled_by_default,
            )
        )

    # Add special sensors
    sensors.append(QvantumTotalEnergyEntity(coordinator, "totalenergy", device, True))
    sensors.append(QvantumDiagnosticEntity(coordinator, "latency", device, True))
    sensors.append(QvantumDiagnosticEntity(coordinator, "hpid", device, True))
    sensors.append(QvantumTimerEntity(coordinator, "tap_stop", device, True))
    # Derived space-heating COP is a counter-delta ratio on the main
    # coordinator and works in both transports (cloud and Modbus expose the
    # four energy counters).
    for cop_key in sorted(_COP_SENSOR_KEYS):
        sensors.append(QvantumCopSensor(coordinator, cop_key, device, True))
    # Derived from the heatingenergy counter in both transports. On cloud the
    # series is a coarse staircase (one 0.1 kWh step over a 120 s poll reads
    # 3 kW), but its hourly mean is the energy over the hour, which is what the
    # heat-loss and thermal fits consume.
    sensors.append(
        _get_sensor_type(_HEATING_POWER_KEY)(
            coordinator, _HEATING_POWER_KEY, device, True
        )
    )
    # The stable figure: a 2 h mean over the intervals the compressor actually
    # heated, published only once 30 min of evidence exists. The instantaneous
    # rate above is a held counter step; this is what a user should read.
    sensors.append(
        QvantumPowerEntity(coordinator, _HEATING_POWER_MEAN_KEY, device, True)
    )
    for charge_key in sorted(_DHW_CHARGE_KEYS):
        sensors.append(
            _get_sensor_type(charge_key)(coordinator, charge_key, device, True)
        )
    sensors.append(
        _get_sensor_type(_DEFROST_COUNT_KEY)(
            coordinator, _DEFROST_COUNT_KEY, device, True
        )
    )
    if coordinator.modbus_enabled:
        # Local Modbus: display firmware from input registers 191-193, the fed
        # external room temperature and the compressor input.
        sensors.append(
            QvantumDisplayFirmwareEntity(
                coordinator, "display_fw_version", device, True
            )
        )
        if "room_temp_external" in values:
            # The fed external room temperature (holding 14) as a recorded
            # sensor: long-term statistics exist only for sensors, and the
            # curve trims and room-gain fit must read the same sensor the pump
            # is controlled by rather than BT2. The number entity stays the
            # control.
            sensors.append(
                QvantumTemperatureEntity(
                    coordinator, "room_temp_external", device, True
                )
            )
        if "compressor_power" in values:
            # Compressor electrical input (input 93). Enabled by default so the
            # recorder keeps the series `compressor_power_avg` reads — a
            # disabled entity records no long-term statistics.
            sensors.append(
                QvantumCompressorPowerSensor(
                    coordinator, "compressor_power", device, True
                )
            )
    curve_coordinator = getattr(
        config_entry.runtime_data, "curve_coordinator", None
    )
    if isinstance(curve_coordinator, QvantumCurveCoordinator):
        for curve_key in _CURVE_POINT_METRICS:
            sensors.append(
                QvantumCurvePointSensor(curve_coordinator, curve_key, device)
            )
        sensors.append(
            QvantumCurveAdjustmentSensor(
                curve_coordinator, "adaptive_curve_adjustment", device
            )
        )
        sensors.append(
            QvantumCurveDeviationSensor(
                curve_coordinator, "adaptive_curve_deviation", device
            )
        )
        sensors.append(
            QvantumCurveRoomErrorSensor(
                curve_coordinator, "adaptive_curve_room_error", device
            )
        )
        # The one curve signal that works before readiness: the trims only
        # run while active, so a shadow install had no verdict to act on.
        sensors.append(
            QvantumCurveComfortSensor(
                curve_coordinator, "adaptive_curve_comfort", device
            )
        )
        sensors.append(
            QvantumCurveAdviceSensor(
                curve_coordinator, "adaptive_curve_advice", device
            )
        )
        sensors.append(
            QvantumCurveSolarModelSensor(
                curve_coordinator, "adaptive_curve_solar_model", device
            )
        )
        # The wind column is part of the same day-block fit but answers a
        # different question ("does my house have an identifiable wind
        # term?"), and without its own entity that answer hides inside
        # another sensor's attributes.
        sensors.append(
            QvantumCurveWindModelSensor(
                curve_coordinator, "adaptive_curve_wind_model", device
            )
        )
        # Opt-in diagnostic: how much of the seven-point curve the learned
        # baseline has actually seen. It is the one entity that answers
        # "is the curve only half learned?" without a support dump.
        sensors.append(
            QvantumCurveCoverageSensor(
                curve_coordinator, "adaptive_curve_coverage", device, False
            )
        )
    if is_cloud(coordinator):
        # Cloud-only: firmware and access level from the HTTP API
        maintenance_coordinator = config_entry.runtime_data.maintenance_coordinator
        sensors.append(
            QvantumAccessExpireEntity(maintenance_coordinator, "expiresAt", device, True)
        )
        sensors.append(
            QvantumFirmwareSensorEntity(
                maintenance_coordinator, "display_fw_version", device, True
            )
        )
        sensors.append(
            QvantumFirmwareSensorEntity(
                maintenance_coordinator, "cc_fw_version", device, True
            )
        )
        sensors.append(
            QvantumFirmwareSensorEntity(
                maintenance_coordinator, "inv_fw_version", device, True
            )
        )
        sensors.append(
            QvantumFirmwareLastCheckSensorEntity(
                maintenance_coordinator, "firmware_last_check", device, True
            )
        )

    # Register entities, disable them by default where needed, and prune
    # registry entries for metrics no longer supported in the current mode.
    special_sensor_keys = {
        "totalenergy",
        "latency",
        "hpid",
        "tap_stop",
        _HEATING_POWER_KEY,
        _HEATING_POWER_MEAN_KEY,
        *_COP_SENSOR_KEYS,
        *_DHW_CHARGE_KEYS,
        _DEFROST_COUNT_KEY,
    }

    # Rolling efficiency figures come from the efficiency coordinator. Created
    # for both transports; the entities stay unavailable until the recorder
    # has enough history to support a window.
    efficiency_coordinator = getattr(
        config_entry.runtime_data, "efficiency_coordinator", None
    )
    if isinstance(efficiency_coordinator, QvantumEfficiencyCoordinator):
        special_sensor_keys.add(_EFFICIENCY_HEALTH_KEY)
        for efficiency_key, config in _EFFICIENCY_SENSOR_CONFIG.items():
            if config.get("modbus_only") and not is_full_payload(coordinator):
                # Modbus-only series have no cloud statistics; leaving the key
                # out of special_sensor_keys also lets registry cleanup remove
                # a stale entity after a transport switch.
                continue
            special_sensor_keys.add(efficiency_key)
            sensor_class = _EFFICIENCY_SENSOR_CLASSES.get(
                efficiency_key, QvantumEfficiencySensorEntity
            )
            sensors.append(
                sensor_class(
                    efficiency_coordinator,
                    efficiency_key,
                    device,
                    bool(config.get("enabled", True)),
                )
            )
        sensors.append(
            QvantumEfficiencyHealthSensor(efficiency_coordinator, device, True)
        )
    if not is_cloud(coordinator):
        special_sensor_keys.update(
            {
                "display_fw_version",
                "room_temp_external",
                "compressor_power",
            }
        )
    # The curve keys are kept whenever the curve exists, not only on Modbus:
    # `cleanup_disabled_entities` prunes any registry entry whose metric key is
    # in neither `possible_metrics` nor `special_sensor_keys`.
    special_sensor_keys.update(_CURVE_SENSOR_KEYS)
    if is_cloud(coordinator):
        special_sensor_keys.update(
            {
                "expiresAt",
                "display_fw_version",
                "cc_fw_version",
                "inv_fw_version",
                "firmware_last_check",
            }
        )

    finalize_platform_setup(
        hass,
        coordinator,
        async_add_entities,
        sensors,
        possible_metrics | special_sensor_keys,
        "sensor",
        disable_by_default=True,
    )


class QvantumBaseSensorEntity(QvantumEntity, SensorEntity):
    """Base sensor entity for Qvantum metrics."""

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(coordinator, metric_key, device, enabled_by_default)

        # Set units based on metric patterns
        self._set_units_from_metric(metric_key)
        if metric_key in _DIAGNOSTIC_SENSORS:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    def _set_units_from_metric(self, metric_key: str) -> None:
        """Set appropriate units based on metric key patterns."""
        if "rpm" in metric_key or metric_key in ["compressormeasuredspeed"]:
            self._attr_native_unit_of_measurement = "rpm"
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif metric_key in _DURATION_HOURS_SENSORS:
            # Must precede the generic "fan" match so ventilation_fan_run_time
            # is hours, not percent.
            self._attr_native_unit_of_measurement = UnitOfTime.HOURS
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_suggested_display_precision = 0
        elif (
            "fan" in metric_key
            or metric_key.startswith("gp")
            or metric_key.startswith("qn8")
        ):
            self._attr_native_unit_of_measurement = "%"
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif "timeleft" in metric_key or metric_key == "compressor_blocked_sec":
            self._attr_native_unit_of_measurement = UnitOfTime.SECONDS
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_suggested_display_precision = 0
        elif metric_key == "compressor_starts" or metric_key == _DEFROST_COUNT_KEY:
            self._attr_suggested_display_precision = 0
            if metric_key == _DEFROST_COUNT_KEY:
                self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        elif metric_key == "active_alarms":
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 0
        elif metric_key in _ALARM_CODE_SENSORS:
            self._attr_suggested_display_precision = 0
        elif "tap_water_cap" == metric_key:
            self._attr_suggested_display_precision = 1
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif "tap_water_minutes" == metric_key:
            self._attr_native_unit_of_measurement = UnitOfTime.MINUTES
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_suggested_display_precision = 0
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif "bf1_l_min" == metric_key:
            self._attr_native_unit_of_measurement = "l/m"
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif "degree_minute" == metric_key:
            self._attr_native_unit_of_measurement = "°min"
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif metric_key in _OFFSET_KELVIN_SENSORS:
            # A difference between two supply targets, so kelvin and no
            # temperature device class: a negative offset is not a temperature.
            self._attr_native_unit_of_measurement = UnitOfTemperature.KELVIN
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 1
        if metric_key in _TOTAL_INCREASING_SENSORS:
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING

    @property
    def native_value(self):
        """Get metric from API data, upper-cased or suppressed where needed."""
        value = self._values.get(self._metric_key)
        if self._metric_key in _COOLING_CEILING_SENSORS:
            ceiling = self._values.get("max_heating_supply")
            if value is not None and ceiling is not None and value >= ceiling:
                return None
        if self._metric_key in _UPPERCASE_SENSORS and isinstance(value, str):
            return value.upper()
        return value

    @property
    def available(self):
        """Check if data is available."""
        return (
            super().available
            and self._values.get(self._metric_key) is not None
        )

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Name an alarm code; unknown codes keep the bare number only.

        The names are Qvantum's English alarm-list terms (alarm_codes.py),
        not translated UI strings, so they stay out of the translation files.
        """
        if self._metric_key not in _ALARM_CODE_SENSORS:
            return None
        description = alarm_description(self._values.get(self._metric_key))
        return {"description": description} if description else None

class QvantumCopSensor(QvantumBaseSensorEntity):
    """Coefficient of performance from the energy counters.

    Dimensionless: state class MEASUREMENT, no unit. The values are derived on
    the main coordinator each poll in both transports. The space-heating figure
    is a rolling window of counter samples that divides only heating-mode
    electrical into the heating output. The DHW figure is measured over one
    charge segment — production from the tank balance (drawn energy plus
    stored-energy change against the level the charge started from) divided by
    DHW electrical — and is capped at 1.0 when the charge was element-only. The
    last value is held across mode changes and small windows until a counter
    reset or restart; a DHW charge must not blank the heating figure.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(coordinator, metric_key, device, enabled_by_default)
        self._attr_icon = _COP_ICONS.get(metric_key)

    @property
    def extra_state_attributes(self):
        """Return how the ratio was attributed and how old the held value is."""
        if self._metric_key == "cop_dhw":
            attributes = {
                "attribution": "tank-balance estimate over one DHW charge",
                "charge_open": self.coordinator.dhw_charge_open(),
                "tank_liters": self.coordinator.dhw_tank_liters(),
            }
        else:
            window = self.coordinator.cop_heating_window()
            window = window if isinstance(window, CopHeatingWindow) else None
            attributes = {
                "attribution": (
                    "heating-mode energy-counter delta over a rolling window"
                ),
                # The figure is the counter's booked heat, which under-reads in
                # some regimes: it is a lower bound on the machine's COP, never
                # a measurement of it.
                "quality": "lower_bound",
                # The window stretches past an hour when an hour cannot clear
                # the quantisation floors, so its length — not the constant —
                # is what says how much evidence the figure rests on.
                "window_seconds": (
                    round(window.span_seconds)
                    if window is not None
                    else COP_WINDOW_SECONDS
                ),
            }
            if window is not None:
                attributes["window_thermal_kwh"] = round(window.thermal_kwh, 3)
                attributes["window_electrical_kwh"] = round(
                    window.electrical_kwh, 3
                )
                # The span can hold a DHW charge and defrost stops, whose energy
                # belongs elsewhere or is not heating at all: only the minutes
                # the compressor was turning carry the evidence this rests on.
                attributes["window_heating_seconds"] = round(
                    window.heating_seconds
                )
                # The window's own ratio, so a held figure can be checked
                # against the evidence that just failed to replace it.
                window_ratio = cop_ratio(
                    window.thermal_kwh, window.electrical_kwh
                )
                if window_ratio is not None:
                    attributes["ratio"] = round(window_ratio, 3)
                    # Only a window that cleared the floors is evidence about
                    # the machine: below them the ratio is quantisation noise.
                    if window.meets_floors and heating_ratio_below_floor(
                        window_ratio
                    ):
                        attributes["below_physical_floor"] = True
                if window.buffer_above_circuit_k is not None:
                    attributes["buffer_above_circuit_k"] = (
                        window.buffer_above_circuit_k
                    )
                # A low-but-possible figure names its regime; the floor band
                # does not publish, so it is never labelled.
                note = cop_heating_low_note(
                    window_ratio,
                    window.buffer_above_circuit_k,
                    window.meets_floors,
                )
                if note is not None:
                    attributes["low_ratio_note"] = note
        attributes["hp_status"] = self._values.get("hp_status")
        # The value is held across idle periods and restarts, so expose when it
        # was last computed; a held value is not a current measurement.
        updated_at = self.coordinator.cop_last_updated(self._metric_key)
        if isinstance(updated_at, datetime):
            attributes["last_updated"] = updated_at.isoformat()
            attributes["age_seconds"] = round(
                (dt_utils.utcnow() - updated_at).total_seconds()
            )
        return attributes


class QvantumTemperatureEntity(QvantumBaseSensorEntity):
    """Sensor for temperature measurements."""

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(coordinator, metric_key, device, enabled_by_default)
        self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_state_class = SensorStateClass.MEASUREMENT


class QvantumEnergyEntity(QvantumBaseSensorEntity):
    """Cumulative energy (kWh) for Energy Dashboard one-click (ENERGY + TOTAL_INCREASING).

    Assigned when the metric name contains ENERGY_METRICS ("energy"): compressorenergy,
    heatingenergy, dhwenergy, additionalenergy, coolingenergy (if present).
    """

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(coordinator, metric_key, device, enabled_by_default)
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING


#: Power figures that are a cumulative counter's rate, not a measurement. A card
#: can say so instead of showing a held step as an instantaneous power.
_COUNTER_RATE_POWER_KEYS = frozenset({"heatingpower"})


class QvantumPowerEntity(QvantumBaseSensorEntity):
    """Instantaneous power in WATTS (POWER + MEASUREMENT); not kW.

    POWER_METRICS: powertotal, heatingpower, dhwpower (derived W in calculations.py).
    """

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Say when the figure is a counter rate, and which counter it came from.

        ``heatingpower`` is the delta of ``heatingenergy`` over time, held
        between its 0.1 kWh steps. The counter is the pump's own computed
        heating energy and it under-reads in some regimes (see
        ``docs/derived-metrics.md``), so the figure is a lower bound and the
        instantaneous value can be one step rather than one power. The
        attributes let a card show the quality instead of implying a wattmeter.
        """
        if self._metric_key == _HEATING_POWER_MEAN_KEY:
            attributes = {
                "quality": "counter_rate_mean",
                "counter": "heatingenergy",
                # The window is owned by the mean itself, not by this string.
                "window_hours": HEATING_POWER_WINDOW_SECONDS / 3600.0,
                "note": (
                    "A two-hour mean over the intervals the compressor served "
                    "the house: heating output, plus idle coasting and defrost "
                    "stops booked as 0 W. Only DHW, cooling and "
                    "element-demanded polls are dropped. Still the pump's "
                    "computed energy, so a lower bound."
                ),
            }
            coverage = self._values.get("heating_power_mean_coverage_seconds")
            if isinstance(coverage, (int, float)) and not isinstance(coverage, bool):
                attributes["coverage_seconds"] = round(float(coverage))
            return attributes
        if self._metric_key not in _COUNTER_RATE_POWER_KEYS:
            return None
        return {
            "quality": "counter_rate",
            "counter": "heatingenergy",
            "note": (
                "The pump's computed heating energy held between 0.1 kWh "
                "steps: a lower bound, not an instantaneous power."
            ),
        }

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(coordinator, metric_key, device, enabled_by_default)
        self._attr_device_class = SensorDeviceClass.POWER
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = UnitOfPower.WATT


class QvantumCompressorPowerSensor(QvantumPowerEntity):
    """Compressor electrical input in W (Modbus input 93).

    Machine-internal telemetry, so it sits under diagnostics; it is enabled by
    default because `compressor_power_avg` reads its long-term statistics and a
    disabled entity records none.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:lightning-bolt-outline"


class QvantumCurrentEntity(QvantumBaseSensorEntity):
    """Sensor for current measurements."""

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(coordinator, metric_key, device, enabled_by_default)
        self._attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
        self._attr_device_class = SensorDeviceClass.CURRENT
        self._attr_state_class = SensorStateClass.MEASUREMENT


class QvantumPressureEntity(QvantumBaseSensorEntity):
    """Sensor for pressure measurements."""

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(coordinator, metric_key, device, enabled_by_default)
        self._attr_native_unit_of_measurement = UnitOfPressure.BAR
        self._attr_device_class = SensorDeviceClass.PRESSURE
        self._attr_state_class = SensorStateClass.MEASUREMENT


class QvantumTotalEnergyEntity(QvantumEnergyEntity):
    """compressorenergy + additionalenergy; inherits Energy Dashboard ENERGY + kWh classes."""

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(coordinator, metric_key, device, enabled_by_default)

    def _is_data_valid(
        self, compressor: float | int | None, additional: float | int | None
    ) -> bool:
        """Validate total-energy source values.

        Values are considered invalid when either source is missing, or when both
        are exactly zero (treated as a transient communication anomaly).
        """
        if compressor is None or additional is None:
            return False
        if compressor == 0 and additional == 0:
            return False
        return True

    @property
    def native_value(self):
        """Get metric from API data."""
        compressor = self._values.get("compressorenergy")
        additional = self._values.get("additionalenergy")
        if not self._is_data_valid(compressor, additional):
            return None
        return compressor + additional

    @property
    def available(self):
        """Check if data is available.

        Uses the coordinator helper directly rather than
        ``super().available`` because the synthetic ``totalenergy`` key is not
        present in the values payload that the base sensor checks.
        """
        compressor = self._values.get("compressorenergy")
        additional = self._values.get("additionalenergy")
        return self._coordinator_available and self._is_data_valid(
            compressor, additional
        )


class QvantumCurveSensorEntity(CoordinatorEntity, SensorEntity):
    """Base for custom heating-curve sensors (Modbus-only coordinator)."""

    _attr_has_entity_name = True

    def __init__(
        self,
        curve_coordinator: QvantumCurveCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(curve_coordinator)
        self._metric_key = metric_key
        self._attr_translation_key = metric_key
        self._attr_unique_id = f"qvantum_{metric_key}_{resolve_device_id(device)}"
        self._attr_device_info = device
        self._attr_entity_registry_enabled_default = enabled_by_default

    @property
    def suggested_object_id(self) -> str | None:
        """Stable English slug; translated names must not move entity IDs."""
        return self._metric_key


class QvantumCurvePointSensor(QvantumCurveSensorEntity):
    """One computed supply point of the shadow curve."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:chart-bell-curve"

    def __init__(
        self,
        curve_coordinator: QvantumCurveCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(curve_coordinator, metric_key, device, enabled_by_default)
        self._curve_key = _CURVE_POINT_METRICS[metric_key]

    @property
    def suggested_object_id(self) -> str | None:
        """Indexed slug so the seven points sort like the pump's 1–7."""
        return _CURVE_POINT_SLUGS[self._metric_key]

    @property
    def native_value(self):
        """Return the computed supply temperature for this outdoor point."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        return snapshot.points.get(self._curve_key)

    @property
    def available(self) -> bool:
        """Check the snapshot has this point."""
        snapshot = self.coordinator.data
        return (
            super().available
            and snapshot is not None
            and self._curve_key in snapshot.points
        )

    @property
    def extra_state_attributes(self):
        """Return the frozen baseline and the shared adjustment."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        return {
            "baseline": snapshot.baseline.get(self._curve_key),
            "adjustment": snapshot.adjustment_c,
            "trim": snapshot.trims.get(self._curve_key, 0.0),
            # 0 means the point receives no *new* correction: the window holds
            # no evidence near this outdoor temperature. It does not mean the
            # accumulated trim above is 0 — the trims have no leak.
            "evidence_hours": snapshot.trim_evidence.get(self._curve_key, 0),
            # The correction indicated right now, before the accumulation, so a
            # trim sitting near the cap can be told from one still being driven.
            "indicated_c": snapshot.trim_residual.get(self._curve_key),
            "indicated_age_hours": snapshot.trim_residual_age_hours,
            # The weather reaches this point further than the trims' own reach
            # (``TRIM_MAX_DISTANCE_C`` beyond the measured span), so the supply
            # rests on the frozen table and no trim can be indicated.
            "extrapolated": self._curve_key in snapshot.extrapolated_points,
            # The pump's supply limits bit this point: the baseline point is
            # what to adjust, not the clamp.
            "clamped": self._curve_key in snapshot.clamped_points,
            # The baseline already sits on the pump's floor, so the clamp is
            # structural and there is nothing to adjust.
            "floor_pinned": self._curve_key in snapshot.floor_pinned_points,
            # Clamped at the floor with the baseline just above it (inside the
            # write dead band): structural too, but not a pin — the point can
            # be raised, it just cannot be written lower.
            "near_floor": self._curve_key in snapshot.near_floor_points,
            # Which bound bit, when the point is clamped at all.
            "clamped_floor": self._curve_key in snapshot.clamped_floor_points,
            "clamped_ceiling": (
                self._curve_key in snapshot.clamped_ceiling_points
            ),
        }


class QvantumCurveAdjustmentSensor(QvantumCurveSensorEntity):
    """The shared adjustment applied to every curve point."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:tune-variant"

    @property
    def native_value(self):
        """Return the adjustment in °C."""
        snapshot = self.coordinator.data
        return None if snapshot is None else snapshot.adjustment_c

    @property
    def available(self) -> bool:
        """Only meaningful once the curve has been computed."""
        snapshot = self.coordinator.data
        return super().available and snapshot is not None and bool(snapshot.points)

    @property
    def extra_state_attributes(self):
        """Return the term breakdown."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        return {
            "outdoor_c": snapshot.outdoor_c,
            # The measured air temperature the trims are read at. `outdoor_c`
            # above is the *term* (kelvin, clamped ±1 K), not a temperature.
            "outdoor_temp_c": getattr(
                self.coordinator, "measured_outdoor_c", None
            ),
            "solar_c": snapshot.solar_c,
            # What the model asked for before the bounded term, and which
            # conversion produced it: the clamp is otherwise invisible.
            "solar_raw_c": snapshot.solar_raw_c,
            "solar_raw_source": snapshot.solar_raw_source,
            "load_c": snapshot.load_c,
            "cop_c": snapshot.cop_c,
            "precharge_c": snapshot.precharge_c,
            # The one term that reads the house's outcome; one-sided downward.
            "room_integral_c": snapshot.room_integral_c,
            # One-sided downward: the internal-gain term lowers the supply in
            # the hours the house reliably gains heat.
            "internal_gain_c": snapshot.internal_gain_c,
            "internal_gain_valid": snapshot.internal_gain_valid,
            "internal_gain_bucket_c": snapshot.internal_gain_bucket_c,
            "internal_gain_sample_days": snapshot.internal_gain_sample_days,
            "internal_gain_t_max": snapshot.internal_gain_t_max,
            # One-sided (0…WIND_MAX_C) and 0 unless the optional wind term is
            # enabled and the identified coefficient passed its gates.
            "wind_c": snapshot.wind_c,
            # Which optional terms the user switched on, and whether the wind
            # column is identifiable at all. Without both, a term that is on but
            # idle (calm weather, or no evidence) looks exactly like one that is
            # switched off, which is the common case for wind.
            "terms": dict(getattr(self.coordinator, "terms", {}) or {}),
            # Bounded log of applied point writes (newest last): what the
            # table received, when, and which driver moved it.
            "write_journal": [
                dict(entry) for entry in (snapshot.write_journal or ())
            ],
            "wind_valid": (
                None if snapshot.daily_model is None else snapshot.daily_model.wind_valid
            ),
            # Whether this house's own history holds a usable wind coefficient.
            # The applied one cannot answer this: it may rest on a winter pair
            # whose own gate refused it, and since the fleet prior applies alone
            # when no local pair is usable it is always set — so the invitation
            # chip reads the local evidence (``wind_evidence``) instead.
            "wind_identifiable": (
                None
                if snapshot.daily_model is None
                else snapshot.wind_evidence is not None
            ),
            # Enough cold, windy hours is what an identifiable wind term needs;
            # showing the count turns "nothing happens" into "37 of 200 hours".
            "wind_cold_hours": (
                None
                if snapshot.daily_model is None
                else snapshot.daily_model.wind_cold_hours
            ),
            "wind_required_cold_hours": _MIN_COLD_WIND_HOURS,
            # Hours are the volume bar; days are the fit's degrees of freedom.
            "wind_evidence_days": (
                None
                if snapshot.daily_model is None
                else snapshot.daily_model.wind_evidence_days
            ),
            "wind_required_days": _MIN_COLD_WIND_DAYS,
            "capped_by_indoor": snapshot.capped_by_indoor,
            # The load term's only input the output does not reveal: what the
            # pump delivers on average, and how much of that window was
            # observed. A term of 0.0 is either a balance or a window still
            # filling after a restart, and without the coverage they look the
            # same (the mean is gated on 30 minutes of evidence).
            "load_power_mean_w": self.coordinator.load_power_mean_w,
            # The other side of the same window. The term refuses a thermal mean
            # below 1.5x this, so without it a `load_c` of 0 reads the same on a
            # withheld term and on an observed balance.
            "load_power_mean_electrical_w": (
                self.coordinator.load_power_mean_electrical_w
            ),
            "load_power_coverage_hours": self.coordinator.load_power_coverage_hours,
            # The air side over the same window: with the pair above it makes
            # `(P_thermal - P_elec) / P_elec` readable, which is what separates
            # a pump short of air from a house that is hard to heat.
            "air_delta_mean_k": self.coordinator.air_delta_mean_k,
            "trims": dict(snapshot.trims),
            "clamped": snapshot.clamped,
            "clamped_points": list(snapshot.clamped_points),
            "floor_pinned_points": list(snapshot.floor_pinned_points),
            "near_floor_points": list(snapshot.near_floor_points),
            "clamped_floor_points": list(snapshot.clamped_floor_points),
            "clamped_ceiling_points": list(snapshot.clamped_ceiling_points),
        }


def _away_attributes(coordinator: Any) -> dict[str, Any]:
    """Away-hold state for the deviation sensor's attributes."""
    away = getattr(coordinator, "_away", None)
    away = away if isinstance(away, dict) else {}

    def pair(key: str) -> list[int] | None:
        value = away.get(key)
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return list(value)
        return None

    return {
        "away_enabled": bool(getattr(coordinator, "away_enabled", False)),
        "away_lowering_c": getattr(coordinator, "away_lowering_c", None),
        "away_effective_target_c": getattr(
            coordinator, "_away_effective_target_c", None
        ),
        "away_suspended_by": getattr(coordinator, "_away_suspended_by", None),
        "away_offset_original_c": away.get("offset_original_c"),
        "away_offset_applied_c": away.get("offset_applied_c"),
        "away_offset_delta_c": away.get("offset_delta_c"),
        "away_offset_actual_room_lowering_c": getattr(
            coordinator, "_away_offset_actual_lowering_c", None
        ),
        "away_offset_limited_by": getattr(
            coordinator, "_away_offset_limited_by", None
        ),
        "away_offset_suspended_by": getattr(
            coordinator, "_away_offset_suspended_by", None
        ),
        "away_dhw_lowering_c": getattr(coordinator, "away_dhw_lowering_c", None),
        "away_dhw_original_pair": pair("dhw_original_pair"),
        "away_dhw_applied_pair": pair("dhw_applied_pair"),
        "away_dhw_suspended_by": getattr(
            coordinator, "_away_dhw_suspended_by", None
        ),
    }


class QvantumCurveDeviationSensor(QvantumCurveSensorEntity):
    """Computed supply minus the pump's ``cal_heat_temp`` (shadow comparison)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:scale-balance"

    @property
    def native_value(self):
        """Return computed minus Auto supply in °C."""
        snapshot = self.coordinator.data
        return None if snapshot is None else snapshot.deviation_c

    @property
    def available(self) -> bool:
        """Check a deviation has been derived."""
        return super().available and self.native_value is not None

    @property
    def extra_state_attributes(self):
        """Return shadow state and activation-readiness details."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        return {
            # Kept under its old name for the card cached in browsers: the
            # value is "the pump runs Auto", not "the module is in shadow".
            "shadow": snapshot.pump_auto,
            "ready": snapshot.ready,
            "blocker": snapshot.blocker,
            # Why the last active cycle wrote nothing (or None when a write was
            # made). The readiness `blocker` above is a different question: this
            # one is the write decision.
            "write_blocked_by": snapshot.write_blocked_by,
            "median_abs_c": snapshot.median_abs_c,
            # Signed beside the absolute: a constant offset and noise around
            # zero share a median_abs and need opposite answers.
            "median_c": snapshot.median_c,
            "max_abs_c": snapshot.max_abs_c,
            "p95_abs_c": snapshot.p95_abs_c,
            "window_hours": snapshot.window_hours,
            "baseline_auto": snapshot.baseline_auto,
            "baseline_learned_hours": snapshot.baseline_learned_hours,
            # Whether the last learning attempt applied or was refused —
            # the hours above count attempts either way.
            "baseline_corrected": snapshot.baseline_corrected,
            "baseline_outdoor_min_c": snapshot.baseline_outdoor_min_c,
            "baseline_outdoor_max_c": snapshot.baseline_outdoor_max_c,
            "room_gain_c_per_c": snapshot.room_gain_c,
            # The *measured* slope beside the applied one, plus how old it is:
            # the applied gain may simply be the pump's configured factor, so a
            # card showing only that could not tell a stale measurement from a
            # changed setting. Whole hours — a decimal age would rewrite the
            # attributes every cycle just to tick.
            "room_gain_measured_c_per_c": snapshot.room_gain_measured_c_per_c,
            "room_gain_measured_age_hours": snapshot.room_gain_measured_age_hours,
            # The indoor cap needs a fresh indoor reading to act at all; False
            # means a warm house cannot veto a raise (no indoor sensor).
            "indoor_cap_armed": snapshot.indoor_cap_armed,
            "indoor_margin_c": snapshot.indoor_margin_c,
            # The cap averages the room error over 24 h, so a lagging cap and a
            # biased one look identical through `indoor_margin_c` alone: the
            # current reading beside the mean is what tells them apart.
            "indoor_margin_now_c": snapshot.indoor_margin_now_c,
            "indoor_margin_mean_c": snapshot.indoor_margin_mean_c,
            # The band the adjustment was tested against, so the panel can show
            # "-0.96 of [-0.96, ...]" instead of only "the cap is binding".
            "indoor_cap_floor_c": snapshot.indoor_cap_floor_c,
            "indoor_cap_ceiling_c": snapshot.indoor_cap_ceiling_c,
            # The value the pump's own room term is computed from: the
            # configured reading (the external one in the external mode), with
            # BT2 only as a fallback when that reading is missing.
            "internal_gain_c": snapshot.internal_gain_c,
            "internal_gain_valid": snapshot.internal_gain_valid,
            "internal_gain_bucket_c": snapshot.internal_gain_bucket_c,
            "internal_gain_sample_days": snapshot.internal_gain_sample_days,
            "internal_gain_t_max": snapshot.internal_gain_t_max,
            "pump_room_c": snapshot.pump_room_c,
            # ``configured`` / ``bt2`` / ``none``. BT2 stands in only when it is
            # a probe the pump reports: an unconnected one holds -30 C, and
            # handing that to the correction puts it ~26 K off.
            "pump_room_source": snapshot.pump_room_source,
            # The points the weather reaches beyond the trims' own reach: the
            # supply rests on the frozen table, so readiness says nothing about
            # them yet.
            "extrapolated_points": list(snapshot.extrapolated_points),
            # Away hold: the effective target, parallel-offset application and
            # borrowed DHW pair are coordinator state, not snapshot fields.
            # Exposed here so the curve panel can show what the hold actually
            # did instead of only its controls.
            **_away_attributes(self.coordinator),
        }


class QvantumCurveCoverageSensor(QvantumCurveSensorEntity):
    """How much of the seven-point curve the weather can reach unmeasured.

    A point further than ``TRIM_MAX_DISTANCE_C`` outside the measured span
    rests on the frozen table: it gets no trim and no readiness verdict until
    the weather gets there. This sensor makes that visible — the state is the
    number of such points, and the attributes name them and say which points
    the supply limits bit. It counts the weather, not a defect in the learning
    window: the baseline is frozen at activation, and the table is 60 K wide
    against a season that rarely spans 15 K.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:map-marker-radius"

    @property
    def native_value(self) -> int | None:
        """Return the number of extrapolated curve points."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        return len(snapshot.extrapolated_points)

    @property
    def available(self) -> bool:
        """Meaningful as soon as a snapshot exists.

        The count no longer needs a learned span: a frozen baseline is exactly
        the installation where the weather most often runs outside what was
        measured, and gating on the span would hide it there.
        """
        return super().available and self.coordinator.data is not None

    @property
    def extra_state_attributes(self):
        """Return the learned span (when there is one) and the points."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        return {
            # Two spans, named for what they are: the baseline's learning
            # window (frozen at activation) and the trim buckets' span the
            # extrapolated flags below are measured against. They routinely
            # differ; publishing the baseline span as "observed" made a
            # correct flag look wrong against it.
            "baseline_learned_min_c": snapshot.baseline_outdoor_min_c,
            "baseline_learned_max_c": snapshot.baseline_outdoor_max_c,
            "trim_observed_min_c": snapshot.trim_span_low_c,
            "trim_observed_max_c": snapshot.trim_span_high_c,
            "baseline_learned_hours": snapshot.baseline_learned_hours,
            "extrapolated_points": list(snapshot.extrapolated_points),
            "clamped_points": list(snapshot.clamped_points),
            "floor_pinned_points": list(snapshot.floor_pinned_points),
            "near_floor_points": list(snapshot.near_floor_points),
            "clamped_floor_points": list(snapshot.clamped_floor_points),
            "clamped_ceiling_points": list(snapshot.clamped_ceiling_points),
            "trim_evidence": dict(snapshot.trim_evidence),
            # Beside the hours: what the fit indicates *now*. A knot with 0
            # hours keeps the trim it earned, so the hours alone cannot say
            # whether it is pinned or still being driven.
            "trim_residual": dict(snapshot.trim_residual),
            "trim_residual_age_hours": snapshot.trim_residual_age_hours,
        }


class QvantumCurveRoomErrorSensor(QvantumCurveSensorEntity):
    """How far the rooms sit from the target over the readiness window.

    Readiness compares our baseline with the pump, which says nothing about
    the house once the curve is active. This is the outcome: the median
    absolute indoor error, with the signed median and p90 as attributes.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:home-thermometer"

    @property
    def native_value(self):
        """Return the median absolute indoor error in °C."""
        snapshot = self.coordinator.data
        return None if snapshot is None else snapshot.room_error_median_abs_c

    @property
    def available(self) -> bool:
        """Check the window holds enough hours to say anything."""
        return super().available and self.native_value is not None

    @property
    def extra_state_attributes(self):
        """Return the signed median, p90, sample count and source sensor."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        return {
            "median_c": snapshot.room_error_median_c,
            "p90_abs_c": snapshot.room_error_p90_abs_c,
            "samples": snapshot.room_error_samples,
            "source": snapshot.room_error_source,
            "window_days": READY_WINDOW_DAYS,
        }


class QvantumCurveComfortSensor(QvantumCurveSensorEntity):
    """Degree-hours the rooms sat below the target's ±0.5 K comfort band.

    The outcome figure beside the room-error median: how far, and for how
    long, the house missed the band over the readiness window since the last
    setpoint change. ``unknown`` until a day of usable hours exists inside the
    regime — never 0 where there is no evidence.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "°C·h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _attr_icon = "mdi:home-thermometer-outline"

    @property
    def native_value(self):
        """Return degree-hours below the comfort band."""
        snapshot = self.coordinator.data
        return None if snapshot is None else snapshot.comfort_degree_hours_c_h

    @property
    def available(self) -> bool:
        """Check the window holds enough hours inside the setpoint regime."""
        return super().available and self.native_value is not None

    @property
    def extra_state_attributes(self):
        """Return the band, regime, hours under and night/day split."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        return {
            "band_c": snapshot.comfort_band_c,
            "median_c": snapshot.comfort_median_c,
            "hours_under": snapshot.comfort_hours_under,
            "hours_total": snapshot.comfort_hours_total,
            "share_under": snapshot.comfort_share_under,
            "target_c": snapshot.comfort_target_c,
            "source": snapshot.comfort_source,
            "night_degree_hours_c_h": snapshot.comfort_night_degree_hours_c_h,
            "day_degree_hours_c_h": snapshot.comfort_day_degree_hours_c_h,
        }


class QvantumCurveAdviceSensor(QvantumCurveSensorEntity):
    """A one-word verdict on the curve that is actually running.

    While the curve is not writing the pump runs a table of its own (Auto, or
    a user-defined one), so the room error describes *that* curve rather than
    ours. That is exactly what a user
    needs before readiness: the trims say nothing yet because they only run
    while active, and readiness says nothing about the house.

    The state is deliberately untranslated (``reduce`` / ``ok`` / ``increase``).
    It is something to automate on, and a translated state would change with
    the UI language.
    """

    _attr_icon = "mdi:tune-variant"

    @property
    def native_value(self) -> str | None:
        """Return the verdict, or ``None`` without enough evidence."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        if (snapshot.room_error_samples or 0) < CURVE_ADVICE_MIN_HOURS:
            return None
        median = snapshot.room_error_median_c
        if median is None:
            return None
        if median > CURVE_ADVICE_DEAD_BAND_C:
            return "reduce"
        if median < -CURVE_ADVICE_DEAD_BAND_C:
            return "increase"
        return "ok"

    @property
    def extra_state_attributes(self):
        """Return the evidence behind the verdict and what it refers to."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        return {
            "median_c": snapshot.room_error_median_c,
            "median_abs_c": snapshot.room_error_median_abs_c,
            "p90_abs_c": snapshot.room_error_p90_abs_c,
            "samples": snapshot.room_error_samples,
            "source": snapshot.room_error_source,
            "window_days": READY_WINDOW_DAYS,
            "dead_band_c": CURVE_ADVICE_DEAD_BAND_C,
            "min_hours": CURVE_ADVICE_MIN_HOURS,
            # A shadow install runs the pump's own curve, so the verdict is
            # about that table. Once active it is about ours.
            # The pump's own state, not our control mode: a reversion that could
            # not be written leaves our table running while the mode is shadow.
            # `pump` = the pump's Auto curve; `table` = a user-defined table on
            # the pump (ours while the curve is active, otherwise whatever is
            # configured there).
            "applies_to": "pump" if snapshot.pump_auto else "table",
        }


class QvantumCurveSolarModelSensor(QvantumCurveSensorEntity):
    """Diagnostic solar-model confidence and coefficients."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:weather-sunny"

    @property
    def native_value(self):
        """Return the *applied* trust in percent.

        The day-block model is the solar term's source whenever it passed its
        gates, so its trust is the number that describes what the curve does.
        """
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        daily = snapshot.daily_model
        if daily is not None and daily.valid:
            return round(daily.trust * 100)
        if snapshot.model is None:
            return None
        return round(snapshot.model.trust * 100)

    @property
    def available(self) -> bool:
        """Check a solar model has been identified."""
        return super().available and self.native_value is not None

    @property
    def extra_state_attributes(self):
        """Return the identified coefficients and diagnostics.

        Either model may be missing on its own (they are fitted from the same
        window but gated separately), so both blocks are always emitted and a
        missing one reads as ``None`` rather than hiding the other.
        """
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        model = snapshot.model
        daily = snapshot.daily_model
        if model is None and daily is None:
            return None
        attributes: dict[str, object] = {
            "a_w_per_k": None if model is None else round(model.a_w_per_k, 2),
            "b_m2": None if model is None else round(model.b_m2, 4),
            "c_w": None if model is None else round(model.c_w, 1),
            "b_std_err": (
                None
                if model is None or model.b_std_err is None
                else round(model.b_std_err, 5)
            ),
            "r2_opaque": None if model is None else round(model.r2_opaque, 3),
            "r2_solar": None if model is None else round(model.r2_solar, 3),
            "n_opaque": None if model is None else model.n_opaque,
            "n_solar": None if model is None else model.n_solar,
            "valid": None if model is None else model.valid,
            "calibrated_at": snapshot.calibrated_at,
            # Same block name as the support dump, so a report and the sensor
            # can be read side by side when the solar term stays off.
            "model_daily": (
                None
                if daily is None
                else {
                    "a_w_per_k": round(daily.a_w_per_k, 2),
                    "b_m2": round(daily.b_m2, 4),
                    "c_w": round(daily.c_w, 1),
                    "trust": round(daily.trust, 3),
                    # Reported, never applied: what the t-gate alone would have
                    # given. `trust` is 0.0 on a refused model, so this is the
                    # only place the sensor can show the evidence it carried.
                    "trust_provisional": (
                        None
                        if daily.trust_provisional is None
                        else round(daily.trust_provisional, 3)
                    ),
                    "r2": round(daily.r2, 3),
                    "b_std_err": (
                        None
                        if daily.b_std_err is None
                        else round(daily.b_std_err, 5)
                    ),
                    "t_stat": (
                        None if daily.t_stat is None else round(daily.t_stat, 3)
                    ),
                    "n_days": daily.n_days,
                    "b_first_half_m2": round(daily.b_first_half_m2, 3)
                    if daily.b_first_half_m2 is not None
                    else None,
                    "b_second_half_m2": round(daily.b_second_half_m2, 3)
                    if daily.b_second_half_m2 is not None
                    else None,
                    "b_jackknife_min_m2": round(daily.b_jackknife_min_m2, 3)
                    if daily.b_jackknife_min_m2 is not None
                    else None,
                    "b_jackknife_max_m2": round(daily.b_jackknife_max_m2, 3)
                    if daily.b_jackknife_max_m2 is not None
                    else None,
                    "valid": daily.valid,
                    "notes": daily.notes,
                    # Wind column of the same balance. It stays off unless a
                    # coefficient for *this* installation passes its gates, so
                    # the reason it is not acting belongs here rather than in a
                    # repair issue: the user cannot change the weather, and an
                    # issue would nag forever on a sheltered site.
                    "wind_valid": daily.wind_valid,
                    "wind_c": round(snapshot.wind_c, 2),
                    "wind_w_per_ms": (
                        None
                        if daily.w_per_ms is None
                        else round(daily.w_per_ms, 2)
                    ),
                    "wind_t_stat": (
                        None
                        if daily.w_t_stat is None
                        else round(daily.w_t_stat, 2)
                    ),
                    "wind_hours": daily.wind_hours,
                    "wind_cold_hours": daily.wind_cold_hours,
                    "wind_evidence_days": daily.wind_evidence_days,
                    "wind_notes": daily.wind_notes,
                }
            ),
        }
        return attributes


class QvantumCurveWindModelSensor(QvantumCurveSensorEntity):
    """Diagnostic wind column of the day-block model."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:weather-windy"
    _attr_native_unit_of_measurement = "W/K/(m/s)"

    @property
    def native_value(self):
        """The applied sensitivity, or ``None`` when it cannot be expressed.

        ``unknown`` is the answer, not 0: a coefficient that failed its gates is
        not "no wind effect", and reporting 0 would read like one. With the
        fleet prior applying alone the state is the prior converted against a
        positive loss coefficient; it is ``unknown`` only when no fit produced
        one (or the loss a refused fit published is not positive).
        """
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        # The coefficient the term actually applies, not the local fit's face
        # value: since v26 it is the local pair shrunk toward the fleet prior, so
        # a refused pair can still act and a valid one is no longer the whole
        # answer. With no usable local pair it is the fleet prior alone, and
        # ``unknown`` is reserved for having no loss to convert it against.
        applied = snapshot.wind_relative_per_ms
        if applied is None:
            return None
        daily = snapshot.daily_model
        if daily is None:
            return None
        # Back to this entity's unit (W/K per m/s) with the loss the coefficient
        # was expressed against: the identified envelope loss when efficiency
        # has one (the denominator the engine now divides by), else the fit's
        # own loss as before.
        wind_loss = getattr(snapshot, "wind_loss_w_per_k", None)
        if (
            isinstance(wind_loss, (int, float))
            and not isinstance(wind_loss, bool)
            and wind_loss > 0.0
        ):
            return round(applied * wind_loss, 2)
        # Back to this entity's unit (W/K per m/s) with the loss the pair was
        # fitted against, so the state stays comparable with the old reading.
        # A refused fit still publishes its loss, including a non-positive one
        # (``a <= 0``), so the conversion takes the first *positive* loss —
        # the supplying pair's when there is one, else either fit's. With the
        # prior alone there is no supplying pair, and a negative loss would
        # otherwise report a negative sensitivity for a positive coefficient.
        losses = (
            (daily.a_w_per_k, daily.a_w_per_k_winter)
            if snapshot.wind_evidence == "coupled"
            else (daily.a_w_per_k_winter, daily.a_w_per_k)
        )
        loss = next(
            (value for value in losses if isinstance(value, (int, float)) and value > 0.0),
            None,
        )
        if loss is None:
            return None
        return round(applied * loss, 2)

    @property
    def available(self) -> bool:
        """Available once a day-block model exists, even if wind is not."""
        snapshot = self.coordinator.data
        return super().available and snapshot is not None and snapshot.daily_model is not None

    @property
    def extra_state_attributes(self):
        """Why the term is or is not acting, in one place.

        The strength figures come from the **pair that supplied the evidence**:
        the coupled column when it passed, otherwise the winter one. Reading the
        coupled fields unconditionally left ``t_stat`` null on exactly the rows
        where a winter pair was acting, so the entity's own promise ("why it is
        or is not acting") failed in the common case.
        """
        snapshot = self.coordinator.data
        if snapshot is None or snapshot.daily_model is None:
            return None
        daily = snapshot.daily_model
        terms = getattr(self.coordinator, "terms", {}) or {}
        winter = snapshot.wind_evidence == "winter"
        t_stat = daily.w_t_stat_winter if winter else daily.w_t_stat
        coefficient = daily.w_per_ms_winter if winter else daily.w_per_ms
        # The winter fit publishes no standard error; t = w / SE, so it follows
        # from the two numbers it does publish.
        if winter:
            if coefficient is None:
                std_err = None
            elif t_stat is None:
                # t = w / SE cannot be formed when SE is numerically zero:
                # the pair is exact, not unmeasured.
                std_err = 0.0
            else:
                std_err = abs(coefficient / t_stat) if t_stat else None
        else:
            std_err = daily.w_std_err
        vif = daily.wind_winter_vif if winter else daily.wind_vif
        return {
            # The evidence pair's own verdict, not the coupled column's: when
            # a winter pair supplies the coefficient, `daily.wind_valid`
            # describes the other fit and would contradict the notes below.
            "valid": daily.wind_winter_valid if winter else daily.wind_valid,
            "evidence": snapshot.wind_evidence,
            # Percent per (m/s), named as such: the diagnostics dump carries
            # the same coefficients as fractions, and the bare name invited
            # reading these ×100 values as the fraction itself.
            "prior_percent_per_ms": round(WIND_RELATIVE_PRIOR_PER_MS * 100.0, 2),
            "relative_percent_per_ms": (
                None
                if snapshot.wind_relative_per_ms is None
                else round(snapshot.wind_relative_per_ms * 100.0, 2)
            ),
            "term_enabled": bool(terms.get("wind", False)),
            "applied_c": round(snapshot.wind_c, 2),
            "cold_hours": daily.wind_cold_hours,
            "required_cold_hours": _MIN_COLD_WIND_HOURS,
            "evidence_days": daily.wind_evidence_days,
            "required_days": _MIN_COLD_WIND_DAYS,
            "wind_hours": daily.wind_hours,
            "t_stat": None if t_stat is None else round(t_stat, 2),
            "std_err": None if std_err is None else round(std_err, 3),
            "vif": None if vif is None else round(vif, 2),
            # The evidence pair's own refusal, not the coupled column's: with a
            # winter pair acting, "no wind term: the solar balance was not valid"
            # describes the other fit and reads as if no coefficient existed.
            "notes": daily.wind_winter_notes if winter else daily.wind_notes,
            "winter_valid": daily.wind_winter_valid,
            "coupled_valid": daily.wind_valid,
            "coupled_notes": daily.wind_notes,
        }


class QvantumEfficiencySensorEntity(CoordinatorEntity, SensorEntity):
    """Base for rolling efficiency sensors (recorder statistics coordinator)."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        efficiency_coordinator: QvantumEfficiencyCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(efficiency_coordinator)
        self._metric_key = metric_key
        self._attr_translation_key = metric_key
        self._attr_unique_id = f"qvantum_{metric_key}_{resolve_device_id(device)}"
        self._attr_device_info = device
        self._attr_entity_registry_enabled_default = enabled_by_default
        config = _EFFICIENCY_SENSOR_CONFIG[metric_key]
        self._scale = float(config["scale"])
        self._snapshot_field = str(config.get("field") or metric_key)
        self._attr_icon = config["icon"]
        if config.get("diagnostic"):
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_suggested_display_precision = config["precision"]
        if config["unit"] is not None:
            self._attr_native_unit_of_measurement = config["unit"]

    @property
    def suggested_object_id(self) -> str | None:
        """Stable English slug; translated names must not move entity IDs."""
        return self._metric_key

    @property
    def native_value(self):
        """Return the rolling figure for this key, or None without history."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        value = getattr(snapshot, self._snapshot_field, None)
        if value is None:
            return None
        return round(value * self._scale, self._attr_suggested_display_precision)

    @property
    def available(self) -> bool:
        """Check the coordinator has a value for this window."""
        return super().available and self.native_value is not None

    @property
    def extra_state_attributes(self):
        """Return coverage and the longer window where one exists."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        attributes: dict[str, object] = {
            "updated_at": snapshot.updated_at,
            "attribution": "hourly long-term statistics",
        }
        if self._metric_key in _BUILDING_SENSOR_KEYS:
            attributes["coverage_days"] = round(snapshot.building_coverage_days, 1)
        elif self._metric_key in ("scop_total", "aux_heat_share"):
            attributes["coverage_days"] = round(snapshot.coverage_days, 1)
        if self._metric_key == "electricity_per_degree_hour":
            # Two windows meet in this ratio: the numerator is the SCOP counters
            # and the denominator the heating meter's degree-hours. One
            # `coverage_days` would name one side and hide which of them is thin,
            # which is the reading the definition depends on.
            attributes["coverage_days"] = round(snapshot.coverage_days, 1)
            attributes["degree_hours_coverage_days"] = round(
                snapshot.building_coverage_days, 1
            )
        if self._metric_key == "thermal_time_constant":
            attributes["episodes"] = snapshot.thermal_episodes
            attributes["gain_k_per_h"] = (
                None
                if snapshot.thermal_gain_k_per_h is None
                else round(snapshot.thermal_gain_k_per_h, 3)
            )
        if self._metric_key == "scop_total":
            # The compressor's own COP implied by the four deltas this figure
            # divides, and why it is flagged: the trace-back belongs beside the
            # number, not only in a support dump.
            if snapshot.scop_compressor_implied is not None:
                attributes["compressor_implied"] = round(
                    snapshot.scop_compressor_implied, 2
                )
            if snapshot.scop_compressor_implied_flag is not None:
                attributes["compressor_implied_flag"] = (
                    snapshot.scop_compressor_implied_flag
                )
            if snapshot.scop_total_90d is not None:
                attributes["scop_90d"] = round(snapshot.scop_total_90d, 2)
            # The evidence behind each window, so the two figures can be
            # compared: a 90-day SCOP over nine observed days is not a season.
            attributes["coverage_days"] = round(snapshot.coverage_days, 2)
            attributes["coverage_days_90d"] = round(
                snapshot.scop_coverage_days_90d, 2
            )
            # The same figures in the unit the EU energy label uses, so the
            # product's declared class and the installation's measured one can
            # be compared. Corrections omitted, so this is the conservative
            # direction; it is not the health grade's letter.
            for window, scop in (
                ("", snapshot.scop_total),
                ("_90d", snapshot.scop_total_90d),
            ):
                eta_s, eu_class = eu_label(scop)
                if eta_s is not None:
                    attributes[f"eta_s_percent{window}"] = eta_s
                    attributes[f"eu_class{window}"] = eu_class
        if self._metric_key == "dhw_standing_loss":
            attributes["attribution"] = (
                "free-cooling windows, quoted at a fixed tank-to-ambient difference"
            )
            attributes["loss_w_per_k"] = self._round(
                snapshot.dhw_standing_loss_w_per_k
            )
            attributes["reference_delta_k"] = REFERENCE_DELTA_K
            window = snapshot.dhw_standing_window or {}
            for key in (
                "hours",
                "drop_k",
                "tank_mean_c",
                "ambient_c",
                "ambient_source",
                "delta_k",
                "tank_liters",
            ):
                if key in window:
                    attributes[key] = window[key]
        return attributes

    @staticmethod
    def _round(value: float | None) -> float | None:
        """Three decimals is the resolution the meter itself reports."""
        return None if value is None else round(value, 3)


class QvantumDhwHeatMeterSensor(QvantumEfficiencySensorEntity):
    """Flow×ΔT DHW heat estimate compared with the metered energy counter.

    The numeric state is the signed deviation in percent; the integrated
    estimates and the draw time behind them are attributes so the figure can be
    judged instead of trusted blindly.
    """

    @property
    def extra_state_attributes(self):
        """Return the integrated estimate, the meter and the draw time."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        attributes = dict(super().extra_state_attributes or {})
        attributes.update(
            {
                "estimated_kwh": self._round(snapshot.dhw_heat_meter_estimated_kwh),
                "metered_kwh": self._round(snapshot.dhw_heat_meter_metered_kwh),
                "draw_hours": round(snapshot.dhw_heat_meter_draw_hours, 2),
                "attribution": (
                    "flow × ΔT integrated per poll vs dhwenergy over 7 days"
                ),
            }
        )
        return attributes


class QvantumSolarGainSensor(QvantumEfficiencySensorEntity):
    """Modelled solar gain, plus which identification produced it.

    Both coordinators read the curve coordinator's models (the efficiency
    coordinator fits nothing of its own), so the figure and the applied
    offset come from the same identification and cannot drift apart.
    """

    @property
    def extra_state_attributes(self):
        """Return the model behind the number, not just the number."""
        attributes = dict(super().extra_state_attributes or {})
        coordinator = self.coordinator
        daily = getattr(coordinator, "solar_daily", None)
        if daily is not None and daily.valid:
            attributes.update(
                {
                    "source": "day-block energy balance",
                    "a_w_per_k": round(daily.a_w_per_k, 2),
                    "b_m2": round(daily.b_m2, 4),
                    "trust": round(daily.trust, 3),
                    "n_days": daily.n_days,
                    "attribution": (
                        "Q = a·ΣΔT + c·hours − b·ΣGHI over UTC day blocks"
                    ),
                }
            )
            return attributes
        model = getattr(coordinator, "solar_model", None)
        attributes.update(
            {
                "source": "hourly fit" if model is not None else None,
                "a_w_per_k": (
                    None if model is None else round(model.a_w_per_k, 2)
                ),
                "b_m2": None if model is None else round(model.b_m2, 4),
                "trust": None if model is None else round(model.trust, 3),
                "attribution": (
                    "a·ΔT − b·GHI over heating hours"
                    if model is not None
                    else "no identified model"
                ),
            }
        )
        return attributes


class QvantumSolarGhiSensor(QvantumEfficiencySensorEntity):
    """Current smoothed solar irradiance plus the forecast peak.

    GHI needs no hardware, so this is available in both transports; the
    modelled solar gain is a separate sensor that stays unavailable until the
    coordinator has fitted a model.
    """

    @property
    def extra_state_attributes(self):
        """Return the forecast peak and how far away it is."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        attributes = dict(super().extra_state_attributes or {})
        peak = snapshot.solar_ghi_peak
        peak_hours = snapshot.solar_ghi_peak_in_hours
        attributes.update(
            {
                "peak_wm2": None if peak is None else round(peak, 0),
                "peak_in_hours": (
                    None if peak_hours is None else round(peak_hours, 1)
                ),
                "attribution": (
                    "Open-Meteo shortwave radiation, exponentially smoothed"
                ),
            }
        )
        return attributes


# Keys whose entities need custom attributes rather than the plain numeric base.
_EFFICIENCY_SENSOR_CLASSES: dict[str, type] = {
    "dhw_heat_meter_deviation": QvantumDhwHeatMeterSensor,
    "solar_ghi_now": QvantumSolarGhiSensor,
    "solar_gain_now_w": QvantumSolarGainSensor,
}


class QvantumEfficiencyHealthSensor(CoordinatorEntity, SensorEntity):
    """A–F heuristic over the available efficiency components.

    The state is a letter, so there is no unit or state class. The attribute
    breakdown exposes the score, the per-component scores and the coverage so
    a grade built from one signal is never mistaken for a full picture.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:heart-pulse"

    def __init__(
        self,
        efficiency_coordinator: QvantumEfficiencyCoordinator,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(efficiency_coordinator)
        self._metric_key = _EFFICIENCY_HEALTH_KEY
        self._attr_translation_key = _EFFICIENCY_HEALTH_KEY
        self._attr_unique_id = (
            f"qvantum_{_EFFICIENCY_HEALTH_KEY}_{resolve_device_id(device)}"
        )
        self._attr_device_info = device
        self._attr_entity_registry_enabled_default = enabled_by_default

    @property
    def suggested_object_id(self) -> str | None:
        """Stable English slug; translated names must not move entity IDs."""
        return _EFFICIENCY_HEALTH_KEY

    @property
    def native_value(self):
        """Return the letter grade, or None without enough components."""
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        return snapshot.efficiency_health_grade

    @property
    def available(self) -> bool:
        """Only meaningful once at least one component is available."""
        return super().available and self.native_value is not None

    @property
    def extra_state_attributes(self):
        """Return the score, the component breakdown and the windows it covers.

        The letter is a snapshot, not a property of the house, and the windows
        differ per component: SCOP and the auxiliary share look back 30 days
        while cycling looks back one, so the letter can move a step between
        weeks — or between days — for an unchanged house. Say which window it is
        instead of leaving the reader to guess from the swings.
        """
        snapshot = self.coordinator.data
        if snapshot is None:
            return None
        return {
            "score": (
                None
                if snapshot.efficiency_health_score is None
                else round(snapshot.efficiency_health_score, 3)
            ),
            "coverage": round(snapshot.efficiency_health_coverage, 2),
            "components": dict(snapshot.efficiency_health_components),
            "window_days": {
                "scop": SCOP_WINDOW_DAYS,
                "aux_share": SCOP_WINDOW_DAYS,
                "cycling": CYCLING_WINDOW_DAYS,
            },
            "attribution": (
                "heuristic; missing components are excluded from the score; "
                f"SCOP and auxiliary heat cover {SCOP_WINDOW_DAYS} days and "
                f"cycling {CYCLING_WINDOW_DAYS}, so a letter can move a step "
                "between weeks for an unchanged house"
            ),
        }


class QvantumDiagnosticEntity(QvantumBaseSensorEntity):
    """Sensor for diagnostic."""

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(coordinator, metric_key, device, enabled_by_default)
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if "latency" in metric_key:
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = "ms"


class QvantumTimerEntity(QvantumBaseSensorEntity):
    """Sensor for tap water timer."""

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(coordinator, metric_key, device, enabled_by_default)
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self):
        """Get metric from API data."""
        epoch = self._values.get(self._metric_key)
        if epoch is None or epoch <= 0:
            return None
        return datetime.fromtimestamp(epoch, tz=UTC)

    @property
    def available(self):
        """Check if data is available."""
        val = self._values.get(self._metric_key)
        return super().available and val is not None and val > 0


class QvantumAccessExpireEntity(QvantumEntity, SensorEntity):
    """Sensor for access expiration."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(
        self,
        coordinator: QvantumMaintenanceCoordinator,
        metric_key: str,
        device: DeviceInfo,
        enabled_by_default: bool,
    ) -> None:
        """Initialize the access expire sensor."""
        super().__init__(coordinator, metric_key, device)
        self._attr_entity_registry_enabled_default = enabled_by_default
        self._attr_translation_key = "expires_at"

    @property
    def native_value(self) -> datetime | None:
        """Get expires_at from access_level data."""
        access_level = (self.coordinator.data or {}).get("access_level") or {}
        expire_at_str = access_level.get(self._metric_key)
        if expire_at_str:
            return dt_utils.parse_datetime(expire_at_str)
        return None

    @property
    def available(self) -> bool:
        """Check if data is available."""
        access_level = (self.coordinator.data or {}).get("access_level") or {}
        return (
            super().available and access_level.get(self._metric_key) is not None
        )


def _should_exclude_metric(metric: str) -> bool:
    """Check if a metric should be excluded from sensor creation."""
    if metric in EXCLUDED_METRIC_NAMES:
        return True
    return any(pattern in metric for pattern in EXCLUDED_METRIC_PATTERNS)


def _get_sensor_type(metric: str) -> type[QvantumBaseSensorEntity]:
    """Map a metric name to a sensor class (ENERGY_METRICS before POWER_METRICS)."""
    if any(pattern in metric for pattern in TEMPERATURE_METRICS):
        return QvantumTemperatureEntity
    elif any(pattern in metric for pattern in ENERGY_METRICS):
        return QvantumEnergyEntity
    elif any(pattern in metric for pattern in POWER_METRICS):
        return QvantumPowerEntity
    elif any(pattern in metric for pattern in CURRENT_METRICS):
        return QvantumCurrentEntity
    elif any(pattern in metric for pattern in PRESSURE_METRICS):
        return QvantumPressureEntity
    else:
        return QvantumBaseSensorEntity


class QvantumFirmwareSensorEntity(QvantumEntity, SensorEntity):
    """Firmware version sensor for Qvantum device."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: QvantumMaintenanceCoordinator,
        firmware_key: str,
        device: DeviceInfo,
        enabled_by_default: bool,
    ) -> None:
        """Initialize the firmware sensor."""
        super().__init__(coordinator, firmware_key, device)
        self.firmware_key = firmware_key
        self._attr_entity_registry_enabled_default = enabled_by_default
        self._attr_translation_key = f"firmware_{firmware_key}"

    @property
    def native_value(self) -> str | None:
        """Return the firmware version."""
        # First try to get from firmware coordinator data (updated every 2 hours)
        if self.coordinator.data and "firmware_versions" in self.coordinator.data:
            firmware_versions = self.coordinator.data.get("firmware_versions", {})
            version = firmware_versions.get(self.firmware_key)
            if version is not None:
                return version

        # Fall back to device metadata from main coordinator (available immediately)
        if (
            self.coordinator.main_coordinator
            and self.coordinator.main_coordinator.data
            and "device" in self.coordinator.main_coordinator.data
        ):
            device_data = self.coordinator.main_coordinator.data["device"]
            device_metadata = device_data.get("device_metadata", {})
            version = device_metadata.get(self.firmware_key)
            if version is not None:
                return version

        return None

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        # Check if firmware coordinator has data
        firmware_available = (
            super().available
            and "firmware_versions" in (self.coordinator.data or {})
            and self.firmware_key
            in (self.coordinator.data or {}).get("firmware_versions", {})
        )

        # Check if main coordinator has device metadata
        device_available = (
            self.coordinator.main_coordinator
            and self.coordinator.main_coordinator.data
            and "device" in self.coordinator.main_coordinator.data
            and self.firmware_key
            in self.coordinator.main_coordinator.data["device"].get(
                "device_metadata", {}
            )
        )

        return firmware_available or device_available


class QvantumDisplayFirmwareEntity(QvantumEntity, SensorEntity):
    """Modbus-only display firmware version (input registers 191-193)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: QvantumDataUpdateCoordinator,
        metric_key: str,
        device: DeviceInfo | dict,
        enabled_by_default: bool = True,
    ) -> None:
        """Initialize the display firmware sensor."""
        super().__init__(coordinator, metric_key, device, enabled_by_default)
        self._attr_translation_key = "firmware_display_fw_version"

    @property
    def native_value(self) -> str | None:
        """Return display firmware from device data, metadata as fallback."""
        device_data = (self.coordinator.data or {}).get("device") or {}
        version = device_data.get("sw_version")
        if version:
            return version
        return (device_data.get("device_metadata") or {}).get("display_fw_version")

    @property
    def available(self) -> bool:
        """Return True when a display firmware version is known."""
        return super().available and self.native_value is not None


class QvantumFirmwareLastCheckSensorEntity(QvantumEntity, SensorEntity):
    """Firmware last check timestamp sensor for Qvantum device."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(
        self,
        coordinator: QvantumMaintenanceCoordinator,
        sensor_key: str,
        device: DeviceInfo,
        enabled_by_default: bool,
    ) -> None:
        """Initialize the firmware last check sensor."""
        super().__init__(coordinator, sensor_key, device)
        self._attr_entity_registry_enabled_default = enabled_by_default
        self._attr_translation_key = sensor_key

    @property
    def native_value(self) -> datetime | None:
        """Return the last firmware check timestamp."""
        if not self.coordinator.data:
            return None
        last_check = self.coordinator.data.get("last_check")
        if last_check:
            return dt_utils.parse_datetime(last_check)
        return None

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return (
            super().available
            and self.coordinator.data is not None
            and "last_check" in self.coordinator.data
        )
