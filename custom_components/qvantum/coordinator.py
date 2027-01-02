"""QvantumDataUpdateCoordinator."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.device_registry import EVENT_DEVICE_REGISTRY_UPDATED
from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from qvantum_client.cloud import QvantumCloudClient
from qvantum_client.constants import alias_heating_curve_settings
from qvantum_client.exceptions import (
    AuthError as APIAuthError,
    RateLimitError as APIRateLimitError,
    TransportError as APIConnectionError,
)
from qvantum_client.modbus import QvantumModbusClient, metric_range
from qvantum_client.models import result_applied
from qvantum_client.protocol import (
    QvantumCloudClientProtocol,
    QvantumModbusClientProtocol,
)

from .calculations import DhwCharge, QvantumCalculationsMixin, _compressor_running
from .const import (
    CONF_EXTERNAL_ROOM_TEMP_ENTITY,
    CONF_MODBUS_SCAN_INTERVAL,
    CONF_MODBUS_TCP,
    CONF_ROOM_SENSOR_OFFSETS,
    CONF_TRANSPORT,
    DEFAULT_DISABLED_HTTP_METRICS,
    DEFAULT_DISABLED_MODBUS_METRICS,
    DEFAULT_ENABLED_HTTP_METRICS,
    DEFAULT_ENABLED_MODBUS_METRICS,
    DEFAULT_MODBUS_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DHW_MODE_EXTRA,
    DHW_MODE_NORMAL,
    DOMAIN,
    EXTERNAL_ROOM_TEMP_EMA_TAU,
    EXTERNAL_ROOM_TEMP_MAX_FEED_INTERVAL,
    FIRMWARE_KEYS,
    HP_STATUS_COOLING,
    HP_STATUS_DEFROSTING,
    HP_STATUS_HEATING,
    HP_STATUS_HOT_WATER,
    HTTP_CLOUD_LOOKUP_TIMEOUT,
    MIN_MODBUS_SCAN_INTERVAL,
    MODBUS_SW_VERSION_REFRESH_INTERVAL,
    REQUIRED_METRICS,
    REQUIRED_MODBUS_METRICS,
    TAP_WATER_CAPACITY_MAPPINGS,
    TRANSPORT_CLOUD,
    TRANSPORT_MODBUS,
    default_metric_creates_entity,
    nearest_tap_water_capacity_level,
)
from .efficiency import (
    COP_WINDOW_MAX_SECONDS,
    CopHeatingWindow,
    heating_ratio_below_floor,
)
from .extra_dhw import ExtraDhwTimer, async_apply_extra_tap_water
from .heating_curve import room_reading_is_plausible
from .house_room import normalized_offset, select_house_room
from .plant_analytics import DhwMeterWindow, HeatingPowerWindow, VentBalanceWindow
from .ventilation import (
    BT15_EFFECT_RETRY_C,
    BT15_HIGH_C,
    BT15_LOW_C,
    BT15_RISE_EPSILON_C,
    DEFROST_SETTLE_SECONDS,
    FAN_HOLD_RETURN_BT15_C,
    FAN_HOLD_RETURN_DWELL_SECONDS,
    FAN_MODEL_MIN_SAMPLES,
    FAN_MODEL_REFIT_SAMPLES,
    FAN_MODEL_REFIT_SECONDS,
    FAN_MODEL_SAMPLE_SPACING_SECONDS,
    FAN_RETURN_BT15_C,
    FAN_RETURN_DWELL_SECONDS,
    FAN_STEP_TRIAL_MAX,
    FAN_STOP_RESTORE_SECONDS,
    VENT_MIN_COVERAGE_SECONDS,
    air_heat_index,
    default_ceiling_pct,
    estimate_fan_step_drop_c,
    estimate_fan_step_effect_c,
    fan_model_append,
    fan_model_valid,
    fan_self_calibration_summary,
    fan_step,
    feed_forward_step,
    fit_fan_bt15_model,
    predict_bt15,
    qe_fan_adapt_allowed,
    qe_fan_adapt_family,
    rpm_effect_tolerance,
    step_effect,
    vent_flow_m3h,
    vent_w_per_k,
)

_LOGGER = logging.getLogger(__name__)


class _FanAdaptStore(Store):
    """Fan-adapt Store with a no-op migration from the pre-model v1 layout.

    The model/samples keys are additive, so v1 data loads unchanged — but a
    version bump without a migrate function raises ``NotImplementedError``
    (hit live on 2026-12-30), and a v2 store must stay readable.
    """

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: Any
    ) -> Any:
        if old_major_version in (1, 2):
            return old_data
        raise NotImplementedError

#: Minimum seconds between COP snapshot writes. The figures change every poll,
#: so the store is throttled directly instead of waiting for a quiet period.
COP_PERSIST_INTERVAL_SECONDS = 300.0

#: The COP window is persisted with the snapshot so a restart does not empty
#: it. The stored copy is resampled to this interval to keep the payload small:
#: the sums are exact at any resolution (counter deltas telescope), and only the
#: mode/compressor attribution at a bucket boundary moves, by at most this much.
#: The oldest and newest samples are always kept, so the span is preserved.
COP_HISTORY_PERSIST_SECONDS = 120.0

#: Held COP figures, keyed by the canonical metric name.
_COP_KEYS = ("cop_heating", "cop_dhw")

# Cap a Retry-After backoff so a hostile/huge value cannot park the poller
# for hours; a successful poll restores the configured interval.
_MAX_RATE_LIMIT_BACKOFF_SECONDS = 3600

_COMPRESSOR_TO_HP_STATUS_MAP = {
    2: HP_STATUS_HEATING,   # Heating → Heating
    3: HP_STATUS_COOLING,   # Cooling → Cooling
    4: HP_STATUS_HOT_WATER, # Hot water → Hot water
    5: HP_STATUS_HOT_WATER, # Hot water (alias) → Hot water
    6: HP_STATUS_HEATING,   # Heating (alias) → Heating
    7: HP_STATUS_COOLING,   # Cooling (alias) → Cooling
    8: HP_STATUS_HOT_WATER, # Hot water (alias) → Hot water
    9: HP_STATUS_DEFROSTING,  # Defrost DHW passive → Defrosting
    10: HP_STATUS_DEFROSTING, # Defrost heating passive → Defrosting
    11: HP_STATUS_HOT_WATER,  # Pool → Hot water
    12: HP_STATUS_HOT_WATER,  # Pool (alias) → Hot water
    13: HP_STATUS_DEFROSTING, # Defrost pool passive → Defrosting
}


async def handle_setting_update_response(
    api_response: dict[str, Any] | None,
    coordinator: QvantumDataUpdateCoordinator,
    data_section: str | None,
    key: str | None,
    value: Any,
    extra_updates: dict[str, Any] | None = None,
) -> bool:
    """Handle API response for setting updates and update coordinator data if successful."""
    if result_applied(api_response) and data_section and key is not None:
        section = coordinator.data.get(data_section)
        section[key] = value
        if extra_updates:
            section.update(extra_updates)
        if key == "extra_tap_water":
            _apply_extra_dhw_tap_stop(coordinator, section, value)
            # map_operation_mode prefers dhw_mode; keep it aligned with Extra on/off
            # so water_heater updates immediately (button/switch writers).
            if isinstance(section, dict) and "dhw_mode" in section:
                section["dhw_mode"] = (
                    DHW_MODE_EXTRA if _is_extra_dhw_on(value) else DHW_MODE_NORMAL
                )
        # async_set_updated_data is a synchronous method despite the name
        coordinator.async_set_updated_data(coordinator.data)
        return True
    return False


async def async_apply_setting(
    coordinator: QvantumDataUpdateCoordinator,
    *,
    response: dict[str, Any] | None,
    key: str,
    value: Any,
    extra_updates: dict[str, Any] | None = None,
) -> bool:
    """Optimistically apply a confirmed setting write to coordinator data.

    Entities call this after a write instead of repeating the ``APPLIED``
    check: ``values[key]`` and ``extra_updates`` (for settings that must move
    together, e.g. the SmartControl modes) are only applied when the
    transport confirmed the write.
    """
    return await handle_setting_update_response(
        response, coordinator, "values", key, value, extra_updates=extra_updates
    )


def _is_extra_dhw_on(value: Any) -> bool:
    """Return True when extra DHW is active (holding 53 Extra, or on/True)."""
    return value in ("on", True, DHW_MODE_EXTRA)


def _apply_extra_dhw_tap_stop(coordinator: Any, section: Any, extra_value: Any) -> None:
    """Keep the extra-DHW timer sensor in sync with an optimistic extra DHW write."""
    if not isinstance(section, dict):
        return
    if extra_value in ("off", False, 0):
        section.pop("tap_stop", None)
        return
    if not _is_extra_dhw_on(extra_value):
        return
    restore_at = getattr(getattr(coordinator, "extra_dhw", None), "restore_at", None)
    if isinstance(restore_at, (int, float)):
        section["tap_stop"] = int(restore_at)
    elif restore_at is None:
        section.pop("tap_stop", None)


def _firmware_metadata_from_sw_version(sw_version: str | None) -> dict:
    """Parse DeviceInfo sw_version (display/cc/inv) back into metadata keys."""
    if not sw_version:
        return {}
    parts = str(sw_version).split("/")
    metadata = {}
    # A short or long version string is the pump's business, not an error:
    # pair what is there and let the missing keys stay unset.
    for key, part in zip(FIRMWARE_KEYS, parts, strict=False):
        if not part or part == "None":
            continue
        metadata[key] = part
    return metadata


def transport_kind(coordinator: Any) -> str:
    """Return the coordinator's transport: ``cloud`` or ``modbus``.

    Platform code needs two different questions answered — "is this the cloud"
    (a curated payload and no canonical settings writes) and "does this carry
    the full payload" — and reading ``modbus_enabled`` as "not cloud" answers
    neither once a third transport exists. A module function rather than a
    property because the test suite drives the platforms with a bare
    ``MagicMock`` coordinator, where a property would answer with another mock.
    """
    transport = getattr(coordinator, "transport", None)
    if transport in (TRANSPORT_CLOUD, TRANSPORT_MODBUS):
        return str(transport)
    # Test harness and partial setups: derive from the Modbus flag, which is
    # what every caller used before there was a transport field.
    enabled = bool(getattr(coordinator, "modbus_enabled", False))
    return TRANSPORT_MODBUS if enabled else TRANSPORT_CLOUD


def is_cloud(coordinator: Any) -> bool:
    """True only for the cloud transport."""
    return transport_kind(coordinator) == TRANSPORT_CLOUD


def is_full_payload(coordinator: Any) -> bool:
    """True for the transports that carry every metric and canonical setting."""
    return transport_kind(coordinator) != TRANSPORT_CLOUD


#: Cloud write access level that means "service tech": the account may change
#: the pump's own settings, which is what `elevate_access` grants.
CLOUD_WRITE_ACCESS_LEVEL = 20


def cloud_write_access(coordinator: Any) -> bool:
    """Whether the cloud account may write to this device.

    The cloud's settings writes require an elevated ("Remote Service") account;
    a plain user gets 403. The maintenance coordinator carries the level, so the
    answer is a property of that data, not of the client.
    """
    config_entry = getattr(coordinator, "config_entry", None)
    runtime = getattr(config_entry, "runtime_data", None)
    maintenance = getattr(runtime, "maintenance_coordinator", None)
    if maintenance is None:
        return False
    data = maintenance.data
    if not data:
        return False
    access_level = data.get("access_level")
    if not isinstance(access_level, dict):
        return False
    return int(access_level.get("writeAccessLevel", 0)) >= CLOUD_WRITE_ACCESS_LEVEL


def resolve_transport(config_entry: Any) -> str:
    """Return the entry's transport: ``cloud`` or ``modbus``.

    Only transports that exist are honoured, and only a flow that builds the
    matching client may write ``CONF_TRANSPORT`` — an entry claiming one there is
    no client for would get the wrong one and the platforms would then create the
    wrong entity set. Anything else falls back to ``CONF_MODBUS_TCP``, which is
    what every entry had before.

    A module function rather than only a staticmethod on the coordinator: the
    suite patches ``QvantumDataUpdateCoordinator`` wholesale in the setup tests,
    and a static call on the patched class answers with a mock.
    """
    options = getattr(config_entry, "options", None) or {}
    data = getattr(config_entry, "data", None) or {}
    explicit = options.get(CONF_TRANSPORT, data.get(CONF_TRANSPORT))
    if explicit in (TRANSPORT_CLOUD, TRANSPORT_MODBUS):
        return str(explicit)
    enabled = bool(options.get(CONF_MODBUS_TCP, data.get(CONF_MODBUS_TCP, False)))
    return TRANSPORT_MODBUS if enabled else TRANSPORT_CLOUD


def write_access(coordinator: Any) -> bool:
    """Whether the coordinator's transport may write settings right now."""
    if is_cloud(coordinator):
        return cloud_write_access(coordinator)
    client = getattr(coordinator, "client", None)
    return bool(getattr(client, "writable", False))


class QvantumDataUpdateCoordinator(QvantumCalculationsMixin, DataUpdateCoordinator):
    """Qvantum coordinator."""

    @staticmethod
    def resolve_transport(config_entry: ConfigEntry) -> str:
        """Return the entry's transport (see the module function)."""
        return resolve_transport(config_entry)

    @staticmethod
    def resolve_poll_interval(config_entry: ConfigEntry) -> tuple[bool, int]:
        """Return (modbus_enabled, poll_interval_seconds) from a config entry."""
        modbus_enabled = (
            QvantumDataUpdateCoordinator.resolve_transport(config_entry)
            == TRANSPORT_MODBUS
        )
        if not modbus_enabled:
            poll_interval = config_entry.options.get(
                CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
            )
            try:
                return False, int(poll_interval)
            except (TypeError, ValueError):
                return False, DEFAULT_SCAN_INTERVAL

        # Dedicated Modbus interval. Falls back to the historical 15s default
        # when unset. Enforce a sensible minimum.
        modbus_interval = config_entry.options.get(
            CONF_MODBUS_SCAN_INTERVAL, DEFAULT_MODBUS_SCAN_INTERVAL
        )
        try:
            modbus_interval = int(modbus_interval)
        except (TypeError, ValueError):
            modbus_interval = DEFAULT_MODBUS_SCAN_INTERVAL
        return True, max(modbus_interval, MIN_MODBUS_SCAN_INTERVAL)

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        *,
        client: QvantumCloudClientProtocol | QvantumModbusClientProtocol,
        extra_dhw: ExtraDhwTimer | None = None,
    ) -> None:
        """Initialize coordinator."""
        self.transport = self.resolve_transport(config_entry)
        self.modbus_enabled, self.poll_interval = self.resolve_poll_interval(
            config_entry
        )

        self.client: QvantumCloudClientProtocol | QvantumModbusClientProtocol = client
        self.extra_dhw = extra_dhw
        self._config_entry = config_entry
        self._device = None
        # Away DHW lowering borrows the tap-water pair: while the pump holds
        # our shifted pair, the capacity is derived from the original pair so
        # the entity neither reads unknown nor raises the unmapped repair issue.
        self._tap_water_pair_override: dict[str, tuple[int, int]] | None = None
        self._sw_version_refreshed_at: float | None = None
        self._last_heatingenergy: float | None = None
        self._last_heatingenergy_time: datetime | None = None
        # Cumulative energy counters from the previous poll, for instantaneous COP.
        self._last_cop_energies: dict[str, float] | None = None
        # Rolling window of (timestamp, counters, hp_status, bt30, dhwdemand,
        # additiondemand, additiondhwdemand, bt11, compressor_running) samples
        # for the COP ratios; the kWh counters advance in 0.1 kWh steps, so one
        # poll is not a measurement, the mode and the demand flags decide which
        # electrical energy is heating, the tank temperature recovers DHW
        # production, the supply temperature is the circuit side of the
        # buffer/circuit gap recorded beside a low heating ratio, and the
        # running flag keeps a defrost stop out of the heating-time evidence
        # (the mode stays Heating while the compressor is at 0 rpm).
        self._cop_resume_pending = False
        self._cop_history: deque[
            tuple[
                datetime,
                dict[str, float],
                int | None,
                float | None,
                bool,
                bool,
                bool,
                float | None,
                bool,
            ]
        ] = deque()
        # Electrical energy the split could not attribute to either mode since
        # this process started (an element step with no demand flag, or a
        # compressor step that landed while the pump reports idle). It is left
        # out of both COP ratios, so it is counted here to be visible in a
        # support dump instead of vanishing.
        self._cop_unattributed_kwh = 0.0
        # Electrical input the mode split attributed to hot water since this
        # counter was created, and the element's share of it. The pump has no
        # meter for charging the tank — ``dhwenergy`` meters the *draw* on the
        # secondary side, so it reads zero while a charge runs — which left the
        # charging electricity invisible in both the heating and the DHW
        # figure. Persisted, because a ``total_increasing`` sensor that restarts
        # at zero reads as a counter reset in the statistics.
        self._dhw_charge_electrical_kwh = 0.0
        self._dhw_charge_element_kwh = 0.0
        # Defrosts completed since this counter was created, counted on the
        # falling edge of input 67. The pump reports no defrost counter, and the
        # flag is a binary_sensor without long-term statistics, so before this
        # the count existed only while raw states were retained (~10 days) —
        # which is why a past winter's defrosts could not be recovered: two
        # frozen-hour proxies calibrated against 11 days of truth found 15 of
        # 264. Persisted for the same reason as the charge counters.
        self._defrost_count = 0
        # Last observed state of the flag. None means "no reading since the last
        # gap", so a value that reappears does not count a defrost it cannot see.
        self._defrost_flag_last: bool | None = None
        # The open DHW charge segment (baseline tank, accumulated draw and
        # electrical input), or None when no charge is running.
        self._dhw_charge: DhwCharge | None = None
        # Poll-resolution flow × ΔT integral next to the metered DHW counter.
        # The interval is only known here, so the comparison is built per poll
        # rather than from hourly means (see DhwMeterWindow). Persisted with
        # the COP snapshot so a restart does not blank a week-long window.
        self._dhw_meter = DhwMeterWindow()
        # Rolling space-heating output for the adaptive curve's load term.
        # Persisted with the COP snapshot: a restart resumes the evidence it
        # already has instead of waiting the coverage gate out, and the gap
        # across the outage is never booked as an observed interval.
        self._heating_power_mean = HeatingPowerWindow()
        # The same window, for the compressor's electrical input. The load term's
        # guard compares a mean with a mean: against an instantaneous reading a
        # cycling pump looks like it sits at a fraction of its own input, which is
        # exactly the state the guard must not mistake for a bad counter.
        self._compressor_power_mean = HeatingPowerWindow()
        # The evaporator's air-side temperature drop, over the same intervals:
        # with the two power means it makes the air-side contribution
        # `(P_thermal − P_elec) / P_elec` computable per installation, which is
        # the only way to spot a pump that is starved of air from a pool row.
        self._air_delta_mean = HeatingPowerWindow()
        # Steady-heating evaporator heat balance for the ventilation-flow
        # estimate (signed residual energy and air-side drop on consecutive
        # eligible polls only). Evaluation data; never read by fan_step.
        self._vent_balance = VentBalanceWindow()
        self._vent_last_sample: tuple | None = None
        self._vent_defrost_was_active = False
        self._vent_defrost_off_ts: float | None = None
        # Adaptive-fan duty over the last 24 hourly buckets: active seconds
        # (compressor running in heating/DHW with regulation active) and
        # seconds above the commissioned base. Persisted with the COP snapshot.
        self._fan_adapt_duty: dict[int, list[float]] = {}
        self._fan_adapt_duty_last_mono: float | None = None
        self._fan_adapt_duty_prev_active: bool = False
        # Effective tank volume identified from element-only charges; None until
        # one has been measured, and persisted with the COP snapshot.
        self._dhw_tank_liters: float | None = None
        # Last published COP figures, held while the current window is too small.
        self._cop_last: dict[str, float | None] = {}
        # Per-figure computation time. Persisted and restored with the values so
        # a restart does not blank a figure that is merely waiting for a new
        # measurable window; the sensor exposes the age as an attribute.
        self._cop_last_times: dict[str, datetime] = {}
        # The interval the current heating COP was read over: one hour when it
        # cleared the quantisation floors, longer when it had to stretch to
        # them. Recomputed from the persisted history on the first poll after a
        # restart, and reported on the sensor so a held figure says how far
        # short of the floors its hour fell.
        self._cop_heating_window: CopHeatingWindow | None = None
        self._last_persisted_cop_state: tuple | None = None
        # Below the interval so the first snapshot always writes, even when the
        # host (and thus the monotonic clock) has just booted.
        self._last_cop_persist_at: float = -COP_PERSIST_INTERVAL_SECONDS
        self._cop_store: Store = Store(
            hass, 1, f"{DOMAIN}.cop.{config_entry.entry_id}"
        )
        self._last_shower_cold_temp: float | None = None
        self._last_shower_flow_lpm: float | None = None
        self._last_shower_temp_c: float | None = (
            None  # EMA of observed shower outlet temperature (bt34)
        )
        self._last_shower_duration_min: float | None = (
            None  # EMA of observed shower duration
        )
        self._shower_start_time: datetime | None = (
            None  # Timestamp when current flow event started
        )
        self._shower_pause_time: datetime | None = (
            None  # Timestamp when flow last stopped (used for session continuation gap)
        )
        self._session_dhw_reheating: bool = False
        self._session_started_with_reheating: bool = (
            False  # True if DHW reheating was already active when this session started
        )
        self._session_active_flow_duration_sec: float | None = (
            None  # cumulative active-flow time within current session; None until first session starts
        )
        self._last_active_flow_sample_time: datetime | None = None
        self._flow_rolling_buffer: list = []  # [(timestamp, flow, cold)] within 60-second window
        self._shower_event_samples: list = []  # [(timestamp, flow, cold, outlet_temp)] for current event
        self._shower_event_history: list = []  # Last 10 completed shower events
        self._last_tap_water_cap: float | None = None
        self._last_published_tap_water_cap: float | None = None
        self._last_published_tap_water_minutes: int | None = None
        self._tap_water_cap_zero_mode: bool = False
        self._tap_water_cap_reheating_floor_mode: bool = False
        self._tap_water_cap_start_time: datetime | None = None
        self._last_persisted_dhw_state: tuple | None = None
        self._dhw_store: Store = Store(
            hass, 1, f"{DOMAIN}.dhw_ema.{config_entry.entry_id}"
        )
        self._device_store: Store = Store(
            hass, 1, f"{DOMAIN}.device.{config_entry.entry_id}"
        )
        self._fan_adapt_store: Store = _FanAdaptStore(
            hass, 2, f"{DOMAIN}.fan_adapt.{config_entry.entry_id}"
        )
        self._fan_adapt_enabled: bool = False
        self._fan_adapt_base_pct: int | None = None
        self._fan_adapt_ceiling_pct: int | None = None
        self._fan_adapt_last_write_ts: float | None = None
        self._fan_adapt_last_written_pct: int | None = None
        self._fan_adapt_last_up_bt15: float | None = None
        self._fan_adapt_last_up_q: float | None = None
        self._fan_adapt_last_up_rpm: float | None = None
        self._fan_adapt_last_up_flow_basis: str | None = None
        self._fan_adapt_last_up_pct: int | None = None
        self._fan_adapt_revert_recorded: bool = False
        self._fan_adapt_step_trials: list = []
        self._fan_adapt_step_effect_info: dict | None = None
        self._fan_adapt_prev_bt15: float | None = None
        self._fan_adapt_defrost_was_active: bool = False
        self._fan_adapt_defrost_off_ts: float | None = None
        self._fan_adapt_stopped_since: float | None = None
        self._fan_adapt_return_since: float | None = None
        self._fan_adapt_hold_return_since: float | None = None
        self._fan_adapt_restore_pending: bool = False
        self._fan_adapt_model: dict | None = None
        self._fan_adapt_samples: list = []
        self._fan_adapt_model_new_samples: int = 0
        self._fan_adapt_model_last: dict | None = None
        self._store_account_mismatch = False

        # External room temperature feed (Modbus holding 14). The EMA smooths
        # the configured HA sensor; `_external_room_*` fields are telemetry for
        # diagnostics only. The feed runs on its own timer, independent of the
        # poll cadence.
        self._external_room_ema_value: float | None = None
        self._external_room_ema_ts: float | None = None
        self._external_room_last_value: float | None = None
        self._external_room_last_write_ts: str | None = None
        self._external_room_write_errors: int = 0
        #: True when the configured source is one of our own entities, i.e. the
        #: feed would write its own register back. Surfaced in diagnostics so a
        #: frozen register is explainable instead of mysterious.
        self._external_room_feed_self_reference: bool = False
        #: Multi-room feed: sensors skipped because this integration owns them.
        self._room_sensor_self_reference: set[str] = set()
        #: Diagnostics snapshot of the last multi-room selection.
        self._house_room_selection: dict[str, object] | None = None
        self._external_room_feed_unsub: Callable[[], None] | None = None

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} ({config_entry.unique_id})",
            update_method=self.async_update_data,
            update_interval=timedelta(seconds=self.poll_interval),
        )

        # Enabled metrics only change when the registries change (user toggles
        # an entity, a device appears, ...). The first poll runs before the
        # entity registration events, which immediately invalidate the entry.
        self._enabled_metrics_cache: dict[str, list[str]] = {}
        # Registry events are global; remember which ids belong to this entry
        # so a removal (already gone from the registry) can still be matched.
        self._known_entity_ids: set[str] = set()
        self._known_device_ids: set[str] = set()
        for event_type in (
            EVENT_ENTITY_REGISTRY_UPDATED,
            EVENT_DEVICE_REGISTRY_UPDATED,
        ):
            config_entry.async_on_unload(
                hass.bus.async_listen(event_type, self._handle_registry_updated)
            )

    def apply_poll_interval(self, config_entry: ConfigEntry) -> bool:
        """Apply poll-interval options in place without tearing down the entry.

        Returns True when the interval changed. Does not change Modbus
        enablement; callers must reload when transport settings change.
        """
        _, poll_interval = self.resolve_poll_interval(config_entry)
        if poll_interval == self.poll_interval:
            return False

        self.poll_interval = poll_interval
        # DataUpdateCoordinator reschedules when update_interval is assigned.
        self.update_interval = timedelta(seconds=poll_interval)
        _LOGGER.debug(
            "Updated poll interval to %ss for %s",
            poll_interval,
            self.name,
        )
        return True

    def _apply_rate_limit_backoff(self, retry_after: float | None) -> None:
        """Temporarily widen the poll interval while the API throttles us."""
        if not retry_after or retry_after <= self.poll_interval:
            return
        seconds = min(float(retry_after), _MAX_RATE_LIMIT_BACKOFF_SECONDS)
        current = getattr(self, "update_interval", None)
        current_seconds = current.total_seconds() if current else 0.0
        if current_seconds >= seconds:
            return
        self.update_interval = timedelta(seconds=seconds)
        _LOGGER.debug("Rate limited; backing off poll to %ss", seconds)

    def _restore_poll_interval(self) -> None:
        """Restore the configured interval after a throttled period."""
        desired = timedelta(seconds=self.poll_interval)
        if getattr(self, "update_interval", None) != desired:
            self.update_interval = desired

    async def async_set_extra_tap_water(self, device_id: str | int, minutes: int):
        """Write extra DHW and arm or clear the local restore timer."""
        return await async_apply_extra_tap_water(
            self.client, self.extra_dhw, device_id, minutes
        )

    @property
    def tap_water_pair_override(self) -> dict[str, tuple[int, int]] | None:
        """The away-DHW pair override in effect, for entity attributes."""
        override = getattr(self, "_tap_water_pair_override", None)
        if not override:
            return None
        return {
            "original_pair": override["original_pair"],
            "applied_pair": override["applied_pair"],
        }

    def tap_water_capacity_pair(
        self, values: dict[str, Any] | None = None
    ) -> tuple[Any, Any]:
        """The pair the capacity level is judged against.

        Normally the pair the pump reports. While the adaptive curve's away
        hold is lowering it, the borrowed original pair is what the level and
        the repair-issue check describe: the user did not change capacity.
        """
        data = getattr(self, "data", None)
        source = (
            data.get("values")
            if values is None and isinstance(data, dict)
            else values
        )
        source = source if isinstance(source, dict) else {}
        pair = (source.get("tap_water_start"), source.get("tap_water_stop"))
        override = getattr(self, "_tap_water_pair_override", None)
        if override and pair == override.get("applied_pair"):
            return override["original_pair"]
        return pair

    def set_tap_water_pair_override(
        self,
        original_pair: tuple[int, int] | None,
        applied_pair: tuple[int, int] | None = None,
    ) -> None:
        """Register (or clear) the away-DHW pair override and re-sync the issue."""
        if original_pair is None or applied_pair is None:
            self._tap_water_pair_override = None
        else:
            self._tap_water_pair_override = {
                "original_pair": (int(original_pair[0]), int(original_pair[1])),
                "applied_pair": (int(applied_pair[0]), int(applied_pair[1])),
            }
        data = getattr(self, "data", None)
        data = data if isinstance(data, dict) else None
        values = data.get("values") if data is not None else None
        if isinstance(values, dict):
            self._derive_tap_water_capacity(values)
            self._async_sync_tap_water_capacity_issue()

    async def async_set_tap_water(self, start: int, stop: int) -> bool:
        """Write the normal tap-water pair on the active transport.

        Returns True only when the transport confirmed the write; the
        optimistic update is applied only then (the cloud poll can lag a PATCH).
        """
        device_id = self.device_id
        if not device_id:
            _LOGGER.warning("Tap-water write skipped: no pump device id")
            return False
        try:
            response = await self.client.set_tap_water(
                device_id, start=int(start), stop=int(stop)
            )
        except Exception as err:
            _LOGGER.warning("Tap-water write %s/%s failed: %s", start, stop, err)
            return False
        if not result_applied(response):
            _LOGGER.warning("Tap-water write %s/%s was not applied: %s", start, stop, response)
            return False
        await handle_setting_update_response(
            response,
            self,
            "values",
            "tap_water_start",
            int(start),
            extra_updates={"tap_water_stop": int(stop)},
        )
        return True

    async def async_set_indoor_temperature_offset(self, value: int) -> bool:
        """Write the heating-curve parallel offset (holding 15).

        Shared by the number entity and the away hold; returns True only when
        the transport confirmed the write, so the optimistic values update is
        applied only then.
        """
        device_id = self.device_id
        if not device_id:
            _LOGGER.warning("Indoor offset write skipped: no pump device id")
            return False
        offset = int(round(float(value)))
        try:
            response = await self.client.set_indoor_temperature_offset(
                device_id, offset
            )
        except Exception as err:
            _LOGGER.warning("Indoor offset write %s failed: %s", offset, err)
            return False
        if not result_applied(response):
            _LOGGER.warning(
                "Indoor offset write %s was not applied: %s", offset, response
            )
            return False
        await handle_setting_update_response(
            response,
            self,
            "values",
            "indoor_temperature_offset",
            offset,
        )
        return True

    async def async_write_metric(self, device_id: str, metric_key: str, value: Any):
        """Write a holding field by canonical name (Modbus only)."""
        if not isinstance(self.client, QvantumModbusClient):
            raise HomeAssistantError(
                f"{metric_key} writes require a Modbus client"
            )
        if not self.client.writable:
            raise HomeAssistantError(
                "Modbus writing is disabled. Turn on writing via Modbus in the integration options."
            )
        return await self.client.write_metric(device_id, metric_key, value)

    async def async_set_smartcontrol(self, device_id: str, sh: int, dhw: int):
        """Write SmartControl modes (cloud only)."""
        if not isinstance(self.client, QvantumCloudClient):
            raise HomeAssistantError("use_adaptive writes require a cloud client")
        return await self.client.set_smartcontrol(device_id, sh, dhw)

    async def async_elevate_access(self, device_id: str):
        """Elevate cloud write access. No-op when the transport is Modbus."""
        if not isinstance(self.client, QvantumCloudClient):
            return None
        return await self.client.elevate_access(device_id)

    async def async_restore_dhw_state(self) -> None:
        """Restore DHW EMA snapshot from persistent storage after a restart.

        Errors (corrupted JSON, I/O failures) are caught and logged so that a
        bad store file never prevents the integration from loading — the EMA
        simply starts fresh from its defaults.
        """
        try:
            data = await self._dhw_store.async_load()
        except Exception:
            _LOGGER.warning(
                "Failed to load DHW EMA state from storage; starting with defaults",
                exc_info=True,
            )
            return
        if isinstance(data, dict):
            self._last_shower_cold_temp = self._coerce_store_number(
                data.get("cold_temp")
            )
            self._last_shower_flow_lpm = self._coerce_store_number(
                data.get("flow_lpm"), positive=True
            )
            self._last_shower_temp_c = self._coerce_store_number(
                data.get("shower_temp")
            )
            self._last_shower_duration_min = self._coerce_store_number(
                data.get("shower_duration"), positive=True
            )
            self._last_tap_water_cap = self._coerce_store_number(
                data.get("tap_water_cap")
            )
            self._last_published_tap_water_cap = self._coerce_store_number(
                data.get("published_cap")
            )
            self._last_published_tap_water_minutes = self._coerce_store_number(
                data.get("published_minutes")
            )
            _LOGGER.debug(
                "Restored DHW EMA state: cold=%.1f°C, flow=%.1f L/min, shower_temp=%.1f°C, dur=%.1f min, cap=%.2f showers",
                self._last_shower_cold_temp or 0.0,
                self._last_shower_flow_lpm or 0.0,
                self._last_shower_temp_c or 0.0,
                self._last_shower_duration_min or 0.0,
                self._last_tap_water_cap or 0.0,
            )

    # -- Adaptive fan regulation (QE only; see ventilation.py) --

    @property
    def fan_adapt_enabled(self) -> bool:
        """Whether adaptive fan regulation is switched on."""
        return self._fan_adapt_enabled

    @property
    def fan_adapt_base_pct(self) -> int | None:
        """Commissioned fan speed captured when regulation was enabled."""
        return self._fan_adapt_base_pct

    def fan_adapt_model_summary(self) -> dict[str, Any]:
        """Model health for the summary export (schema 36 plant.fan_adapt)."""
        model = self._fan_adapt_model
        if not isinstance(model, dict):
            return {"valid": False, "n": None, "residual_sd": None, "r2": None}
        return {
            "valid": fan_model_valid(model, time.time()),
            "n": model.get("n"),
            "residual_sd": model.get("residual_sd"),
            "r2": model.get("r2"),
        }

    def fan_adapt_self_calibration_summary(self) -> dict[str, Any]:
        """Self-calibration state for the summary export (schema 37)."""
        return fan_self_calibration_summary(
            self._fan_adapt_step_trials,
            self._fan_adapt_step_effect_info,
            self._fan_adapt_model,
            time.time(),
        )

    def fan_adapt_vent_summary(self) -> dict[str, Any]:
        """Estimated ventilation flow/loss from the steady-heating balance."""
        now_ts = time.time()
        coverage = self._vent_balance.coverage_seconds(now_ts)
        empty = {
            "flow_m3h": None,
            "vent_w_per_k": None,
            "delta_k": None,
            "coverage_h": None,
        }
        if coverage < VENT_MIN_COVERAGE_SECONDS:
            return empty
        residual_w = self._vent_balance.mean_residual_w(now_ts)
        delta_k = self._vent_balance.mean_delta_k(now_ts)
        flow = vent_flow_m3h(residual_w, delta_k)
        if flow is None or delta_k is None:
            return empty
        loss = vent_w_per_k(flow)
        return {
            "flow_m3h": round(flow, 1),
            "vent_w_per_k": round(loss, 1) if loss is not None else None,
            "delta_k": round(delta_k, 2),
            "coverage_h": round(coverage / 3600.0, 2),
        }

    def _prune_fan_adapt_duty(self, now_ts: float) -> None:
        cutoff = int(now_ts // 3600) * 3600 - 23 * 3600
        for hour in [h for h in self._fan_adapt_duty if h < cutoff]:
            del self._fan_adapt_duty[hour]

    def _fan_adapt_duty_rows(self) -> list[list[float]]:
        return [
            [float(hour), round(slot[0], 3), round(slot[1], 3)]
            for hour, slot in sorted(self._fan_adapt_duty.items())
        ]

    def _restore_fan_adapt_duty(self, rows: object) -> None:
        duty: dict[int, list[float]] = {}
        if isinstance(rows, (list, tuple)):
            for row in rows:
                if not isinstance(row, (list, tuple)) or len(row) != 3:
                    continue
                hour, active, above = row
                if any(
                    isinstance(v, bool) or not isinstance(v, (int, float))
                    for v in (hour, active, above)
                ):
                    continue
                if active < 0 or above < 0:
                    continue
                key = int(hour // 3600) * 3600
                slot = duty.setdefault(key, [0.0, 0.0])
                slot[0] += float(active)
                slot[1] += min(float(above), slot[0])
        now_ts = time.time()
        current_hour = int(now_ts // 3600) * 3600
        self._fan_adapt_duty = {
            hour: slot for hour, slot in duty.items() if hour <= current_hour + 3600
        }
        self._prune_fan_adapt_duty(now_ts)

    def fan_adapt_duty_summary(self) -> dict[str, float]:
        """Active minutes and minutes above the base over the 24 h buckets."""
        self._prune_fan_adapt_duty(time.time())
        active = sum(slot[0] for slot in self._fan_adapt_duty.values())
        above = sum(slot[1] for slot in self._fan_adapt_duty.values())
        return {
            "active_min_24h": round(active / 60.0, 1),
            "above_base_min_24h": round(above / 60.0, 1),
        }

    def _fan_adapt_allowed_for(self, values: Mapping[str, Any]) -> bool:
        model = self._device.get("model") if isinstance(self._device, dict) else None
        return qe_fan_adapt_allowed(model, values, curated_payload=is_cloud(self))

    def _fan_adapt_family_for(self, values: Mapping[str, Any]) -> bool:
        model = self._device.get("model") if isinstance(self._device, dict) else None
        return qe_fan_adapt_family(model, values, curated_payload=is_cloud(self))

    def fan_adapt_allowed(self) -> bool:
        """QE-only gate for the fan-adapt entities (see ventilation.py)."""
        values = (self.data or {}).get("values", {}) if self.data else {}
        return self._fan_adapt_allowed_for(values)

    def _fan_pct_from_values(self, values: Mapping[str, Any]) -> int | None:
        value = values.get("fan_speed_2")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return int(round(float(value)))

    @staticmethod
    def _fan_pct_from_store(value: object) -> int | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        pct = int(round(float(value)))
        return pct if 0 <= pct <= 100 else None

    def _fan_adapt_effective_base_pct(self) -> int | None:
        if self._fan_adapt_base_pct is not None:
            return self._fan_adapt_base_pct
        values = (self.data or {}).get("values", {}) if self.data else {}
        return self._fan_pct_from_values(values)

    @property
    def fan_adapt_ceiling_setting_pct(self) -> int | None:
        """The persisted user ceiling, or ``None`` when never set (super default applies)."""
        return self._fan_adapt_ceiling_pct

    @property
    def fan_adapt_ceiling_pct(self) -> int:
        """Effective ceiling: the persisted user value, else the default for the base."""
        if self._fan_adapt_ceiling_pct is not None:
            return self._fan_adapt_ceiling_pct
        base = self._fan_adapt_effective_base_pct()
        return default_ceiling_pct(base) if base is not None else 90

    async def async_restore_fan_adapt_state(self) -> None:
        """Restore adaptive fan state from storage after a restart.

        Errors (corrupted JSON, I/O failures) are caught and logged so that a
        bad store file never prevents the integration from loading — the
        regulation simply starts disabled from its defaults.
        """
        try:
            data = await self._fan_adapt_store.async_load()
        except Exception:
            _LOGGER.warning(
                "Failed to load fan adapt state from storage; starting with defaults",
                exc_info=True,
            )
            return
        if not isinstance(data, dict):
            return
        self._fan_adapt_enabled = data.get("enabled") is True
        self._fan_adapt_base_pct = self._fan_pct_from_store(data.get("base_pct"))
        self._fan_adapt_ceiling_pct = self._fan_pct_from_store(
            data.get("ceiling_pct")
        )
        self._fan_adapt_restore_pending = data.get("restore_pending") is True
        model = data.get("model")
        samples = data.get("samples")
        # The model and its samples describe BT15 at one commissioned base:
        # a stored block whose base differs from the restored base (or a
        # store without the block, i.e. the old format) starts over — the
        # reactive loop is the fallback. Samples without a model are kept so
        # a restart mid-collection resumes instead of blanking the window.
        if isinstance(samples, list) and data.get("base_pct") == self._fan_adapt_base_pct:
            self._fan_adapt_samples = samples
        else:
            self._fan_adapt_samples = []
        if (
            isinstance(model, dict)
            and self._fan_adapt_samples
            and model.get("base_pct") == self._fan_adapt_base_pct
        ):
            self._fan_adapt_model = model
        else:
            self._fan_adapt_model = None
        self._fan_adapt_model_new_samples = 0
        trials = data.get("step_trials")
        if (
            isinstance(trials, list)
            and self._fan_adapt_base_pct is not None
            and data.get("base_pct") == self._fan_adapt_base_pct
        ):
            self._fan_adapt_step_trials = trials
        else:
            self._fan_adapt_step_trials = []
        self._fan_adapt_step_effect_info = None

    async def _persist_fan_adapt_state(self) -> None:
        await self._fan_adapt_store.async_save(
            {
                "enabled": self._fan_adapt_enabled,
                "base_pct": self._fan_adapt_base_pct,
                "ceiling_pct": self._fan_adapt_ceiling_pct,
                "restore_pending": self._fan_adapt_restore_pending,
                "model": self._fan_adapt_model,
                "samples": self._fan_adapt_samples,
                "step_trials": self._fan_adapt_step_trials,
            }
        )

    async def async_set_fan_adapt_enabled(self, enabled: bool) -> None:
        """Switch adaptive fan regulation (switch entity entry point).

        Enabling captures the commissioned fan speed and persists it.
        A fresh enable after a confirmed disable restore re-captures: the
        register then holds the pump's commissioned speed, possibly
        recommissioned in the app since the last disable, and that new
        value must win. While a restore is still pending the register may
        hold an adapted value, so the captured base is kept instead.
        Disabling writes the captured base back.
        """
        if enabled:
            if self._fan_adapt_base_pct is None or (
                not self._fan_adapt_enabled and not self._fan_adapt_restore_pending
            ):
                previous_base = self._fan_adapt_base_pct
                values = (self.data or {}).get("values", {}) if self.data else {}
                base = self._fan_pct_from_values(values)
                if base is None and self._fan_adapt_base_pct is None:
                    raise HomeAssistantError(
                        "Fan speed is not available yet; cannot enable adaptive fan control"
                    )
                if base is not None:
                    self._fan_adapt_base_pct = base
                    if previous_base is not None and base != previous_base:
                        # The model describes BT15 at one base; a fresh base
                        # starts the fit over.
                        self._fan_adapt_model = None
                        self._fan_adapt_samples = []
                        self._fan_adapt_model_new_samples = 0
                        self._fan_adapt_step_trials = []
            if self._fan_adapt_ceiling_pct is None:
                self._fan_adapt_ceiling_pct = default_ceiling_pct(
                    self._fan_adapt_base_pct
                )
            if self._fan_adapt_ceiling_pct <= self._fan_adapt_base_pct:
                raise HomeAssistantError(
                    "Adaptive fan ceiling must exceed the commissioned fan speed; "
                    "raise the ceiling first"
                )
            self._fan_adapt_enabled = True
            self._fan_adapt_restore_pending = False
            self._fan_adapt_last_write_ts = None
            self._fan_adapt_last_written_pct = None
            self._fan_adapt_last_up_bt15 = None
            self._fan_adapt_last_up_q = None
            self._fan_adapt_last_up_rpm = None
            self._fan_adapt_last_up_flow_basis = None
            self._fan_adapt_last_up_pct = None
            self._fan_adapt_revert_recorded = False
            self._fan_adapt_prev_bt15 = None
            self._fan_adapt_defrost_was_active = False
            self._fan_adapt_defrost_off_ts = None
            self._fan_adapt_stopped_since = None
            self._fan_adapt_return_since = None
            self._fan_adapt_hold_return_since = None
            self._fan_adapt_model_last = None
            self._fan_adapt_step_effect_info = None
            await self._persist_fan_adapt_state()
            return
        self._fan_adapt_enabled = False
        # Persist the pending restore *before* writing: if the write fails
        # (transient transport error), the next poll retries it from here
        # instead of leaving the pump at the adapted speed while HA reports
        # the switch off.
        self._fan_adapt_restore_pending = self._fan_adapt_base_pct is not None
        await self._persist_fan_adapt_state()
        if await self._async_write_fan_speed(
            self._fan_adapt_base_pct, log_context="restore base on disable"
        ):
            self._fan_adapt_restore_pending = False
            await self._persist_fan_adapt_state()

    async def async_set_fan_adapt_ceiling(self, pct: float) -> None:
        """Persist a user ceiling above the base (number entity entry point)."""
        value = int(round(float(pct)))
        if not 0 <= value <= 100:
            raise HomeAssistantError("Adaptive fan ceiling must be between 0 and 100")
        base = self._fan_adapt_effective_base_pct()
        if base is not None and value <= base:
            raise HomeAssistantError(
                "Adaptive fan ceiling must exceed the commissioned fan speed"
            )
        self._fan_adapt_ceiling_pct = value
        await self._persist_fan_adapt_state()

    async def _async_write_fan_speed(
        self,
        pct: int | None,
        *,
        log_context: str,
        current_values: Mapping[str, Any] | None = None,
    ) -> bool:
        """Write ``fan_speed_2`` via ``update_setting`` with optimistic update.

        ``current_values`` is the in-flight poll's values dict when called
        from the poll step: the already-applied check reads it (or the last
        published data otherwise), and an applied write is folded back into
        it, so the snapshot the poll publishes and the register agree. The
        last-written bookkeeping wins over a stale published value: a poll
        publishes the pre-write register value for one interval, and a
        disable landing in that window must not mistake it for the base.
        """
        if pct is None:
            return False
        device_id = self.device_id
        if not device_id:
            _LOGGER.debug("Fan adapt: no device id to write (%s)", log_context)
            return False
        if current_values is None:
            current_values = (
                (self.data or {}).get("values", {}) if self.data else {}
            )
        if (
            self._fan_pct_from_values(current_values) == pct
            and self._fan_adapt_last_written_pct in (None, pct)
        ):
            self._fan_adapt_last_written_pct = pct
            return True
        try:
            response = await self.client.update_setting(device_id, "fan_speed_2", pct)
        except Exception:
            _LOGGER.debug("Fan adapt write failed (%s)", log_context, exc_info=True)
            # Throttle retries of a failed write (e.g. a cloud entry whose
            # settings command refuses fan_speed_2) instead of retrying every
            # poll.
            self._fan_adapt_last_write_ts = time.monotonic()
            return False
        applied = result_applied(response)
        if not applied:
            self._fan_adapt_last_write_ts = time.monotonic()
        if applied:
            self._fan_adapt_last_written_pct = pct
            self._fan_adapt_last_write_ts = time.monotonic()
            if isinstance(current_values, dict):
                current_values["fan_speed_2"] = pct
            # Optimistic update only against already-published data: on the
            # first refresh `self.data` is still None and the helper would
            # raise. The in-flight values mutation above is what the poll
            # itself publishes.
            if isinstance(self.data, dict) and isinstance(
                self.data.get("values"), dict
            ):
                await handle_setting_update_response(
                    response, self, "values", "fan_speed_2", pct
                )
        return applied

    async def _async_fan_adapt_step(self, values: Mapping[str, Any]) -> None:
        """One regulation tick inside the poll: step the fan toward the BT15 band.

        Inactive (compressor resting, not heating/DHW charging, or the fan
        selector is not in normal mode) the commissioned base is restored
        exactly once. Under the defrost flag nothing is written at all.
        """
        if not self._fan_adapt_family_for(values):
            # The entities are QE-gated at creation; this tick must be too:
            # a persisted enabled state survives a reconfigure to another
            # pump on the same entry (same store key), and on QA/QG BT15 is
            # not extract air. Go inert there — and skip the pending base
            # restore as well, which would write the old pump's base to the
            # new pump. The family check (not the full entity gate) keeps a
            # QE whose payload lost one input on the base-restore path below.
            return
        mono_now = time.monotonic()
        duty_prev_mono = self._fan_adapt_duty_last_mono
        duty_was_active = self._fan_adapt_duty_prev_active
        self._fan_adapt_duty_last_mono = mono_now
        self._fan_adapt_duty_prev_active = False
        if self._fan_adapt_restore_pending:
            # A disable/unload base restore that has not applied yet is
            # retried here, once per poll, until it lands.
            if self._fan_adapt_base_pct is not None and write_access(self):
                if await self._async_write_fan_speed(
                    self._fan_adapt_base_pct,
                    log_context="retry base restore",
                    current_values=values,
                ):
                    self._fan_adapt_restore_pending = False
                    await self._persist_fan_adapt_state()
            return
        if not self._fan_adapt_enabled or self._fan_adapt_base_pct is None:
            return
        if not write_access(self):
            # Regulation persisted across a loss of write access (Modbus
            # writes switched off, cloud elevation expired): stay silent
            # instead of calling update_setting every poll. The switch is
            # unavailable in that state, so nothing writes either.
            return
        base = self._fan_adapt_base_pct
        current = self._fan_pct_from_values(values)
        if current is None:
            return
        speed_present = any(
            isinstance(values.get(key), (int, float))
            and not isinstance(values.get(key), bool)
            for key in ("compressormeasuredspeed", "compressor_power")
        )
        running = speed_present and _compressor_running(values)
        # Same coercion as _count_defrosts: payload flags are not guaranteed
        # to arrive as int/bool on every transport. A missing or unparseable
        # flag is not evidence of "no defrost": the creation gate refuses
        # the entities on a payload that never answers a defrost signal, and
        # this tick must not be blinder than that gate — restore the base
        # once, like a resting compressor, instead of regulating blind.
        defrost_raw = values.get("time_to_defrost")
        defrost_active = False
        defrost_answered = False
        if defrost_raw is not None:
            try:
                defrost_active = float(defrost_raw) > 0.0
                defrost_answered = True
            except (TypeError, ValueError):
                defrost_answered = False
        if not defrost_answered:
            # The cloud `/values` payload omits time_to_defrost (measured on
            # the dev QE-6 entry 2026-12-30) but answers hp_status, which
            # reads 1 while defrosting (measured live: flag on 02:00:23 →
            # hp_status 1 at 02:00:38; flag off 02:05:23 → 3 at 02:05:38).
            # Prefer the flag when answered; fall back to the pump status.
            hp_raw = values.get("hp_status")
            if isinstance(hp_raw, (int, float)) and not isinstance(hp_raw, bool):
                defrost_active = int(hp_raw) == HP_STATUS_DEFROSTING
                defrost_answered = True
        if defrost_active:
            self._fan_adapt_defrost_was_active = True
            if not running and self._fan_adapt_stopped_since is None:
                self._fan_adapt_stopped_since = mono_now
            self._fan_adapt_return_since = None
            self._fan_adapt_hold_return_since = None
            self._fan_adapt_last_up_bt15 = None
            self._fan_adapt_last_up_q = None
            self._fan_adapt_last_up_rpm = None
            self._fan_adapt_last_up_flow_basis = None
            self._fan_adapt_last_up_pct = None
            self._fan_adapt_revert_recorded = False
            self._fan_adapt_prev_bt15 = None
            return
        if self._fan_adapt_defrost_was_active:
            # The flag just fell: start the settle window in which BT15's
            # post-defrost dip is ignored.
            self._fan_adapt_defrost_was_active = False
            self._fan_adapt_defrost_off_ts = mono_now
        if not defrost_answered:
            if current != base and self._fan_adapt_last_written_pct != base:
                await self._async_write_fan_speed(
                    base,
                    log_context="restore base without defrost flag",
                    current_values=values,
                )
            self._fan_adapt_last_up_bt15 = None
            self._fan_adapt_last_up_q = None
            self._fan_adapt_last_up_rpm = None
            self._fan_adapt_last_up_flow_basis = None
            self._fan_adapt_last_up_pct = None
            self._fan_adapt_revert_recorded = False
            self._fan_adapt_prev_bt15 = None
            self._fan_adapt_stopped_since = None
            self._fan_adapt_return_since = None
            self._fan_adapt_hold_return_since = None
            return
        mode_active = values.get("hp_status") in (
            HP_STATUS_HEATING,
            HP_STATUS_HOT_WATER,
        )
        # Modbus maps 1 → "normal" in the client; the cloud `/values` payload
        # returns the raw integer (measured on the dev QE-6 cloud entry
        # 2026-12-30), so accept both spellings.
        selector_raw = values.get("fanspeedselector")
        selector_normal = selector_raw == "normal" or (
            isinstance(selector_raw, int)
            and not isinstance(selector_raw, bool)
            and selector_raw == 1
        )
        bt15_raw = values.get("bt15")
        bt15 = (
            float(bt15_raw)
            if isinstance(bt15_raw, (int, float)) and not isinstance(bt15_raw, bool)
            else None
        )
        bt14_raw = values.get("bt14")
        bt14 = (
            float(bt14_raw)
            if isinstance(bt14_raw, (int, float)) and not isinstance(bt14_raw, bool)
            else None
        )
        # A missing BT15 (its entity disabled, or the register unanswered) or
        # a mode/selector that no longer calls for regulation restores the
        # commissioned base once, exactly as before. A compressor stop is
        # different: a defrost or short stop keeps the last written level
        # (holding 69 has no effect while the compressor stands), and only a
        # genuinely long stop restores the base.
        inactive_other = not (mode_active and selector_normal and bt15 is not None)
        compressor_stopped = speed_present and not running
        if not speed_present or inactive_other:
            if current != base and self._fan_adapt_last_written_pct != base:
                await self._async_write_fan_speed(
                    base,
                    log_context="restore base while inactive",
                    current_values=values,
                )
            self._fan_adapt_last_up_bt15 = None
            self._fan_adapt_last_up_q = None
            self._fan_adapt_last_up_rpm = None
            self._fan_adapt_last_up_flow_basis = None
            self._fan_adapt_last_up_pct = None
            self._fan_adapt_revert_recorded = False
            self._fan_adapt_prev_bt15 = None
            self._fan_adapt_stopped_since = None
            self._fan_adapt_return_since = None
            self._fan_adapt_hold_return_since = None
            return
        if compressor_stopped:
            if self._fan_adapt_stopped_since is None:
                self._fan_adapt_stopped_since = mono_now
            settle_active = (
                self._fan_adapt_defrost_off_ts is not None
                and mono_now - self._fan_adapt_defrost_off_ts < DEFROST_SETTLE_SECONDS
            )
            self._fan_adapt_return_since = None
            self._fan_adapt_hold_return_since = None
            self._fan_adapt_last_up_bt15 = None
            self._fan_adapt_last_up_q = None
            self._fan_adapt_last_up_rpm = None
            self._fan_adapt_last_up_flow_basis = None
            self._fan_adapt_last_up_pct = None
            self._fan_adapt_revert_recorded = False
            self._fan_adapt_prev_bt15 = None
            if (
                settle_active
                or mono_now - self._fan_adapt_stopped_since
                < FAN_STOP_RESTORE_SECONDS
            ):
                # Short stop / defrost: keep the adapted level.
                return
            if current != base and self._fan_adapt_last_written_pct != base:
                await self._async_write_fan_speed(
                    base,
                    log_context="restore base after long stop",
                    current_values=values,
                )
            return
        self._fan_adapt_stopped_since = None
        if (
            self._fan_adapt_defrost_off_ts is not None
            and mono_now - self._fan_adapt_defrost_off_ts < DEFROST_SETTLE_SECONDS
        ):
            # Post-defrost transient: BT15 is deep negative while the
            # evaporator warms up — the settle window holds the level.
            self._fan_adapt_return_since = None
            self._fan_adapt_hold_return_since = None
            return
        poll_seconds = (
            self.update_interval.total_seconds() if self.update_interval else 120.0
        )
        # Active regulation time: only consecutive ticks that survived the
        # defrost/settle/inactive returns book duty, so a defrost gap is not
        # misattributed to "above base". The interval cap rejects a restart or
        # sleep gap; the previous-active flag rejects the first tick after it.
        if duty_was_active and duty_prev_mono is not None:
            elapsed = mono_now - duty_prev_mono
            if 0.0 < elapsed <= max(2.0 * poll_seconds, 300.0):
                now_ts = time.time()
                hour = int(now_ts // 3600) * 3600
                slot = self._fan_adapt_duty.setdefault(hour, [0.0, 0.0])
                slot[0] += elapsed
                if current > base:
                    slot[1] += elapsed
                self._prune_fan_adapt_duty(now_ts)
        self._fan_adapt_duty_prev_active = True
        seconds_since = (
            time.monotonic() - self._fan_adapt_last_write_ts
            if self._fan_adapt_last_write_ts is not None
            else float("inf")
        )
        rpm_raw = values.get("compressormeasuredspeed")
        rpm = (
            float(rpm_raw)
            if isinstance(rpm_raw, (int, float))
            and not isinstance(rpm_raw, bool)
            else None
        )
        fanrpm_raw = values.get("fanrpm")
        fanrpm = (
            float(fanrpm_raw)
            if isinstance(fanrpm_raw, (int, float))
            and not isinstance(fanrpm_raw, bool)
            else None
        )
        # Flow basis for the extraction index: actual fan rpm when answered
        # (filter loading and ducting mean % ≠ flow), the setting percent as
        # fallback. Capture and comparison must use the same basis — mixing
        # them would compare rpm against percent.
        if fanrpm is not None:
            flow_basis: str = "rpm"
            flow = fanrpm
        else:
            flow_basis = "pct"
            flow = float(current)
        last_up_q = (
            self._fan_adapt_last_up_q
            if self._fan_adapt_last_up_flow_basis == flow_basis
            else None
        )
        bt1_raw = values.get("bt1")
        outdoor = (
            float(bt1_raw)
            if isinstance(bt1_raw, (int, float)) and not isinstance(bt1_raw, bool)
            else None
        )
        now_ts = time.time()
        # Sample BT15 at the commissioned base in heating only: the model
        # describes what the base fan gives at a given load (DHW has a
        # different relation and is deliberately excluded).
        if (
            current == base
            and values.get("hp_status") == HP_STATUS_HEATING
            and rpm is not None
            and bt14 is not None
            and outdoor is not None
            and (
                not self._fan_adapt_samples
                # Space samples by wall time, not by poll, so the bounded
                # store spans >= 3 days whatever scan interval the entry runs.
                or now_ts - float(self._fan_adapt_samples[-1][0])
                >= FAN_MODEL_SAMPLE_SPACING_SECONDS
            )
        ):
            self._fan_adapt_samples = fan_model_append(
                self._fan_adapt_samples, [now_ts, bt15, rpm, bt14, outdoor]
            )
            self._fan_adapt_model_new_samples += 1
            model = self._fan_adapt_model
            fitted = None
            if (
                len(self._fan_adapt_samples) >= FAN_MODEL_MIN_SAMPLES
                and (
                    model is None
                    or self._fan_adapt_model_new_samples >= FAN_MODEL_REFIT_SAMPLES
                    or now_ts - float(model.get("fitted_at", 0.0))
                    >= FAN_MODEL_REFIT_SECONDS
                )
            ):
                fitted = fit_fan_bt15_model(
                    self._fan_adapt_samples, base_pct=base, now=now_ts
                )
                if fitted is not None:
                    self._fan_adapt_model = fitted
                    self._fan_adapt_model_new_samples = 0
            # Persist on a cadence during collection too: the initial
            # >=240-sample window must survive a restart, not exist only
            # in memory.
            if fitted is not None or self._fan_adapt_model_new_samples % 50 == 0:
                await self._persist_fan_adapt_state()
        state: str | None = None
        rpm_tolerance = rpm_effect_tolerance(self._fan_adapt_model, now_ts)
        if self._fan_adapt_last_up_bt15 is not None:
            state = step_effect(
                bt15=bt15,
                bt14=bt14,
                flow=flow,
                last_up_bt15=self._fan_adapt_last_up_bt15,
                last_up_q=last_up_q,
                rpm=rpm,
                last_up_rpm=self._fan_adapt_last_up_rpm,
                rpm_tolerance=rpm_tolerance,
            )
            if state == "confirmed":
                # The previous upward step's effect is confirmed — BT15 rose
                # the epsilon above the trial level, the air-side heat
                # extraction (flow × (BT14 − BT15)) rose too, and the
                # compressor did not move enough to explain the change —
                # so clear the tracker. A step that worked and later decayed
                # would otherwise read as ineffective and block further steps.
                # Record the measured lift once (a trial already recorded as a
                # revert is not re-recorded as a confirmation).
                if (
                    not self._fan_adapt_revert_recorded
                    and self._fan_adapt_last_up_rpm is not None
                ):
                    self._fan_adapt_step_trials = [
                        *self._fan_adapt_step_trials,
                        [
                            round(float(self._fan_adapt_last_up_rpm), 1),
                            round(float(bt15 - self._fan_adapt_last_up_bt15), 4),
                        ],
                    ][-FAN_STEP_TRIAL_MAX:]
                    await self._persist_fan_adapt_state()
                self._fan_adapt_last_up_bt15 = None
                self._fan_adapt_last_up_q = None
                self._fan_adapt_last_up_rpm = None
                self._fan_adapt_last_up_flow_basis = None
                self._fan_adapt_last_up_pct = None
                self._fan_adapt_revert_recorded = False
        bt15_rising = (
            self._fan_adapt_prev_bt15 is not None
            and bt15 >= self._fan_adapt_prev_bt15 + BT15_RISE_EPSILON_C
        )
        self._fan_adapt_prev_bt15 = bt15
        mono = time.monotonic()
        if bt15 > FAN_RETURN_BT15_C:
            if self._fan_adapt_return_since is None:
                self._fan_adapt_return_since = mono
        else:
            self._fan_adapt_return_since = None
        return_ready = (
            self._fan_adapt_return_since is not None
            and mono - self._fan_adapt_return_since >= FAN_RETURN_DWELL_SECONDS
        )
        if current > base and bt15 > FAN_HOLD_RETURN_BT15_C:
            if self._fan_adapt_hold_return_since is None:
                self._fan_adapt_hold_return_since = mono
        else:
            self._fan_adapt_hold_return_since = None
        hold_return_ready = (
            self._fan_adapt_hold_return_since is not None
            and mono - self._fan_adapt_hold_return_since
            >= FAN_HOLD_RETURN_DWELL_SECONDS
        )
        predicted = predict_bt15(self._fan_adapt_model, rpm, bt14, outdoor)
        step_estimate, step_source = estimate_fan_step_effect_c(
            rpm, self._fan_adapt_step_trials
        )
        self._fan_adapt_step_effect_info = {
            "estimate_c": round(step_estimate, 3),
            "rpm": rpm,
            "source": step_source,
        }
        min_write_seconds = max(2 * poll_seconds, 300.0)
        ff_target = None
        if (
            self._fan_adapt_last_up_bt15 is None
            and values.get("hp_status") == HP_STATUS_HEATING
        ):
            # The model is fitted on heating samples only (DHW has a
            # different BT15 relation); DHW keeps the reactive loop.
            ff_target = feed_forward_step(
                model=self._fan_adapt_model,
                now=now_ts,
                rpm=rpm,
                bt14=bt14,
                outdoor=outdoor,
                bt15=bt15,
                current_pct=current,
                base_pct=base,
                ceiling_pct=self.fan_adapt_ceiling_pct,
                seconds_since_write=seconds_since,
                min_write_seconds=min_write_seconds,
                bt15_rising=bt15_rising,
                step_effect_c=lambda _r, _e=step_estimate: _e,
            )
        target = ff_target
        if target is None:
            # The reactive loop is the judge of every trial; the step-effect
            # prior is only used inside feed_forward_step (a wrong prior
            # there merely defers to this loop).
            target = fan_step(
                bt15=bt15,
                bt14=bt14,
                compressor_running=True,
                defrost_active=False,
                current_pct=current,
                base_pct=base,
                ceiling_pct=self.fan_adapt_ceiling_pct,
                seconds_since_write=seconds_since,
                min_write_seconds=min_write_seconds,
                last_up_bt15=self._fan_adapt_last_up_bt15,
                last_up_q=last_up_q,
                bt15_rising=bt15_rising,
                rpm=rpm,
                last_up_rpm=self._fan_adapt_last_up_rpm,
                flow=flow,
                return_ready=return_ready,
                hold_return_ready=hold_return_ready,
                step_effect_c=lambda r: estimate_fan_step_drop_c(
                    r, self._fan_adapt_step_trials
                ),
                rpm_tolerance=rpm_tolerance,
            )
        self._fan_adapt_model_last = {
            "bt15_pred_c": predicted,
            "rpm": rpm,
            "action": "stepped" if target is not None and target != current else None,
        }
        if target is not None and target != current:
            if await self._async_write_fan_speed(
                target, log_context="adaptive fan step", current_values=values
            ):
                # Remember BT15 at an upward step (the effect gate reads it
                # next tick). A downward step clears the tracker only when
                # it is the band's own down-step (BT15 above the band); the
                # revert of an ineffective upward step keeps the trial
                # level, so the retry waits for BT15 to fall
                # BT15_EFFECT_RETRY_C below it instead of oscillating.
                self._fan_adapt_return_since = None
                self._fan_adapt_hold_return_since = None
                if target > current:
                    self._fan_adapt_last_up_bt15 = bt15
                    self._fan_adapt_last_up_q = air_heat_index(flow, bt14, bt15)
                    self._fan_adapt_last_up_rpm = rpm
                    self._fan_adapt_last_up_flow_basis = flow_basis
                    self._fan_adapt_last_up_pct = current
                    self._fan_adapt_revert_recorded = False
                elif bt15 > BT15_HIGH_C:
                    self._fan_adapt_last_up_bt15 = None
                    self._fan_adapt_last_up_q = None
                    self._fan_adapt_last_up_rpm = None
                    self._fan_adapt_last_up_flow_basis = None
                    self._fan_adapt_last_up_pct = None
                    self._fan_adapt_revert_recorded = False
                elif (
                    target < current
                    and self._fan_adapt_last_up_bt15 is not None
                    and self._fan_adapt_last_up_rpm is not None
                    and not self._fan_adapt_revert_recorded
                    and state == "ineffective"
                    and bt15 >= self._fan_adapt_last_up_bt15 - BT15_EFFECT_RETRY_C
                    and (
                        bt15 < BT15_LOW_C
                        or self._fan_adapt_last_up_bt15 >= BT15_LOW_C
                    )
                ):
                    # An ineffective trial was reverted (not a dwell return):
                    # record its measured lift once, clamped at 0, and keep
                    # the tracker for the retry gate.
                    self._fan_adapt_step_trials = [
                        *self._fan_adapt_step_trials,
                        [
                            round(float(self._fan_adapt_last_up_rpm), 1),
                            round(
                                max(0.0, bt15 - self._fan_adapt_last_up_bt15), 4
                            ),
                        ],
                    ][-FAN_STEP_TRIAL_MAX:]
                    self._fan_adapt_revert_recorded = True
                    await self._persist_fan_adapt_state()

    async def async_restore_fan_adapt_on_unload(self, *, force: bool = False) -> bool:
        """Best-effort base restore before unload; True when the base is in place.

        A reload re-engages the regulation from the persisted state starting
        at the base, and an entry removal goes through unload first — so
        restoring here covers both without a fresh-client path. ``force``
        skips the write-access guard for the removal hand-back, which writes
        through a fresh client when this one may not. Failures are logged by
        the write helper and never block the unload.
        """
        if self._fan_adapt_base_pct is None:
            return False
        if not (self._fan_adapt_enabled or self._fan_adapt_restore_pending):
            return False
        if not force and not write_access(self):
            return False
        values = (self.data or {}).get("values", {}) if self.data else {}
        if self._fan_pct_from_values(values) == self._fan_adapt_base_pct:
            return True
        return await self._async_write_fan_speed(
            self._fan_adapt_base_pct, log_context="restore base on unload"
        )

    async def async_restore_cop_state(self) -> None:
        """Restore the last COP snapshot after a restart.

        The figures are held across idle periods and counter resets, so they are
        restored regardless of age — a restart must not blank a value that was
        still shown a moment earlier. Each figure carries its own timestamp; the
        legacy shared ``updated_at`` is used as a fallback. The sensor exposes
        the age so a held value can be told apart from a fresh one. Errors are
        swallowed so a bad store file never blocks setup.

        One exception: a ``cop_heating`` below the compressor's physical floor
        is dropped rather than restored. A store written by a build that still
        published sub-floor ratios would otherwise carry an impossible figure
        across the upgrade and keep showing it, because the floor gate only
        guards windows computed after it was added.
        """
        try:
            data = await self._cop_store.async_load()
        except Exception:
            _LOGGER.warning(
                "Failed to load COP state from storage; starting fresh",
                exc_info=True,
            )
            return
        if not isinstance(data, dict):
            return

        legacy_updated_at = self._parse_store_timestamp(data.get("updated_at"))
        for key in _COP_KEYS:
            value = self._coerce_store_number(data.get(key), positive=True)
            if value is None:
                continue
            if key == "cop_heating" and heating_ratio_below_floor(value) is True:
                continue
            self._cop_last[key] = value
            updated_at = (
                self._parse_store_timestamp(data.get(f"{key}_updated_at"))
                or legacy_updated_at
            )
            if updated_at is not None:
                self._cop_last_times[key] = updated_at
        self._dhw_tank_liters = self._coerce_store_number(
            data.get("dhw_tank_liters"), positive=True
        )
        self._dhw_meter = DhwMeterWindow.from_list(data.get("dhw_meter"))
        # A counter, so zero is a legitimate stored value: only a value that is
        # not a finite number is rejected, and the running total is kept.
        electrical = self._coerce_store_number(
            data.get("dhw_charge_electrical_energy")
        )
        if electrical is not None and electrical >= 0.0:
            self._dhw_charge_electrical_kwh = electrical
        element = self._coerce_store_number(data.get("dhw_charge_element_energy"))
        if element is not None and element >= 0.0:
            self._dhw_charge_element_kwh = element
        defrosts = self._coerce_store_number(data.get("defrost_count"))
        if defrosts is not None and defrosts >= 0.0:
            self._defrost_count = int(defrosts)
        # The window, so the first poll recomputes the figure instead of
        # starting from nothing: the held value is restored above, and this is
        # the evidence behind it.
        self._restore_cop_history(data.get("cop_history"))
        # The load term's windows. Restored as evidence only: the buckets keep
        # their observed seconds, the gap since the last poll is not booked
        # (``last_ts`` starts fresh), and anything older than the window is
        # pruned -- so a restart resumes instead of waiting the gate out, and
        # a long outage restores nothing.
        now_ts = dt_util.utcnow().timestamp()
        self._heating_power_mean = HeatingPowerWindow.from_state(
            data.get("heating_power_window"), now_ts=now_ts
        )
        self._compressor_power_mean = HeatingPowerWindow.from_state(
            data.get("compressor_power_window"), now_ts=now_ts
        )
        self._air_delta_mean = HeatingPowerWindow.from_state(
            data.get("air_delta_window"), now_ts=now_ts
        )
        self._vent_balance = VentBalanceWindow.from_state(
            data.get("vent_balance_window"), now_ts=now_ts
        )
        self._restore_fan_adapt_duty(data.get("fan_adapt_duty"))
        if self._cop_last:
            _LOGGER.debug("Restored COP snapshot: %s", self._cop_last)
        if self._cop_history:
            _LOGGER.debug(
                "Restored COP window: %d samples, %.0f s span",
                len(self._cop_history),
                (self._cop_history[-1][0] - self._cop_history[0][0]).total_seconds(),
            )

    def _restore_cop_history(self, rows: object) -> None:
        """Rebuild the COP window from the stored, resampled history.

        Rows older than the window are dropped (they cannot evidence a current
        ratio), malformed rows are skipped one by one, and the counter baseline
        is taken from the newest row so the first poll after the restart closes
        the gap as one interval. Anything unusable leaves the deque empty and
        the coordinator seeds fresh, exactly as before this feature.
        """
        if not isinstance(rows, list):
            return
        now = dt_util.utcnow()
        restored: list[tuple] = []
        previous: datetime | None = None
        for row in rows:
            sample = self._cop_row_sample(row)
            if sample is None:
                continue
            ts = sample[0]
            if (now - ts).total_seconds() > COP_WINDOW_MAX_SECONDS:
                continue
            if previous is not None and ts <= previous:
                continue
            restored.append(sample)
            previous = ts
        if not restored:
            return
        self._cop_history.extend(restored)
        self._last_cop_energies = restored[-1][1]
        # The first poll after the restore is a resume, not new evidence: the
        # resampled history can shift the window's start, so its sums must not
        # decide whether the figure is fresh.
        self._cop_resume_pending = True

    @staticmethod
    def _store_flag(value: object) -> bool | None:
        """A stored 0/1 flag, or None when the row is malformed."""
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        return None

    def _cop_row_sample(self, row: object) -> tuple | None:
        """One stored history row as a COP sample, or None when malformed."""
        if not isinstance(row, (list, tuple)) or len(row) != 12:
            return None
        ts = self._parse_store_timestamp(row[0])
        if ts is None:
            return None
        counters: dict[str, float] = {}
        for key, value in zip(
            (
                "heatingenergy",
                "dhwenergy",
                "compressorenergy",
                "additionalenergy",
            ),
            row[1:5],
            strict=True,
        ):
            number = self._coerce_store_number(value)
            if number is None or number < 0.0:
                return None
            counters[key] = number
        hp_status = self._coerce_store_number(row[5])
        tank = self._coerce_store_number(row[6])
        supply = self._coerce_store_number(row[10])
        flags = tuple(self._store_flag(value) for value in row[7:10])
        running = self._store_flag(row[11])
        if running is None or any(flag is None for flag in flags):
            return None
        return (
            dt_util.as_utc(ts),
            counters,
            None if hp_status is None else int(hp_status),
            tank,
            flags[0],
            flags[1],
            flags[2],
            supply,
            running,
        )

    @staticmethod
    def _cop_sample_row(sample: tuple) -> list:
        """One COP window sample in its compact stored form."""
        (
            ts,
            counters,
            hp_status,
            tank,
            dhw_demand,
            aux_demand,
            aux_dhw_demand,
            supply,
            running,
        ) = sample
        return [
            ts.isoformat(),
            counters["heatingenergy"],
            counters["dhwenergy"],
            counters["compressorenergy"],
            counters["additionalenergy"],
            hp_status,
            tank,
            dhw_demand,
            aux_demand,
            aux_dhw_demand,
            supply,
            running,
        ]

    def _cop_history_rows(self) -> list[list]:
        """The COP window in stored form, resampled to the persist interval.

        The oldest and newest samples are always kept: without them the stored
        span (and therefore the counter delta over it) would shrink. Every
        other sample is kept only when it is at least
        :data:`COP_HISTORY_PERSIST_SECONDS` newer than the last one kept.
        """
        if not self._cop_history:
            return []
        rows: list[list] = []
        last_kept: datetime | None = None
        for sample in self._cop_history:
            if last_kept is None or (
                sample[0] - last_kept
            ).total_seconds() >= COP_HISTORY_PERSIST_SECONDS:
                rows.append(self._cop_sample_row(sample))
                last_kept = sample[0]
        newest = self._cop_history[-1]
        if last_kept != newest[0]:
            rows.append(self._cop_sample_row(newest))
        return rows

    @staticmethod
    def _parse_store_timestamp(value: object) -> datetime | None:
        """Return an aware datetime from stored state, or None when unusable."""
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else None

    @staticmethod
    def _coerce_store_number(
        value: object, *, positive: bool = False
    ) -> float | None:
        """Return a finite float from stored state, or None when unusable.

        A corrupted or hand-edited Store file must never break every poll:
        a zero shower duration used to raise ``ZeroDivisionError`` in the
        capacity calculation, and non-numeric values broke the EMA updates.
        """
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        if not math.isfinite(number):
            return None
        if positive and number <= 0:
            return None
        return number

    async def _load_cached_device(self) -> dict | None:
        """Load last-known device identity from persistent storage."""
        self._store_account_mismatch = False
        try:
            data = await self._device_store.async_load()
        except Exception:
            _LOGGER.debug("Failed to load cached device info", exc_info=True)
            return None
        device = self._device_from_store_payload(data)
        if self._is_usable_cached_device(device):
            return device
        return None

    def _current_username(self) -> str | None:
        """Return the configured account username, if any."""
        data = getattr(self._config_entry, "data", None) or {}
        username = data.get(CONF_USERNAME)
        return username if isinstance(username, str) and username else None

    def _device_from_store_payload(self, data: dict | None) -> dict | None:
        """Unwrap a stored device bound to the current account.

        Payloads without an account binding are ignored so a reconfigure that
        keeps the same config-entry ID cannot keep serving the previous device.
        """
        if not isinstance(data, dict):
            return None
        stored_user = data.get("username")
        device = data.get("device")
        if stored_user != self._current_username():
            # A present binding for another account must also block registry
            # recovery: reconfigure keeps this config-entry ID, so the HA
            # device registry still points at the previous account's device.
            if stored_user:
                self._store_account_mismatch = True
            _LOGGER.debug(
                "Ignoring cached device identity bound to a different account"
            )
            return None
        return device if isinstance(device, dict) else None

    def _is_usable_cached_device(self, cached: dict | None) -> bool:
        """Return True when cached identity is enough for the current transport.

        HTTP mode needs metadata so a previous empty metadata response cannot
        permanently skip a recovered cloud lookup. Modbus mode only needs an id.
        """
        if not isinstance(cached, dict) or not cached.get("id"):
            return False
        if not is_cloud(self):
            return True
        metadata = cached.get("device_metadata")
        return isinstance(metadata, dict) and bool(metadata)

    async def _persist_device_state(self) -> None:
        """Persist device identity so Modbus can start without the HTTP API."""
        if not isinstance(self._device, dict) or not self._device.get("id"):
            return
        payload: dict[str, Any] = {"device": self._device}
        username = self._current_username()
        if username:
            payload["username"] = username
        try:
            await self._device_store.async_save(payload)
        except Exception:
            _LOGGER.debug("Failed to persist device info", exc_info=True)

    def _device_from_registry(self) -> dict | None:
        """Rebuild device identity from the HA device registry after a restart."""
        try:
            from homeassistant.helpers import device_registry as dr

            registry = dr.async_get(self.hass)
        except Exception:
            return None
        if registry is None:
            return None

        from .entity import _coordinator_config_entry_id

        entry_id = _coordinator_config_entry_id(self)
        if not entry_id:
            return None

        prefix = f"{DOMAIN}-"
        for ha_device in dr.async_entries_for_config_entry(registry, entry_id):
            identifiers = getattr(ha_device, "identifiers", None) or set()
            for identifier in identifiers:
                if not isinstance(identifier, (tuple, list)) or len(identifier) != 2:
                    continue
                domain, raw_id = identifier
                if domain != DOMAIN or not isinstance(raw_id, str):
                    continue
                if not raw_id.startswith(prefix):
                    continue
                device_id = raw_id[len(prefix) :]
                if not device_id:
                    continue
                return {
                    "id": device_id,
                    "vendor": getattr(ha_device, "manufacturer", None),
                    "model": getattr(ha_device, "model", None),
                    "serial": getattr(ha_device, "serial_number", None),
                    "device_metadata": _firmware_metadata_from_sw_version(
                        getattr(ha_device, "sw_version", None)
                    ),
                }
        return None

    async def _ensure_device(self) -> None:
        """Populate device identity from cache, Modbus probe, HTTP, or registry.

        Modbus mode never contacts the cloud. Cached identity is preferred so
        existing unique IDs stay stable; otherwise the pump is probed.
        """
        if self._device is None:
            cached = await self._load_cached_device()
            if isinstance(cached, dict) and cached.get("id"):
                self._device = cached
                _LOGGER.debug(
                    "Loaded cached device info for %s", cached.get("id")
                )

        if self._device is not None:
            return

        if self.modbus_enabled:
            if not isinstance(self.client, QvantumModbusClient):
                raise UpdateFailed("Modbus identity probe requires a Modbus client")
            try:
                probed = await self.client.probe_identity()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.warning("Failed to probe Modbus identity: %s", err)
                probed = None
            if isinstance(probed, dict) and probed.get("id"):
                self._device = probed
                # The probe just read registers 191-193; don't re-read until
                # the refresh interval elapses.
                self._sw_version_refreshed_at = time.monotonic()
                await self._persist_device_state()
                return
            if not self._store_account_mismatch:
                from_registry = self._device_from_registry()
                if from_registry:
                    self._device = from_registry
                    await self._persist_device_state()
                    _LOGGER.warning(
                        "Using device registry for local Modbus startup"
                    )
                    return
            if self._store_account_mismatch:
                _LOGGER.warning(
                    "Skipping device registry recovery; cached identity is bound to a different account"
                )
            raise UpdateFailed("No device identity from Modbus or device registry")

        if not isinstance(self.client, QvantumCloudClient):
            raise UpdateFailed("Cloud device lookup requires a cloud client")
        try:
            device = await asyncio.wait_for(
                self.client.get_primary_device(),
                timeout=HTTP_CLOUD_LOOKUP_TIMEOUT,
            )
            if isinstance(device, dict) and device.get("id"):
                self._device = device
                await self._persist_device_state()
                return
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.warning(
                "Failed to fetch device info from HTTP API: %s", err
            )
            raise

    def _persist_dhw_state(self) -> None:
        """Save DHW EMA snapshot via a debounced write so it survives a restart.

        Uses async_delay_save (coalesces multiple calls within the delay window
        into a single disk write). Only schedules a write when the state has
        actually changed since the last save, and swallows storage errors so
        they cannot propagate into the coordinator update cycle.
        """
        current_state = (
            self._last_shower_cold_temp,
            self._last_shower_flow_lpm,
            self._last_shower_temp_c,
            self._last_shower_duration_min,
            self._last_tap_water_cap,
            self._last_published_tap_water_cap,
            self._last_published_tap_water_minutes,
        )
        if current_state == self._last_persisted_dhw_state:
            return
        try:
            self._dhw_store.async_delay_save(
                lambda: {
                    "cold_temp": self._last_shower_cold_temp,
                    "flow_lpm": self._last_shower_flow_lpm,
                    "shower_temp": self._last_shower_temp_c,
                    "shower_duration": self._last_shower_duration_min,
                    "tap_water_cap": self._last_tap_water_cap,
                    "published_cap": self._last_published_tap_water_cap,
                    "published_minutes": self._last_published_tap_water_minutes,
                },
                delay=30,
            )
            self._last_persisted_dhw_state = current_state
        except Exception:
            _LOGGER.warning("Failed to schedule DHW state persistence", exc_info=True)

    async def _persist_cop_state(self) -> None:
        """Persist the held COP figures and their computation times.

        ``async_delay_save`` waits for a quiet period, and the figures change
        every poll while the pump runs, so it would never write. A monotonic
        throttle with a direct save keeps the snapshot at most a few minutes
        stale. Failures are swallowed so they cannot break the poll.
        """
        current_state = self._cop_state()
        if current_state == self._last_persisted_cop_state:
            return
        if self._last_persisted_cop_state is None and not (
            self._dhw_tank_liters is not None
            or self._dhw_meter.buckets
            or self._dhw_charge_electrical_kwh > 0.0
            or any(self._cop_last.get(key) is not None for key in _COP_KEYS)
            or len(self._cop_history) > 1
            or self._heating_power_mean.buckets
            or self._vent_balance.buckets
            or self._fan_adapt_duty
        ):
            # Nothing has been computed yet; do not write an empty snapshot on
            # every boot.
            return
        now = time.monotonic()
        if now - self._last_cop_persist_at < COP_PERSIST_INTERVAL_SECONDS:
            return
        payload = {
            "updated_at": self._cop_newest_time_iso(),
            "cop_heating": self._cop_last.get("cop_heating"),
            "cop_dhw": self._cop_last.get("cop_dhw"),
            "cop_heating_updated_at": self._cop_time_iso("cop_heating"),
            "cop_dhw_updated_at": self._cop_time_iso("cop_dhw"),
            "dhw_tank_liters": self._dhw_tank_liters,
            "dhw_meter": self._dhw_meter.as_list(),
            "dhw_charge_electrical_energy": round(
                self._dhw_charge_electrical_kwh, 3
            ),
            "dhw_charge_element_energy": round(self._dhw_charge_element_kwh, 3),
            "defrost_count": self._defrost_count,
            # The window behind `cop_heating`, so a restart recomputes the
            # figure from the evidence instead of waiting for new samples.
            "cop_history": self._cop_history_rows(),
            # The load term's windows: same rule, so a restart does not blank
            # the 2 h mean (the buckets carry only observed seconds; the
            # outage is never one of them).
            "heating_power_window": self._heating_power_mean.as_state(),
            "compressor_power_window": self._compressor_power_mean.as_state(),
            "air_delta_window": self._air_delta_mean.as_state(),
            "vent_balance_window": self._vent_balance.as_state(),
            "fan_adapt_duty": self._fan_adapt_duty_rows(),
        }
        try:
            await self._cop_store.async_save(payload)
            self._last_persisted_cop_state = current_state
            self._last_cop_persist_at = now
        except Exception:
            _LOGGER.warning("Failed to persist COP state", exc_info=True)

    def _cop_state(self) -> tuple:
        """Change-detection tuple: the figures, their times, the meter, the window.

        The DHW-meter window moves on every draw and the COP window on every
        poll, so both signatures are part of the tuple; the write throttle still
        keeps the snapshot to at most one save per persist interval.
        """
        return (
            self._rounded_cop("cop_heating"),
            self._rounded_cop("cop_dhw"),
            self._cop_time_iso("cop_heating"),
            self._cop_time_iso("cop_dhw"),
            None if self._dhw_tank_liters is None else round(self._dhw_tank_liters, 1),
            self._dhw_meter.signature(),
            round(self._dhw_charge_electrical_kwh, 3),
            round(self._dhw_charge_element_kwh, 3),
            self._defrost_count,
            # The window moves on every poll, so its newest sample is part of
            # the signature: without it a restart could persist a stale window
            # while the figures themselves were unchanged.
            (
                None
                if not self._cop_history
                else self._cop_history[-1][0].isoformat()
            ),
            # The load term's windows move on every poll too; without them in
            # the signature a poll that only extended them would not be saved.
            self._heating_power_mean.signature(),
            self._compressor_power_mean.signature(),
            self._air_delta_mean.signature(),
            self._vent_balance.signature(),
            tuple(
                (hour, round(slot[0]), round(slot[1]))
                for hour, slot in sorted(self._fan_adapt_duty.items())
            ),
        )

    def _cop_time_iso(self, key: str) -> str | None:
        """ISO timestamp for one held figure, or None when unknown."""
        updated_at = self._cop_last_times.get(key)
        return updated_at.isoformat() if updated_at is not None else None

    def _cop_newest_time_iso(self) -> str | None:
        """Newest per-figure time, kept as the legacy shared ``updated_at``."""
        times = [ts for ts in self._cop_last_times.values() if ts is not None]
        return max(times).isoformat() if times else None

    def cop_last_updated(self, key: str) -> datetime | None:
        """Return when a held COP figure was last computed, if known."""
        return self._cop_last_times.get(key)

    def cop_heating_window(self) -> CopHeatingWindow | None:
        """Return the interval the heating COP is read over, if known."""
        return self._cop_heating_window

    def dhw_tank_liters(self) -> float | None:
        """Return the effective DHW tank volume, once a charge identified it."""
        return self._dhw_tank_liters

    def dhw_charge_electrical_energy(self) -> float:
        """Electrical input attributed to charging the tank, in kWh."""
        return self._dhw_charge_electrical_kwh

    def dhw_charge_element_energy(self) -> float:
        """The element's share of that charging input, in kWh.

        Counted only while the addition shunt is closed, because an open shunt
        delivers the element's heat to the heating circuit instead.
        """
        return self._dhw_charge_element_kwh

    def defrost_count(self) -> int:
        """Defrosts completed since this counter was created."""
        return self._defrost_count

    def _count_defrosts(self, values: dict) -> None:
        """Count completed defrosts and publish the total into the payload.

        Input 67 is a **flag, not a countdown**: the pump raises it when it
        requests a defrost and clears it when the cycle ends, measured `on` for
        exactly five minutes every ~50. The falling edge is therefore one
        defrost. A poll that carries no flag is not evidence of a defrost
        ending, so the last state is forgotten rather than compared — a gap
        must not manufacture a count.
        """
        raw = values.get("time_to_defrost")
        try:
            flag = None if raw is None else bool(float(raw) > 0.0)
        except (TypeError, ValueError):
            flag = None
        if flag is None:
            self._defrost_flag_last = None
            return
        if self._defrost_flag_last and not flag:
            self._defrost_count += 1
        self._defrost_flag_last = flag
        values["defrost_count"] = self._defrost_count

    def dhw_charge_open(self) -> bool:
        """Return whether a DHW charge segment is currently being measured."""
        return self._dhw_charge is not None

    def _rounded_cop(self, key: str) -> float | None:
        """Round a held COP figure for change detection, rejecting non-numbers."""
        value = self._cop_last.get(key)
        return round(value, 4) if isinstance(value, (int, float)) else None

    @property
    def device_id(self) -> str | None:
        """Return the device ID."""
        if self._device:
            return self._device.get("id")
        return None

    @property
    def external_room_temp_entities(self) -> list[str]:
        """Configured room sensors, in order, cleaned.

        The one multi-select option ``external_room_temp_entity`` may hold a
        single entity id (the original released shape) or a list.
        """
        raw = self._config_entry.options.get(CONF_EXTERNAL_ROOM_TEMP_ENTITY)
        items = raw if isinstance(raw, list) else [raw]
        seen: list[str] = []
        for item in items:
            if isinstance(item, str):
                entity_id = item.strip()
                if entity_id and entity_id not in seen:
                    seen.append(entity_id)
        return seen

    @property
    def external_room_temp_entity_id(self) -> str | None:
        """The first configured room sensor, or None when the feed is disabled."""
        entities = self.external_room_temp_entities
        return entities[0] if entities else None

    @property
    def room_sensor_offsets(self) -> dict[str, float]:
        """Configured per-sensor offsets in kelvin (``{entity_id: offset}``)."""
        option = self._config_entry.options.get(CONF_ROOM_SENSOR_OFFSETS)
        if not isinstance(option, dict):
            return {}
        return {
            key: value
            for key, value in option.items()
            if isinstance(key, str)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        }

    @property
    def external_room_feed_interval(self) -> float | None:
        """Return the feed cadence in seconds, or None when disabled.

        The Qvantum app's external sensor mode treats the value as unavailable
        when it is older than ~5 minutes, so the cadence is capped at
        `EXTERNAL_ROOM_TEMP_MAX_FEED_INTERVAL` (240 s): a deliberately slow
        poll interval can never starve the feed.
        """
        if not self.modbus_enabled:
            return None
        if not self.external_room_temp_entities:
            return None
        if not bool(getattr(self.client, "writable", False)):
            return None
        return float(
            min(int(self.poll_interval), int(EXTERNAL_ROOM_TEMP_MAX_FEED_INTERVAL))
        )

    @callback
    def async_configure_external_room_feed(self) -> None:
        """Start, restart, or stop the external room temperature feed timer.

        Call after any change that affects `external_room_feed_interval`: the
        feed option, Modbus write access, or the poll interval.
        """
        self.async_cancel_external_room_feed()
        interval = self.external_room_feed_interval
        if interval is None:
            return
        self._external_room_feed_unsub = async_track_time_interval(
            self.hass,
            self._async_feed_external_room_temp,
            timedelta(seconds=interval),
            name=f"{DOMAIN} external room temperature",
        )
        _LOGGER.debug("External room temperature feed active every %ss", interval)

    @callback
    def async_cancel_external_room_feed(self) -> None:
        """Stop the external room temperature feed timer if it is running."""
        unsub = self._external_room_feed_unsub
        if unsub is None:
            return
        self._external_room_feed_unsub = None
        unsub()

    def _feeds_its_own_register(self, entity_id: str) -> bool:
        """True when the feed's source is an entity this integration owns."""
        registry = er.async_get(self.hass)
        entry = registry.async_get(entity_id)
        return entry is not None and entry.platform == DOMAIN

    async def _async_feed_external_room_temp(
        self, _now: datetime | None = None
    ) -> None:
        """Feed the configured HA sensor to the external room temperature.

        The Qvantum app's external sensor mode expects a room temperature at
        least every ~5 minutes; the pump drops the sensor source and raises
        alarm 8 when the value goes stale. The feed runs on its own timer
        (`external_room_feed_interval`) instead of the poll, so a slow poll
        interval cannot starve it, and it writes even when the value is
        unchanged. It works while the pump is in any sensor mode, so the mode
        can be re-selected in the app at any time.

        Failures are logged and counted but never raise; the next tick retries.
        """
        device_id = self.device_id
        if not self.modbus_enabled or device_id is None:
            return
        if not self.client.writable:
            return
        entities = self.external_room_temp_entities
        if not entities:
            return
        if len(entities) == 1:
            # One sensor is the original single-source behaviour (including
            # the self-reference flag); an offset, when set, is applied here so
            # one sensor with a calibration works the same as several.
            entity_id = entities[0]
            sensor_value = self._legacy_room_reading(entity_id)
            if sensor_value is None:
                return
            # Same gate select_house_room applies per sensor: a placeholder or
            # pump-absent reading must never reach holding 14.
            if not room_reading_is_plausible(sensor_value):
                return
            offset = self.room_sensor_offsets.get(entity_id)
            if offset is not None:
                adjustment = normalized_offset(offset)
                adjusted = sensor_value - adjustment
                self._house_room_selection = {
                    "entity_id": entity_id,
                    "raw_c": sensor_value,
                    "offset_k": adjustment,
                    "adjusted_c": adjusted,
                    "sensors": {entity_id: sensor_value},
                }
                sensor_value = adjusted
        else:
            sensor_value = self._select_house_room(entities)
            if sensor_value is None:
                return
        await self._async_write_room_temperature(device_id, sensor_value)

    def _legacy_room_reading(self, entity_id: str) -> float | None:
        """The single legacy room sensor's reading, refusing self-references."""
        # Feeding an entity this integration provides would write our own
        # register back into itself: `qvantum_extern_rumstemperatur` mirrors
        # holding 14, so the loop would hold the last value forever (measured
        # 2026-11-28: frozen at 20.3 °C while the house mean was 20.7, a fresh
        # write every poll and no error). The picker excludes our entities, but
        # an option set earlier, or through a service, must not loop either.
        if self._feeds_its_own_register(entity_id):
            # Warn on the transition, not every tick, and keep the flag true only
            # while the source really is ours: an option change applies in place
            # without a reload, so a corrected source must clear it again.
            if not self._external_room_feed_self_reference:
                _LOGGER.warning(
                    "External room temperature feed ignores %s: it is provided "
                    "by this integration, so feeding it back would loop",
                    entity_id,
                )
            self._external_room_feed_self_reference = True
            return None
        if self._external_room_feed_self_reference:
            _LOGGER.info(
                "External room temperature feed resumed with %s", entity_id
            )
            self._external_room_feed_self_reference = False
        return self._read_room_sensor(entity_id)

    def _read_room_sensor(self, entity_id: str) -> float | None:
        """One room sensor's numeric state, or ``None`` when unusable."""
        state = self.hass.states.get(entity_id)
        if state is None:
            _LOGGER.debug(
                "External room temperature feed source %s is missing", entity_id
            )
            return None
        try:
            sensor_value = float(state.state)
        except (TypeError, ValueError):
            _LOGGER.debug(
                "External room temperature feed source %s has non-numeric state %s",
                entity_id,
                state.state,
            )
            return None
        if not math.isfinite(sensor_value):
            return None
        return sensor_value

    def _select_house_room(self, entities: list[str]) -> float | None:
        """The coldest plausible adjusted room across the configured sensors."""
        readings: dict[str, float] = {}
        for entity_id in entities:
            if self._feeds_its_own_register(entity_id):
                if entity_id not in self._room_sensor_self_reference:
                    _LOGGER.warning(
                        "External room temperature feed ignores %s: it is "
                        "provided by this integration, so feeding it back "
                        "would loop",
                        entity_id,
                    )
                    self._room_sensor_self_reference.add(entity_id)
                continue
            value = self._read_room_sensor(entity_id)
            if value is not None:
                readings[entity_id] = value
        selection = select_house_room(readings, self.room_sensor_offsets)
        if selection is None:
            self._house_room_selection = None
            return None
        self._house_room_selection = {
            "entity_id": selection.entity_id,
            "raw_c": selection.raw_c,
            "offset_k": selection.offset_k,
            "adjusted_c": selection.adjusted_c,
            "sensors": dict(readings),
        }
        return selection.adjusted_c

    async def _async_write_room_temperature(
        self, device_id: str, sensor_value: float
    ) -> None:
        """EMA, range-clamp and write one fed room temperature."""
        now = time.monotonic()
        if self._external_room_ema_value is None or self._external_room_ema_ts is None:
            ema = sensor_value
        else:
            elapsed = max(0.0, now - self._external_room_ema_ts)
            alpha = 1.0 - math.exp(-elapsed / EXTERNAL_ROOM_TEMP_EMA_TAU)
            ema = self._external_room_ema_value + alpha * (
                sensor_value - self._external_room_ema_value
            )
        self._external_room_ema_value = ema
        self._external_room_ema_ts = now

        value = round(ema, 1)
        documented = metric_range("room_temp_external")
        if documented is not None:
            minimum, maximum = documented
            value = min(max(value, minimum), maximum)

        try:
            await self.async_write_metric(device_id, "room_temp_external", value)
        except (HomeAssistantError, APIConnectionError) as err:
            self._external_room_write_errors += 1
            _LOGGER.warning(
                "Failed to feed external room temperature %s to device %s: %s",
                value,
                device_id,
                err,
            )
            return

        self._external_room_last_value = value
        self._external_room_last_write_ts = dt_util.utcnow().isoformat()
        # Mirror into the last poll result (no listener notify: calling
        # async_set_updated_data would restart the poll schedule from the feed
        # timer). The next poll reads the value back from the pump anyway.
        if isinstance(self.data, dict):
            values = self.data.get("values")
            if isinstance(values, dict):
                values["room_temp_external"] = value

    def _get_enabled_metrics(self, device_id: str) -> list[str]:
        """Return enabled metrics for a device, cached until a registry changes."""
        cached = self._enabled_metrics_cache.get(device_id)
        if cached is not None:
            return list(cached)
        metrics = self._compute_enabled_metrics(device_id)
        self._enabled_metrics_cache[device_id] = metrics
        return list(metrics)

    @callback
    def _handle_registry_updated(self, event: Event) -> None:
        """Drop cached metrics only for this entry's registry changes."""
        if self._registry_event_affects_entry(event):
            self._invalidate_enabled_metrics_cache(event)

    def _registry_event_affects_entry(self, event: Event) -> bool:
        """Return True when a registry event touches this config entry.

        Entity and device registry events are global; without this filter
        every registry change in Home Assistant cleared the metrics cache.
        """
        data = event.data or {}
        entity_id = data.get("entity_id")
        if entity_id is not None:
            if entity_id in self._known_entity_ids:
                # Removed entities are gone from the registry, so a previously
                # seen id is the only way to recognize them.
                if data.get("action") == "remove":
                    self._known_entity_ids.discard(entity_id)
                return True
            entity_entry = er.async_get(self.hass).async_get(entity_id)
            if (
                entity_entry is None
                or entity_entry.config_entry_id != self.config_entry.entry_id
            ):
                return False
            self._known_entity_ids.add(entity_id)
            return True

        device_id = data.get("device_id")
        if device_id is None:
            return False
        if device_id in self._known_device_ids:
            if data.get("action") == "remove":
                self._known_device_ids.discard(device_id)
            return True
        device_entry = dr.async_get(self.hass).async_get(device_id)
        # A device belongs to exactly one config entry; ``config_entries`` is
        # deprecated and stops working in HA 2027.10.
        if (
            device_entry is None
            or device_entry.config_entry_id != self.config_entry.entry_id
        ):
            return False
        self._known_device_ids.add(device_id)
        return True

    @callback
    def _invalidate_enabled_metrics_cache(self, _event: object = None) -> None:
        """Drop cached metrics after an entity or device registry change."""
        self._enabled_metrics_cache.clear()

    def _compute_enabled_metrics(self, device_id: str) -> list[str]:
        """Get list of enabled metrics for a device based on entity registry."""
        from .entity import (
            _coordinator_config_entry_id,
            async_get_qvantum_device_entry,
            extract_metric_key,
        )

        # The full-payload transports share one default entity set: only the
        # cloud API returns a curated subset.
        full_payload = is_full_payload(self)
        default_metrics = (
            DEFAULT_ENABLED_MODBUS_METRICS
            if full_payload
            else DEFAULT_ENABLED_HTTP_METRICS
        )

        device_entry = async_get_qvantum_device_entry(
            self.hass,
            device_id,
            _coordinator_config_entry_id(self),
        )
        if device_entry:
            self._known_device_ids.add(device_entry.id)
            registry = er.async_get(self.hass)
            enabled_metrics = set()
            known_metrics = set()

            # Known metrics include the default metrics always.
            # HTTP-only disabled metrics are only known in HTTP mode.
            # Modbus disabled metrics are known in Modbus mode.
            allowed_metrics = set(default_metrics)
            if full_payload:
                allowed_metrics |= set(DEFAULT_DISABLED_MODBUS_METRICS)
            else:
                allowed_metrics |= set(DEFAULT_DISABLED_HTTP_METRICS)

            for entity in er.async_entries_for_device(
                registry, device_entry.id, include_disabled_entities=True
            ):
                if entity.unique_id.startswith("qvantum_") and entity.unique_id.endswith(
                    f"_{device_id}"
                ):
                    metric_key = extract_metric_key(entity.unique_id, device_id)
                    self._known_entity_ids.add(entity.entity_id)

                    if metric_key in allowed_metrics:
                        known_metrics.add(metric_key)
                        if entity.disabled_by is None:
                            enabled_metrics.add(metric_key)
            _LOGGER.debug(
                "Known metrics for device %s: %s", device_id, sorted(known_metrics)
            )
            _LOGGER.debug(
                "Enabled metrics for device %s: %s", device_id, sorted(enabled_metrics)
            )

            # Always include required metrics; Modbus-only intermediate metrics are
            # only needed when Modbus is enabled (they don't exist in the HTTP API).
            final_metrics = set(REQUIRED_METRICS)
            if full_payload:
                final_metrics.update(REQUIRED_MODBUS_METRICS)

            if not known_metrics:
                # First setup: no registry entries yet - include all default metrics
                final_metrics.update(default_metrics)
            else:
                # Include all currently enabled metrics plus any new defaults not in registry
                final_metrics.update(enabled_metrics)
                for metric in default_metrics:
                    if metric not in known_metrics:
                        final_metrics.add(metric)
                        if default_metric_creates_entity(metric):
                            _LOGGER.debug(
                                "Adding new default metric '%s' for device %s since it's not in the registry",
                                metric,
                                device_id,
                            )

            _LOGGER.debug(
                "Final enabled metrics for device %s: %s",
                device_id,
                sorted(final_metrics),
            )

            return sorted(final_metrics)

        _LOGGER.debug(
            "No device registry entry found for device %s, returning all default enabled metrics",
            device_id,
        )
        # Always include required metrics; the Modbus-only intermediate metrics
        # only exist where the payload carries them.
        final_metrics = set(default_metrics)
        final_metrics.update(REQUIRED_METRICS)
        if full_payload:
            final_metrics.update(REQUIRED_MODBUS_METRICS)
        return sorted(final_metrics)

    def _process_settings_data(self, settings_data: dict) -> dict[str, Any]:
        """Process raw settings data into a dictionary.

        Args:
            settings_data: Raw settings response from API

        Returns:
            Dictionary mapping setting names to values
        """
        settings_dict = {}
        settings_list = settings_data.get("settings", [])

        if not isinstance(settings_list, list):
            _LOGGER.warning("Settings data is not a list: %s", type(settings_list))
            return settings_dict

        for setting in settings_list:
            if not isinstance(setting, dict):
                _LOGGER.warning(
                    "Invalid setting format, expected dict: %s", type(setting)
                )
                continue

            name = setting.get("name")
            value = setting.get("value")

            if name is None or value is None:
                _LOGGER.warning("Setting missing name or value: %s", setting)
                continue

            settings_dict[name] = value

        alias_heating_curve_settings(settings_dict)
        _LOGGER.debug("Processed %d settings", len(settings_dict))
        return settings_dict

    def _derive_tap_water_capacity(self, values: dict) -> None:
        """Reconcile the capacity level with the start/stop pair the pump holds.

        The pair is the truth: those are the temperatures that heat the tank,
        the level is only the app's label for them. Modbus reports no level at
        all (no holding register carries it), so it is derived from the pair;
        cloud reports both, and they can diverge — writing ``tap_water_start`` /
        ``tap_water_stop`` directly leaves the cloud's level behind. A pump can
        also move the pair on its own (reported on a QE-4, 2026-10-22: 55/71 ->
        55/65 with no user action) while the app still shows level 5.

        A pair outside the table is no longer rounded to the nearest level: that
        showed a plausible but wrong number, which is worse than nothing when an
        automation compares it. The level key is kept (filled in with the
        derived level on Modbus, the transport's own label on cloud) so the
        number entity still exists, reads its state from the pair and reports
        ``unknown``; ``_async_sync_tap_water_capacity_issue`` raises a repair
        issue naming the pair.
        """
        tap_start = values.get("tap_water_start")
        tap_stop = values.get("tap_water_stop")
        reported = values.get("tap_water_capacity_target")
        override = getattr(self, "_tap_water_pair_override", None)
        override_matches = bool(
            override and (tap_start, tap_stop) == override.get("applied_pair")
        )
        capacity = None
        capacity_pair = (
            override["original_pair"]
            if override_matches
            else (tap_start, tap_stop)
        )
        if capacity_pair[0] is not None and capacity_pair[1] is not None:
            capacity = TAP_WATER_CAPACITY_MAPPINGS.get(capacity_pair)
        # Keep the transport's own label when there is one. When there is none
        # (Modbus) the key is filled in anyway — with None for an unmapped pair,
        # so the entity is created and can report `unknown` instead of vanishing.
        if reported is None:
            values["tap_water_capacity_target"] = capacity
        # Only a numeric pair can be judged against the table at all; the level
        # the old table would name is *not* part of the mismatch any more — the
        # table predates the firmware change, so a level number would point at
        # one the pump no longer uses.
        pair_is_numeric = nearest_tap_water_capacity_level(tap_stop) is not None

        # One issue, for the one situation the user can act on: a pair that is
        # not in our table at all. A transport label that disagrees with the pair
        # is *not* one — the level is our own label derived from the pair, the
        # cloud's is the app's, and the entity already reports both (state from
        # the pair, ``reported_capacity`` from the app). Raising an unfixable
        # warning about a label nothing in Home Assistant can move only asks the
        # user to reconcile two numbers the integration has already decided
        # between.
        mismatch = None
        pair_known = tap_start is not None and tap_stop is not None
        if capacity is None and pair_known and pair_is_numeric and not override_matches:
            # A pair that is not a number is not a level either, but nothing can
            # be said about which one it is close to — no issue for that.
            mismatch = {"kind": "unmapped", "start": tap_start, "stop": tap_stop}
        self._tap_water_capacity_mismatch = mismatch

    def _tap_water_capacity_issue_id(self, kind: str | None = None) -> str:
        """Repair issue id per kind: the two situations must not share one."""
        entry_id = getattr(getattr(self, "config_entry", None), "entry_id", None)
        suffix = f"_{kind}" if kind else ""
        return f"tap_water_capacity_mismatch{suffix}_{entry_id or 'entry'}"

    def _tap_water_capacity_issue_allowed(self) -> bool:
        """False when this transport cannot change the pair at all.

        On a read-only Modbus link the temperatures were moved by the app or the
        cloud and the integration has no write path back, so the issue would ask
        for something that cannot be done from Home Assistant. Current firmware
        almost always holds a pair outside the table, so it would nag forever
        about a setting nobody can correct here.
        """
        client = getattr(self, "client", None)
        read_only = self.modbus_enabled and getattr(client, "writable", None) is False
        return not read_only

    def _async_sync_tap_water_capacity_issue(self) -> None:
        """Raise the issue for the current mismatch and clear the other kind."""
        mismatch = getattr(self, "_tap_water_capacity_mismatch", None)
        if mismatch is not None and not self._tap_water_capacity_issue_allowed():
            # Cleared rather than left standing: turning writes off must not
            # leave yesterday's notification behind.
            mismatch = None
        kind = None if mismatch is None else str(mismatch["kind"])
        # The legacy unsuffixed id was raised by releases up to 2026.10.18; it
        # lives in HA's issue store across restarts, so an upgrading installation
        # would keep it next to the new one forever unless it is cleared here
        # (a no-op once it is gone).
        for candidate in (None, "unmapped", "level_conflict"):
            if kind is not None and candidate == kind:
                continue  # the current kind is created below
            ir.async_delete_issue(
                self.hass, DOMAIN, self._tap_water_capacity_issue_id(candidate)
            )
        if mismatch is None:
            return
        if kind == "unmapped":
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._tap_water_capacity_issue_id("unmapped"),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="tap_water_capacity_unmapped",
                translation_placeholders={
                    "start": str(mismatch["start"]),
                    "stop": str(mismatch["stop"]),
                },
            )

    async def _sync_modbus_extra_dhw_timer(
        self, values: dict[str, Any], *, poll_started: float
    ) -> None:
        """Cancel the HA extra-DHW restore timer when Modbus reports Extra is off.

        Extra DHW can be stopped on the heat pump (display or its own timeout)
        without going through ``set_extra_tap_water``. The local ``tap_stop``
        sensor is the restore deadline, so it must be cleared too.

        A poll that started before Extra was written must not cancel the timer
        just scheduled for that write.
        """
        timer = self.extra_dhw
        restore_at = getattr(timer, "restore_at", None)
        if not isinstance(restore_at, (int, float)):
            return
        extra = values.get("extra_tap_water")
        if extra is None or _is_extra_dhw_on(extra):
            values["tap_stop"] = int(restore_at)
            return
        armed_at = getattr(timer, "armed_at", None)
        if isinstance(armed_at, (int, float)) and armed_at > poll_started:
            values["tap_stop"] = int(restore_at)
            return
        await timer.async_clear()
        values.pop("tap_stop", None)
        _LOGGER.debug("Cleared extra-DHW restore timer; extra DHW is off")

    async def _refresh_modbus_sw_version(self) -> None:
        """Refresh the display firmware version from input registers 191-193.

        The version only changes on a display firmware update, so the identity
        island is re-probed at most once per interval. A failed read never
        fails the poll; the last known version stays on the device.
        """
        if not isinstance(self.client, QvantumModbusClientProtocol):
            return
        now = time.monotonic()
        refreshed_at = self._sw_version_refreshed_at
        if (
            refreshed_at is not None
            and now - refreshed_at < MODBUS_SW_VERSION_REFRESH_INTERVAL
        ):
            return
        self._sw_version_refreshed_at = now
        try:
            probed = await self.client.probe_identity()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug(
                "Failed to refresh Modbus display firmware version: %s", err
            )
            return
        if not isinstance(probed, dict) or not isinstance(self._device, dict):
            return
        sw_version = probed.get("sw_version")
        if not sw_version or self._device.get("sw_version") == sw_version:
            return
        self._device["sw_version"] = sw_version
        await self._persist_device_state()
        await self._update_device_registry_sw_version(str(sw_version))

    async def _update_device_registry_sw_version(self, sw_version: str) -> None:
        """Write a refreshed Modbus display firmware version to the registry.

        Cloud firmware sync stays in the maintenance coordinator; Modbus only
        reports the display firmware.
        """
        try:
            from homeassistant.helpers import device_registry as dr

            from .entity import (
                _coordinator_config_entry_id,
                async_get_qvantum_device_entry,
            )

            device_id = self.device_id
            device_entry = async_get_qvantum_device_entry(
                self.hass, device_id, _coordinator_config_entry_id(self)
            )
            if device_entry is None or device_entry.sw_version == sw_version:
                return
            dr.async_get(self.hass).async_update_device(
                device_entry.id, sw_version=sw_version
            )
            _LOGGER.info(
                "Updated device registry firmware version for device %s to %s",
                device_id,
                sw_version,
            )
        except Exception as err:
            _LOGGER.debug(
                "Failed to update device registry firmware version: %s", err
            )

    async def async_update_data(self):
        """Fetch data from API endpoint."""
        try:
            await self._ensure_device()

            # Validate device information before accessing it
            if self._device is None:
                raise UpdateFailed("No devices found")
            if not isinstance(self._device, dict):
                raise UpdateFailed(f"Invalid device data type: {type(self._device)}")
            device_id = self._device.get("id")
            if not device_id:
                raise UpdateFailed("Device ID not found in device data")

            # Get enabled metrics for this device
            enabled_metrics = self._get_enabled_metrics(device_id)
            _LOGGER.debug(
                "Fetching data for device %s with %d enabled metrics",
                device_id,
                len(enabled_metrics),
            )

            # Fetch metrics and settings concurrently for better performance.
            # Create explicit tasks so a failure in one cancels the other
            # instead of leaving an orphaned request running past the poll.
            poll_started = time.monotonic()
            metrics_task = asyncio.ensure_future(
                self.client.get_metrics(
                    device_id, enabled_metrics=enabled_metrics
                )
            )
            settings_task = asyncio.ensure_future(self.client.get_settings(device_id))
            try:
                data, settings = await asyncio.gather(metrics_task, settings_task)
            except BaseException:
                for task in (metrics_task, settings_task):
                    task.cancel()
                await asyncio.gather(
                    metrics_task, settings_task, return_exceptions=True
                )
                raise
            if (
                self.modbus_enabled
                and isinstance(data, dict)
                and isinstance(data.get("metrics"), dict)
            ):
                data["metrics"]["latency"] = int(
                    (time.monotonic() - poll_started) * 1000
                )

            # Validate response data
            if not isinstance(data, dict):
                raise UpdateFailed(f"Invalid metrics data type: {type(data)}")
            if not isinstance(settings, dict):
                raise UpdateFailed(f"Invalid settings data type: {type(settings)}")

            # Extract metrics from API response
            metrics_dict = data.get("metrics", {})
            _LOGGER.debug("Metrics data: %s", metrics_dict)

            # Post process metrics for UI
            # When hp_status reports 0 (idle), derive a more specific value from
            # compressor_state using the same 5-state hp_status schema:
            #   0=Idle, 1=Defrosting, 2=Hot water, 3=Heating, 4=Cooling
            if (
                metrics_dict.get("hp_status") == 0
                and "compressor_state" in metrics_dict
            ):
                comp = metrics_dict["compressor_state"]
                metrics_dict["hp_status"] = _COMPRESSOR_TO_HP_STATUS_MAP.get(comp, 0)

            if "active_alarms" in metrics_dict:
                metrics_dict["alarm_active"] = int(
                    metrics_dict["active_alarms"] > 0
                )

            # Process settings data
            settings_dict = self._process_settings_data(settings)
            _LOGGER.debug("Settings data: %s", settings_dict)

            # Detect and log conflicts where settings override metrics
            overlapping_keys = metrics_dict.keys() & settings_dict.keys()
            for conflict_key in overlapping_keys:
                metrics_value = metrics_dict.get(conflict_key)
                settings_value = settings_dict.get(conflict_key)
                if metrics_value != settings_value:
                    _LOGGER.debug(
                        "Key conflict for device %s on '%s': using settings value over metrics value",
                        device_id,
                        conflict_key,
                    )
            # Merge metrics and settings into unified values structure
            # Settings take precedence over metrics in case of conflicts
            values = {**metrics_dict, **settings_dict}
            alias_heating_curve_settings(values)

            if self.modbus_enabled:
                await self._sync_modbus_extra_dhw_timer(values, poll_started=poll_started)
                await self._refresh_modbus_sw_version()

            self._count_defrosts(values)
            await self._async_fan_adapt_step(values)
            self._derive_tap_water_capacity(values)
            self._async_sync_tap_water_capacity_issue()
            self._calculate_cop(values)
            self._calculate_dhw_meter(values)

            # Derived on both transports: the efficiency coordinator's heat-loss
            # and thermal fits read this sensor's hourly means, and they are
            # transport-agnostic. At the cloud's 120 s poll the series is a coarse
            # staircase — one 0.1 kWh step reads 3 kW — but the hourly mean is the
            # energy over that hour, which is what the fits consume.
            self._calculate_heating_power(values)

            # The load term reads the two-hour rolling mean (published once
            # 30 minutes of evidence exists), not the instantaneous figure, so
            # the staircase aliases it no more than it aliases the hourly means:
            # a mean over the window *is* the energy over the window. Measured 2026-11-20 on a cloud entry: `heatingpower`
            # derived 1465.7 W and 2368.2 W from 0.1 kWh steps at a 120 s poll.
            self._calculate_heating_power_mean(values)
            self._calculate_vent_estimate(values)
            # After the windows have moved: the persisted snapshot is what a
            # restart resumes from, and saving it one poll behind would always
            # lose the newest booked interval (the one that can sit on the gate).
            await self._persist_cop_state()

            if self.modbus_enabled:
                self._calculate_dhw_power(values)
                self._calculate_tap_water_cap(values)
                self._persist_dhw_state()

            _LOGGER.debug("Final values: %s", values)

            # Validate we have some data
            if not values:
                _LOGGER.warning("No data received from API for device %s", device_id)

            result = {"device": self._device, "values": values}

            _LOGGER.debug(
                "Successfully fetched data for device %s: %d values",
                device_id,
                len(values),
            )

            # A successful poll clears any Retry-After backoff.
            self._restore_poll_interval()

            return result

        except UpdateFailed:
            # Already a coordinator verdict (device lookup, payload validation).
            # Re-wrapping it as an API error hid the real reason and attached a
            # traceback to every ordinary failure.
            raise
        except APIAuthError as err:
            _LOGGER.error(
                "Authentication error for device %s: %s",
                self._logged_device_id(),
                err,
            )
            if self.modbus_enabled:
                raise UpdateFailed(f"Authentication failed: {err}") from err
            raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
        except APIConnectionError as err:
            _LOGGER.error(
                "Error communicating with API for device %s: %s",
                self._logged_device_id(),
                err,
            )
            raise UpdateFailed(f"Error communicating with API: {err}") from err
        except APIRateLimitError as err:
            # Cloud throttling is expected under load; warn without a traceback
            # instead of logging an unexpected error on every poll.
            self._apply_rate_limit_backoff(getattr(err, "retry_after", None))
            _LOGGER.warning(
                "Rate limit exceeded for device %s: %s",
                self._logged_device_id(),
                err,
            )
            raise UpdateFailed(f"Rate limit exceeded: {err}") from err
        except TimeoutError as err:
            _LOGGER.error(
                "Timeout fetching data for device %s",
                self._logged_device_id(),
            )
            raise UpdateFailed("Request timeout") from err
        except Exception as err:
            _LOGGER.error(
                "Unexpected error fetching data for device %s: %s",
                self._logged_device_id(),
                err,
                exc_info=True,
            )
            raise UpdateFailed(f"Error communicating with API: {err}") from err

    def _logged_device_id(self) -> str:
        """Return a device id safe to include in error logs."""
        device = self._device
        if isinstance(device, dict):
            return str(device.get("id") or "unknown")
        return "unknown"
