"""Config flow for Qvantum integration."""

from __future__ import annotations

import inspect
import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
    __version__ as ha_version,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
)

from .client.cloud import QvantumCloudClient
from .client.exceptions import APIAuthError, APIConnectionError, APIRateLimitError
from .client.modbus.device import IdentityProbeError, async_probe_identity
from .const import (
    CONF_CURVE_COP,
    CONF_CURVE_PRECHARGE,
    CONF_CURVE_ROOM_INTEGRAL,
    CONF_CURVE_SOLAR,
    CONF_CURVE_WIND,
    CONF_EXTERNAL_ROOM_TEMP_ENTITY,
    CONF_MODBUS_HOST,
    CONF_MODBUS_PORT,
    CONF_MODBUS_SCAN_INTERVAL,
    CONF_MODBUS_TCP,
    CONF_MODBUS_UNIT_ID,
    CONF_MODBUS_WRITE,
    CONF_MQTT_SERIAL,
    CONF_MQTT_TOPIC_PREFIX,
    CONF_MQTT_WRITE,
    CONF_TELEMETRY,
    CONF_TRANSPORT,
    CONFIG_VERSION,
    DEFAULT_MODBUS_HOST,
    DEFAULT_MODBUS_PORT,
    DEFAULT_MODBUS_SCAN_INTERVAL,
    DEFAULT_MODBUS_UNIT_ID,
    DEFAULT_MQTT_TOPIC_PREFIX,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_MODBUS_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    TRANSPORT_MODBUS,
    TRANSPORT_MQTT,
    VERSION,
    modbus_link_settings,
)
from .coordinator import resolve_transport
from .telemetry import CONSENT_GRANTED, async_load_state, async_set_consent

_LOGGER = logging.getLogger(__name__)

STEP_CLOUD_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)

def _modbus_user_schema(
    *,
    host: str = DEFAULT_MODBUS_HOST,
    port: int = DEFAULT_MODBUS_PORT,
    unit_id: int = DEFAULT_MODBUS_UNIT_ID,
    interval: int = DEFAULT_MODBUS_SCAN_INTERVAL,
    write_enabled: bool = False,
) -> vol.Schema:
    """Build the Modbus form, preserving submitted values on retry."""
    return vol.Schema(
        {
            vol.Required(CONF_MODBUS_HOST, default=host): str,
            vol.Optional(CONF_MODBUS_PORT, default=port): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=65535)
            ),
            vol.Optional(CONF_MODBUS_UNIT_ID, default=unit_id): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=247)
            ),
            vol.Optional(CONF_MODBUS_SCAN_INTERVAL, default=interval): vol.All(
                vol.Coerce(int), vol.Clamp(min=MIN_MODBUS_SCAN_INTERVAL)
            ),
            vol.Optional(CONF_MODBUS_WRITE, default=write_enabled): bool,
        }
    )


def _mqtt_user_schema(
    *,
    prefix: str = DEFAULT_MQTT_TOPIC_PREFIX,
    serial: str = "",
    write_enabled: bool = False,
) -> vol.Schema:
    """Build the MQTT form, preserving submitted values on retry."""
    return vol.Schema(
        {
            vol.Required(CONF_MQTT_TOPIC_PREFIX, default=prefix): str,
            vol.Required(CONF_MQTT_SERIAL, default=serial): str,
            vol.Optional(CONF_MQTT_WRITE, default=write_enabled): bool,
        }
    )

def _normalize_modbus_scan_interval(value: Any) -> int:
    """Coerce Modbus scan interval to int and enforce the configured minimum."""
    try:
        interval = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MODBUS_SCAN_INTERVAL
    return max(interval, MIN_MODBUS_SCAN_INTERVAL)


def _normalize_modbus_host(value: Any) -> str:
    """Strip host whitespace and fall back to the default when empty."""
    host = str(value or "").strip()
    return host or DEFAULT_MODBUS_HOST


def _external_room_temp_selector(hass: HomeAssistant | None) -> EntitySelector:
    """Single temperature-sensor picker for the external room temperature feed.

    Everything this integration provides is excluded, and that is not cosmetic.
    The feed writes whatever the picker points at into holding 14, and
    `sensor.<area>_qvantum_extern_rumstemperatur` is that register read back — a
    self-reference, so the loop writes its own last value forever (measured
    2026-11-28: frozen at 20.3 °C while the house mean was 20.7, with a fresh
    write every poll and no error). The pump's own probes (BT2, BT4, BT12…) are
    excluded for the same reason in a different form: feeding the pump a
    temperature it already reads adds nothing, and in the external mode it
    hides which reading the room term is actually built from.
    """
    # ``hass`` is absent in the schema-shape tests, which build the flow without
    # one; an empty exclusion list is the honest answer there, and the guard in
    # the feed covers an option set through any other route.
    own = (
        [
            entry.entity_id
            for entry in er.async_get(hass).entities.values()
            if entry.platform == DOMAIN
        ]
        if hass is not None
        else []
    )
    return EntitySelector(
        EntitySelectorConfig(
            domain="sensor",
            device_class="temperature",
            exclude_entities=own,
        )
    )


def _normalize_external_room_temp_entity(value: Any) -> str | None:
    """Return a stripped entity id, or None when the picker was cleared."""
    if not isinstance(value, str):
        return None
    entity_id = value.strip()
    return entity_id or None


def _apply_external_room_temp_option(
    result: dict[str, Any], value: Any
) -> dict[str, Any]:
    """Set or drop the external room temperature feed option in an options dict.

    An empty picker must remove the key entirely: the coordinator treats a
    present-but-empty value as unset, but a stale entry would keep showing up
    in exports and diagnostics.
    """
    entity_id = _normalize_external_room_temp_entity(value)
    if entity_id:
        result[CONF_EXTERNAL_ROOM_TEMP_ENTITY] = entity_id
    else:
        result.pop(CONF_EXTERNAL_ROOM_TEMP_ENTITY, None)
    return result


async def validate_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate cloud credentials and return a title."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    user_agent = f"Home Assistant/{ha_version} Qvantum/{VERSION}"
    api = QvantumCloudClient(
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        user_agent=user_agent,
        session=async_get_clientsession(hass),
    )
    try:
        await api.authenticate()
        device = await api.get_primary_device()
        if isinstance(device, dict):
            serial = device.get("serial")
            if serial is not None:
                serial = str(serial).strip() or None
            vendor = str(device.get("vendor") or "").strip()
            model = str(device.get("model") or "").strip()
            name = " ".join(part for part in (vendor, model) if part) or "Qvantum"
            title = f"{name} ({serial})" if serial else name
        else:
            serial = None
            title = "Qvantum"
        return {"title": title, "serial": serial}
    except APIAuthError as err:
        raise InvalidAuth from err
    except (APIConnectionError, APIRateLimitError) as err:
        raise CannotConnect from err
    finally:
        if hasattr(api, "close"):
            try:
                close_result = api.close()
                if inspect.isawaitable(close_result):
                    await close_result
            except Exception:
                _LOGGER.debug(
                    "Failed to close Qvantum API session in config flow validation",
                    exc_info=True,
                )


async def validate_modbus(
    hass: HomeAssistant, host: str, port: int, unit_id: int
) -> dict[str, Any]:
    """Probe the heat pump over Modbus TCP and return serial identity."""
    from homeassistant.components.modbus import async_get_temporary_unit
    from modbus_connection import ModbusTcpParams

    try:
        async with async_get_temporary_unit(
            hass, ModbusTcpParams(host=host, port=port), unit_id
        ) as unit:
            serial, sw_version = await async_probe_identity(unit)
    except IdentityProbeError as err:
        raise CannotConnect from err
    except HomeAssistantError as err:
        raise CannotConnect from err
    except Exception as err:
        _LOGGER.debug("Modbus probe failed", exc_info=True)
        raise CannotConnect from err
    return {
        "title": f"Qvantum ({serial})",
        "serial": serial,
        "sw_version": sw_version,
    }


async def _async_validate_cloud_step(
    hass: HomeAssistant, user_input: dict[str, Any], errors: dict[str, str]
) -> dict[str, Any] | None:
    """Validate cloud credentials, mapping failures onto form errors."""
    try:
        return await validate_input(hass, user_input)
    except CannotConnect:
        errors["base"] = "cannot_connect"
    except InvalidAuth:
        errors["base"] = "invalid_auth"
    except Exception:
        _LOGGER.exception("Unexpected exception")
        errors["base"] = "unknown"
    return None


async def _async_validate_modbus_step(
    hass: HomeAssistant,
    host: str,
    port: int,
    unit_id: int,
    errors: dict[str, str],
) -> dict[str, Any] | None:
    """Probe Modbus, mapping failures onto form errors."""
    try:
        return await validate_modbus(hass, host, port, unit_id)
    except CannotConnect:
        errors["base"] = "cannot_connect"
    except Exception:
        _LOGGER.exception("Unexpected exception")
        errors["base"] = "unknown"
    return None


class QvantumConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Qvantum Integration."""

    VERSION = CONFIG_VERSION

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Get the options flow for this handler."""
        return QvantumOptionsFlowHandler(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose cloud HTTP or local Modbus."""
        return self.async_show_menu(
            step_id="user",
            menu_options=["cloud", "modbus", "mqtt"],
        )

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up using a Qvantum account."""
        errors: dict[str, str] = {}
        if user_input is not None:
            info = await _async_validate_cloud_step(self.hass, user_input, errors)
            if info is not None:
                unique_id = info.get("serial") or info["title"]
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=info["title"],
                    data={
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_MODBUS_TCP: False,
                        CONF_MODBUS_WRITE: False,
                    },
                    options={
                        CONF_MODBUS_TCP: False,
                        CONF_MODBUS_WRITE: False,
                    },
                )
        return self.async_show_form(
            step_id="cloud",
            data_schema=STEP_CLOUD_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_modbus(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up using local Modbus TCP."""
        errors: dict[str, str] = {}
        host = DEFAULT_MODBUS_HOST
        port = DEFAULT_MODBUS_PORT
        unit_id = DEFAULT_MODBUS_UNIT_ID
        interval = DEFAULT_MODBUS_SCAN_INTERVAL
        write_enabled = False
        if user_input is not None:
            host = _normalize_modbus_host(user_input.get(CONF_MODBUS_HOST))
            port = int(user_input.get(CONF_MODBUS_PORT, DEFAULT_MODBUS_PORT))
            unit_id = int(user_input.get(CONF_MODBUS_UNIT_ID, DEFAULT_MODBUS_UNIT_ID))
            interval = _normalize_modbus_scan_interval(
                user_input.get(CONF_MODBUS_SCAN_INTERVAL, DEFAULT_MODBUS_SCAN_INTERVAL)
            )
            write_enabled = bool(user_input.get(CONF_MODBUS_WRITE, False))
            info = await _async_validate_modbus_step(
                self.hass, host, port, unit_id, errors
            )
            if info is not None:
                await self.async_set_unique_id(info["serial"])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=info["title"],
                    data={
                        CONF_MODBUS_TCP: True,
                        CONF_MODBUS_WRITE: write_enabled,
                        CONF_MODBUS_HOST: host,
                        CONF_MODBUS_PORT: port,
                        CONF_MODBUS_UNIT_ID: unit_id,
                    },
                    options={
                        CONF_MODBUS_TCP: True,
                        CONF_MODBUS_WRITE: write_enabled,
                        CONF_MODBUS_HOST: host,
                        CONF_MODBUS_PORT: port,
                        CONF_MODBUS_UNIT_ID: unit_id,
                        CONF_MODBUS_SCAN_INTERVAL: interval,
                    },
                )
        return self.async_show_form(
            step_id="modbus",
            data_schema=_modbus_user_schema(
                host=host,
                port=port,
                unit_id=unit_id,
                interval=interval,
                write_enabled=write_enabled,
            ),
            errors=errors,
        )

    async def async_step_mqtt(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up against an MQTT broker (POC).

        No validation round-trip: the pump may not be online yet, and the
        retained snapshot arrives on its own. A wrong serial simply leaves the
        entry without data until it is corrected.
        """
        prefix = DEFAULT_MQTT_TOPIC_PREFIX
        serial = ""
        write_enabled = False
        if user_input is not None:
            prefix = str(user_input.get(CONF_MQTT_TOPIC_PREFIX, "")).strip("/")
            serial = str(user_input.get(CONF_MQTT_SERIAL, "")).strip()
            write_enabled = bool(user_input.get(CONF_MQTT_WRITE, False))
            if prefix and serial:
                await self.async_set_unique_id(serial)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Qvantum MQTT ({serial})",
                    data={
                        CONF_TRANSPORT: TRANSPORT_MQTT,
                        CONF_MODBUS_TCP: False,
                        CONF_MODBUS_WRITE: False,
                        CONF_MQTT_TOPIC_PREFIX: prefix,
                        CONF_MQTT_SERIAL: serial,
                        CONF_MQTT_WRITE: write_enabled,
                    },
                    options={
                        CONF_TRANSPORT: TRANSPORT_MQTT,
                        CONF_MODBUS_TCP: False,
                        CONF_MODBUS_WRITE: False,
                        CONF_MQTT_TOPIC_PREFIX: prefix,
                        CONF_MQTT_SERIAL: serial,
                        CONF_MQTT_WRITE: write_enabled,
                    },
                )
        return self.async_show_form(
            step_id="mqtt",
            data_schema=_mqtt_user_schema(
                prefix=prefix, serial=serial, write_enabled=write_enabled
            ),
            errors={},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose cloud or Modbus when reconfiguring."""
        return self.async_show_menu(
            step_id="reconfigure",
            menu_options=["reconfigure_cloud", "reconfigure_modbus", "reconfigure_mqtt"],
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle reauthentication when the cloud session is no longer valid."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for fresh cloud credentials after an authentication failure."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            info = await _async_validate_cloud_step(self.hass, user_input, errors)
            if info is not None:
                await self.async_set_unique_id(info.get("serial") or info["title"])
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_USERNAME,
                        default=entry.data.get(CONF_USERNAME, ""),
                    ): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
        )

    def _reconfigure_entry(self) -> ConfigEntry:
        return self.hass.config_entries.async_get_entry(self.context["entry_id"])

    async def async_step_reconfigure_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reconfigure using a Qvantum account."""
        errors: dict[str, str] = {}
        config_entry = self._reconfigure_entry()
        if user_input is not None:
            info = await _async_validate_cloud_step(self.hass, user_input, errors)
            if info is not None:
                # Hand back when leaving Modbus, and when the account changes.
                # A password change on the same account keeps the curve running,
                # like a Modbus→Modbus reconfigure; a *different* account may
                # not be elevated, and then after the switch nothing could write
                # the table this entry last wrote. The destination's rights are
                # unknown at either point — the access level arrives with the
                # maintenance coordinator at setup — so the safe end state is
                # the pump's own Auto curve.
                from . import _async_hand_back_curve
                from .coordinator import resolve_transport

                leaving_modbus = (
                    resolve_transport(config_entry)
                    == TRANSPORT_MODBUS
                )
                same_account = (
                    config_entry.data.get(CONF_USERNAME)
                    == user_input[CONF_USERNAME]
                )
                if leaving_modbus or not same_account:
                    await _async_hand_back_curve(
                        self.hass, config_entry, reason="reconfiguring"
                    )
                return self.async_update_reload_and_abort(
                    config_entry,
                    unique_id=info.get("serial") or info["title"],
                    data={
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_MODBUS_TCP: False,
                        CONF_MODBUS_WRITE: False,
                    },
                    options={
                        CONF_MODBUS_TCP: False,
                        CONF_MODBUS_WRITE: False,
                        CONF_SCAN_INTERVAL: config_entry.options.get(
                            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                        ),
                    },
                    reason="reconfigure_successful",
                )
        return self.async_show_form(
            step_id="reconfigure_cloud",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_USERNAME,
                        default=config_entry.data.get(CONF_USERNAME, ""),
                    ): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure_modbus(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reconfigure using local Modbus TCP."""
        errors: dict[str, str] = {}
        config_entry = self._reconfigure_entry()
        _, host, port, unit_id = modbus_link_settings(config_entry)
        host = _normalize_modbus_host(host)
        interval = _normalize_modbus_scan_interval(
            config_entry.options.get(
                CONF_MODBUS_SCAN_INTERVAL, DEFAULT_MODBUS_SCAN_INTERVAL
            )
        )
        write_enabled = bool(
            config_entry.options.get(
                CONF_MODBUS_WRITE,
                config_entry.data.get(CONF_MODBUS_WRITE, False),
            )
        )
        if user_input is not None:
            host = _normalize_modbus_host(user_input.get(CONF_MODBUS_HOST))
            port = int(user_input.get(CONF_MODBUS_PORT, DEFAULT_MODBUS_PORT))
            unit_id = int(user_input.get(CONF_MODBUS_UNIT_ID, DEFAULT_MODBUS_UNIT_ID))
            interval = _normalize_modbus_scan_interval(
                user_input.get(CONF_MODBUS_SCAN_INTERVAL, DEFAULT_MODBUS_SCAN_INTERVAL)
            )
            write_enabled = bool(user_input.get(CONF_MODBUS_WRITE, False))
            info = await _async_validate_modbus_step(
                self.hass, host, port, unit_id, errors
            )
            if info is not None:
                # A move to Modbus without the write option cannot maintain a
                # table this entry wrote on another transport, and the writes-off
                # guard only covers a Modbus entry losing the option. Hand it
                # back first.
                from . import _async_hand_back_curve
                from .coordinator import resolve_transport

                if (
                    not write_enabled
                    and resolve_transport(config_entry)
                    != TRANSPORT_MODBUS
                ):
                    await _async_hand_back_curve(
                        self.hass, config_entry, reason="reconfiguring"
                    )
                reconfigure_options = {
                    CONF_MODBUS_TCP: True,
                    CONF_MODBUS_WRITE: write_enabled,
                    CONF_MODBUS_HOST: host,
                    CONF_MODBUS_PORT: port,
                    CONF_MODBUS_UNIT_ID: unit_id,
                    CONF_MODBUS_SCAN_INTERVAL: interval,
                }
                return self.async_update_reload_and_abort(
                    config_entry,
                    unique_id=info["serial"],
                    data={
                        CONF_MODBUS_TCP: True,
                        CONF_MODBUS_WRITE: write_enabled,
                        CONF_MODBUS_HOST: host,
                        CONF_MODBUS_PORT: port,
                        CONF_MODBUS_UNIT_ID: unit_id,
                    },
                    options=_apply_external_room_temp_option(
                        reconfigure_options,
                        config_entry.options.get(CONF_EXTERNAL_ROOM_TEMP_ENTITY),
                    ),
                    reason="reconfigure_successful",
                )
        return self.async_show_form(
            step_id="reconfigure_modbus",
            data_schema=_modbus_user_schema(
                host=host,
                port=port,
                unit_id=unit_id,
                interval=interval,
                write_enabled=write_enabled,
            ),
            errors=errors,
        )


    async def async_step_reconfigure_mqtt(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reconfigure onto an MQTT broker.

        No validation round-trip, for the same reason as a fresh entry: the
        pump may not be publishing yet, and the retained snapshot arrives on
        its own.
        """
        config_entry = self._reconfigure_entry()
        prefix = str(
            config_entry.options.get(
                CONF_MQTT_TOPIC_PREFIX,
                config_entry.data.get(CONF_MQTT_TOPIC_PREFIX, DEFAULT_MQTT_TOPIC_PREFIX),
            )
        )
        serial = str(
            config_entry.options.get(
                CONF_MQTT_SERIAL, config_entry.data.get(CONF_MQTT_SERIAL, "")
            )
        )
        write_enabled = bool(
            config_entry.options.get(
                CONF_MQTT_WRITE, config_entry.data.get(CONF_MQTT_WRITE, False)
            )
        )
        if user_input is not None:
            prefix = str(user_input.get(CONF_MQTT_TOPIC_PREFIX, "")).strip("/")
            serial = str(user_input.get(CONF_MQTT_SERIAL, "")).strip()
            write_enabled = bool(user_input.get(CONF_MQTT_WRITE, False))
            if prefix and serial:
                # MQTT cannot reach holding 22, so the user-defined table this
                # entry last wrote would run unsupervised with frozen trims.
                # A removal hands it back; so does leaving Modbus.
                from . import _async_hand_back_curve

                await _async_hand_back_curve(
                    self.hass, config_entry, reason="reconfiguring"
                )
                return self.async_update_reload_and_abort(
                    config_entry,
                    unique_id=serial,
                    data={
                        CONF_TRANSPORT: TRANSPORT_MQTT,
                        CONF_MODBUS_TCP: False,
                        CONF_MODBUS_WRITE: False,
                        CONF_MQTT_TOPIC_PREFIX: prefix,
                        CONF_MQTT_SERIAL: serial,
                        CONF_MQTT_WRITE: write_enabled,
                    },
                    options=_apply_external_room_temp_option(
                        {
                            CONF_TRANSPORT: TRANSPORT_MQTT,
                            CONF_MODBUS_TCP: False,
                            CONF_MODBUS_WRITE: False,
                            CONF_MQTT_TOPIC_PREFIX: prefix,
                            CONF_MQTT_SERIAL: serial,
                            CONF_MQTT_WRITE: write_enabled,
                        },
                        config_entry.options.get(CONF_EXTERNAL_ROOM_TEMP_ENTITY),
                    ),
                    reason="reconfigure_successful",
                )
        return self.async_show_form(
            step_id="reconfigure_mqtt",
            data_schema=_mqtt_user_schema(
                prefix=prefix, serial=serial, write_enabled=write_enabled
            ),
            errors={},
        )

def _curve_term_schema(curve) -> dict:
    """The optional curve-term switches, pre-filled from the coordinator.

    Off unless the coordinator says otherwise; an entry without a curve
    coordinator (cloud mode) gets no fields at all, because none of the terms
    exist there.
    """
    if curve is None:
        return {}
    terms = getattr(curve, "terms", {}) or {}
    defaults = {
        CONF_CURVE_SOLAR: bool(terms.get("solar", True)),
        CONF_CURVE_COP: bool(terms.get("cop_feedback", False)),
        CONF_CURVE_PRECHARGE: bool(terms.get("precharge", False)),
        CONF_CURVE_WIND: bool(terms.get("wind", False)),
        CONF_CURVE_ROOM_INTEGRAL: bool(terms.get("room_integral", True)),
    }
    return {
        vol.Optional(field, default=value): bool for field, value in defaults.items()
    }


class QvantumOptionsFlowHandler(OptionsFlow):
    """Handles the options flow."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize options flow."""
        super().__init__()
        self.options = dict(config_entry.options)
        self._config_entry = config_entry

    def _source_entry(self) -> ConfigEntry:
        return self._config_entry

    def _modbus_enabled(self) -> bool:
        entry = self._source_entry()
        return bool(
            self.options.get(
                CONF_MODBUS_TCP,
                entry.data.get(CONF_MODBUS_TCP, False),
            )
        )

    def _transport(self) -> str:
        """The entry's transport, for the branches that only apply to one."""
        return resolve_transport(self._source_entry())

    def _curve_enabled(self) -> bool:
        """Whether the advisory curve exists for this entry.

        The coordinator's presence is the gate now that every transport creates
        one; whether it may *write* is the coordinator's own `writable`.
        """
        return self._curve_coordinator() is not None

    def _curve_coordinator(self):
        """The curve coordinator, when this entry has one loaded.

        The optional curve terms belong to it (persisted in its own store), so
        the dialog reads its flags and writes back through ``async_set_terms``
        instead of keeping a second copy in the options payload.
        """
        runtime = getattr(self._source_entry(), "runtime_data", None)
        return getattr(runtime, "curve_coordinator", None)

    async def _async_apply_curve_terms(self, user_input) -> None:
        """Persist the term switches the dialog submitted, if any."""
        if not self._curve_enabled():
            return
        curve = self._curve_coordinator()
        if curve is None:
            return
        names = {
            "solar": CONF_CURVE_SOLAR,
            "room_integral": CONF_CURVE_ROOM_INTEGRAL,
            "cop_feedback": CONF_CURVE_COP,
            "precharge": CONF_CURVE_PRECHARGE,
            "wind": CONF_CURVE_WIND,
        }
        updates = {
            name: bool(user_input[field])
            for name, field in names.items()
            if user_input.get(field) is not None
        }
        if updates:
            await curve.async_set_terms(**updates)

    async def async_step_init(self, user_input=None):
        """Handle options flow for the current connection mode only."""
        if user_input is not None:
            if self._modbus_enabled():
                normalized = {
                    CONF_MODBUS_TCP: True,
                    CONF_MODBUS_WRITE: bool(user_input.get(CONF_MODBUS_WRITE, False)),
                    CONF_MODBUS_HOST: _normalize_modbus_host(
                        user_input.get(CONF_MODBUS_HOST, DEFAULT_MODBUS_HOST)
                    ),
                    CONF_MODBUS_PORT: int(
                        user_input.get(CONF_MODBUS_PORT, DEFAULT_MODBUS_PORT)
                    ),
                    CONF_MODBUS_UNIT_ID: int(
                        user_input.get(CONF_MODBUS_UNIT_ID, DEFAULT_MODBUS_UNIT_ID)
                    ),
                    CONF_MODBUS_SCAN_INTERVAL: _normalize_modbus_scan_interval(
                        user_input.get(CONF_MODBUS_SCAN_INTERVAL)
                    ),
                }
            else:
                normalized = {
                    CONF_MODBUS_TCP: False,
                    CONF_MODBUS_WRITE: False,
                    CONF_SCAN_INTERVAL: user_input.get(
                        CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                    ),
                }
            result = _apply_external_room_temp_option(
                {**self.options, **normalized},
                user_input.get(CONF_EXTERNAL_ROOM_TEMP_ENTITY),
            )
            await self._async_apply_telemetry_choice(user_input.get(CONF_TELEMETRY))
            await self._async_apply_curve_terms(user_input)
            return self.async_create_entry(title="", data=result)

        entry = self._source_entry()
        # The consent lives in its own store, not in the options payload.
        telemetry_state = await async_load_state(
            self.hass, self._config_entry.entry_id
        )
        telemetry_granted = (
            telemetry_state.get("consent") == CONSENT_GRANTED
        )
        if self._transport() == TRANSPORT_MQTT:
            # MQTT: nothing to poll (the broker pushes), so no interval — and the
            # curve's own options, because it writes settings through `set` just
            # as well as through a holding register.
            data_schema = vol.Schema(
                {
                    vol.Optional(
                        CONF_TELEMETRY, default=telemetry_granted
                    ): bool,
                    **_curve_term_schema(self._curve_coordinator()),
                }
            )
        elif self._modbus_enabled():
            data_schema = vol.Schema(
                {
                    vol.Required(
                        CONF_MODBUS_HOST,
                        default=self.options.get(
                            CONF_MODBUS_HOST,
                            entry.data.get(CONF_MODBUS_HOST, DEFAULT_MODBUS_HOST),
                        ),
                    ): str,
                    vol.Optional(
                        CONF_MODBUS_PORT,
                        default=self.options.get(
                            CONF_MODBUS_PORT,
                            entry.data.get(CONF_MODBUS_PORT, DEFAULT_MODBUS_PORT),
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                    vol.Optional(
                        CONF_MODBUS_UNIT_ID,
                        default=self.options.get(
                            CONF_MODBUS_UNIT_ID,
                            entry.data.get(
                                CONF_MODBUS_UNIT_ID, DEFAULT_MODBUS_UNIT_ID
                            ),
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=247)),
                    vol.Optional(
                        CONF_MODBUS_SCAN_INTERVAL,
                        default=_normalize_modbus_scan_interval(
                            self.options.get(
                                CONF_MODBUS_SCAN_INTERVAL, DEFAULT_MODBUS_SCAN_INTERVAL
                            )
                        ),
                    ): vol.All(
                        vol.Coerce(int), vol.Clamp(min=MIN_MODBUS_SCAN_INTERVAL)
                    ),
                    vol.Optional(
                        CONF_MODBUS_WRITE,
                        default=bool(
                            self.options.get(
                                CONF_MODBUS_WRITE,
                                entry.data.get(CONF_MODBUS_WRITE, False),
                            )
                        ),
                    ): bool,
                    vol.Optional(
                        CONF_TELEMETRY, default=telemetry_granted
                    ): bool,
                    vol.Optional(CONF_EXTERNAL_ROOM_TEMP_ENTITY): (
                        _external_room_temp_selector(self.hass)
                    ),
                    **_curve_term_schema(self._curve_coordinator()),
                }
            )
        else:
            data_schema = vol.Schema(
                {
                    vol.Required(
                        CONF_SCAN_INTERVAL,
                        default=self.options.get(
                            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                        ),
                    ): vol.All(vol.Coerce(int), vol.Clamp(min=MIN_SCAN_INTERVAL)),
                    vol.Optional(
                        CONF_TELEMETRY, default=telemetry_granted
                    ): bool,
                    # The curve runs here too, so its terms belong in the dialog.
                    **_curve_term_schema(self._curve_coordinator()),
                }
            )

        # Prefill (not default) the entity picker so clearing it omits the key
        # from the submitted form and removes the option; a vol default would
        # resurrect the old value on every save.
        existing_room_temp_entity = _normalize_external_room_temp_entity(
            self.options.get(CONF_EXTERNAL_ROOM_TEMP_ENTITY)
        )
        if existing_room_temp_entity:
            data_schema = self.add_suggested_values_to_schema(
                data_schema,
                {CONF_EXTERNAL_ROOM_TEMP_ENTITY: existing_room_temp_entity},
            )

        return self.async_show_form(step_id="init", data_schema=data_schema)

    async def _async_apply_telemetry_choice(self, choice: object) -> None:
        """Record a *changed* consent; an untouched box is not a decision.

        The checkbox reflects the stored state, so only a difference from it
        is an answer. Without this guard, opening the options for the scan
        interval would silently decline on behalf of a user who never decided.
        """
        state = await async_load_state(self.hass, self._config_entry.entry_id)
        current = state.get("consent")
        granted = bool(choice)
        if granted == (current == CONSENT_GRANTED):
            return
        await async_set_consent(
            self.hass, self._config_entry.entry_id, granted
        )


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""
