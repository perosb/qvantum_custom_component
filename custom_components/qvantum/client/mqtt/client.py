"""MQTT transport client (POC).

A third ``QvantumClient`` implementation beside cloud HTTP and local Modbus.
It is deliberately Home-Assistant-free: the broker is reached through two
injected coroutines, so the HA layer owns the connection and this module stays
inside the vendored library.

    subscribe(topic, callback) -> unsubscribe callable
    publish(topic, payload, retain=False) -> None

The pump publishes a retained snapshot to ``state`` and answers writes on
``cmd-res``; this client never publishes availability — that topic belongs to
the publisher, and a second publisher on it would hide a dead pump.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ..constants import (
    DHW_MODE_EXTRA,
    DHW_MODE_NORMAL,
    TAP_WATER_CAPACITY_START_STOP,
)
from ..exceptions import TransportError
from ..models import MetricsPayload, SettingsPayload
from . import inventory, topics

_LOGGER = logging.getLogger(__name__)

#: Seconds to wait for a ``cmd-res`` before failing the write.
DEFAULT_RESPONSE_TIMEOUT = 5.0

SubscribeCallback = Callable[[str], Awaitable[Callable[[], None]]]
PublishCallback = Callable[..., Awaitable[None]]
MessageCallback = Callable[[str], None]


def _split_payload(
    payload: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Split an envelope payload into ``(metrics, settings)``.

    Two shapes are accepted, because the firmware and this POC's own topic differ:

    - the snapshot form — ``{"metrics": {...}, "settings": {...}}`` — which
      this POC's own tests publish and which carries the canonical keys already;
    - the firmware's **telemetry form**, a flat document of named items. Its item
      names are mapped through :mod:`inventory`, and anything the map does not
      know passes through unchanged so a new firmware item needs no release here.

    A payload that is neither returns ``(None, None)`` and is ignored, rather
    than being written into the cache as if it were a reading.
    """
    metrics = payload.get("metrics")
    settings = payload.get("settings")
    if isinstance(metrics, dict) or isinstance(settings, dict):
        return (
            metrics if isinstance(metrics, dict) else None,
            settings if isinstance(settings, dict) else None,
        )
    items = payload.get("items")
    flat = items if isinstance(items, dict) else payload
    if not flat or not all(isinstance(key, str) for key in flat):
        return None, None
    if isinstance(items, dict):
        return {inventory.canonical_key(k): v for k, v in items.items()}, None
    # A flat telemetry document: every value must look like a reading, or this
    # is not a payload we understand.
    if not all(
        isinstance(value, (int, float, str, bool)) or value is None
        for value in flat.values()
    ):
        return None, None
    return {inventory.canonical_key(k): v for k, v in flat.items()}, None


class QvantumMqttClient:
    """Transport-agnostic client backed by an MQTT broker."""

    def __init__(
        self,
        *,
        topic_prefix: str,
        serial: str,
        device_id: str,
        subscribe: SubscribeCallback,
        publish: PublishCallback,
        writable: bool = False,
        response_timeout: float = DEFAULT_RESPONSE_TIMEOUT,
        layout: topics.TopicLayout = topics.POC_LAYOUT,
    ) -> None:
        self._prefix = topic_prefix
        self._serial = serial
        self._device_id = device_id
        self._layout = layout
        self._subscribe = subscribe
        self._publish = publish
        self._writable = writable
        self._timeout = response_timeout

        self._metrics: dict[str, Any] = {}
        self._settings: dict[str, Any] = {}
        #: The last document per event topic, keyed by the layout's suffix
        #: (``events/parameters``, ``events/alarms``, ``events/compressor_state``).
        #: Stored as published, not merged into ``settings`` or ``metrics``:
        #: mapping the 55 parameter names, or an alarm package, onto entity keys
        #: is a decision of its own.
        self._events: dict[str, dict[str, Any]] = {}
        #: ``monotonic()`` of the last state message, for the age the coordinator
        #: publishes as ``latency``. A push transport has no round-trip to time.
        self._last_state_at: float | None = None
        self._unsubscribers: list[Callable[[], None]] = []
        self._listeners: list[Callable[[], None]] = []
        self._pending: asyncio.Future[dict[str, Any]] | None = None
        self._write_lock = asyncio.Lock()
        self._started = False
        self._first_state = asyncio.Event()
        # Optimistic until the pump's last will says otherwise: the retained
        # availability message arrives with the subscription, and a pump that
        # has never published one is not offline, it is simply quiet.
        self._online = True

    # -- lifecycle ---------------------------------------------------------

    async def async_start(
        self, *, wait_for_state: bool = True, timeout: float = 10.0
    ) -> None:
        """Subscribe to the pump's topics.

        A push transport has nothing to read until the first snapshot arrives,
        so the first refresh would race the broker. Wait for it here instead:
        the retained message lands in milliseconds, and a pump that never
        answers fails setup with a clear reason rather than an empty poll.

        Availability is read, never written: the publisher announces itself and
        sets its own last will, and this side publishing ``online`` on the same
        retained topic would both hide a dead pump and read back its own
        message as if it were the pump's.
        """
        if self._started:
            return
        # Optimistic until the retained availability message arrives with the
        # subscription, as on a fresh client: a restart of this object must not
        # inherit the ``False`` that ``close()`` left behind.
        self._online = True
        self._unsubscribers.append(
            await self._subscribe(
                topics.state_topic(self._prefix, self._serial, self._layout),
                self._handle_state,
            )
        )
        self._unsubscribers.append(
            await self._subscribe(
                topics.response_topic(self._prefix, self._serial, self._layout),
                self._handle_response,
            )
        )
        self._unsubscribers.append(
            await self._subscribe(
                topics.availability_topic(self._prefix, self._serial, self._layout),
                self._handle_availability,
            )
        )
        for suffix, topic in zip(
            self._layout.events,
            topics.event_topics(self._prefix, self._serial, self._layout),
            strict=True,
        ):
            self._unsubscribers.append(
                await self._subscribe(
                    topic,
                    lambda raw, _suffix=suffix: self._handle_events(_suffix, raw),
                )
            )
        self._started = True
        if wait_for_state:
            try:
                await asyncio.wait_for(self._first_state.wait(), timeout)
            except TimeoutError as err:
                raise TransportError(
                    f"No MQTT state on "
                    f"{topics.state_topic(self._prefix, self._serial, self._layout)} "
                    f"within {timeout}s"
                ) from err

    async def close(self) -> None:
        """Unsubscribe from the pump's topics. Never closes the broker.

        Nothing is published: the pump's availability topic is the pump's, and
        our shutdown is not its death. The local flag goes offline so a caller
        that keeps the object does not read a stale snapshot.
        """
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        self._online = False
        self._started = False
        if self._pending is not None and not self._pending.done():
            self._pending.set_exception(TransportError("MQTT client closed"))

    # -- push --------------------------------------------------------------

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` whenever a new snapshot arrives; returns a remover."""
        self._listeners.append(listener)

        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    def _handle_state(self, raw: str) -> None:
        payload = topics.decode_envelope(raw)
        if payload is None:
            _LOGGER.debug("Ignoring malformed MQTT state payload")
            return
        metrics, settings = _split_payload(payload)
        changed = False
        if isinstance(metrics, dict) and metrics != self._metrics:
            self._metrics = metrics
            changed = True
        if isinstance(settings, dict) and settings != self._settings:
            self._settings = settings
            changed = True
        self._last_state_at = time.monotonic()
        self._first_state.set()
        if not changed:
            # A publisher that republishes on a timer is not news. Waking the
            # coordinator for an identical payload would run the whole derived
            # pass for nothing.
            return
        for listener in list(self._listeners):
            listener()

    def _handle_events(self, suffix: str, raw: str) -> None:
        """Keep the last document published on one event topic.

        The display pushes its control parameters on ``events/parameters`` with a
        timestamp and ``uptime_us``, and alarm and compressor-state *packages* on
        two more topics. Each payload is stored as
        received — the names are the parameters API's, and which of them map onto
        entity keys is a decision this transport has not made. An
        envelope-wrapped document is accepted too: the display wraps what it
        *forwards*, so accepting both costs a branch and avoids depending on
        that detail.
        """
        payload = topics.decode_envelope(raw)
        if payload is None:
            try:
                document = json.loads(raw)
            except (TypeError, ValueError):
                _LOGGER.debug("Ignoring malformed MQTT events payload")
                return
            payload = document if isinstance(document, dict) else None
        if not payload:
            _LOGGER.debug("Ignoring empty MQTT events payload")
            return
        self._events[suffix] = payload
        for listener in list(self._listeners):
            listener()

    def _handle_response(self, raw: str) -> None:
        payload = topics.decode_envelope(raw)
        if payload is None:
            return
        if self._pending is not None and not self._pending.done():
            self._pending.set_result(payload)

    def _handle_availability(self, raw: str) -> None:
        """Track the pump's last will.

        Without this a dead pump keeps serving its last snapshot: the cache
        still answers, so every entity stays available with frozen values and
        nothing says they are old. The availability topic is the only signal
        that separates "nothing changed" from "nothing is there".

        The payload is the display's JSON document; a payload that cannot be
        read at all counts as offline, never as online.
        """
        online = bool(topics.decode_availability(raw))
        if online == self._online:
            return
        self._online = online
        for listener in list(self._listeners):
            listener()

    def _require_online(self) -> None:
        """Fail a read when the pump's last will says it is gone."""
        if not self._online:
            raise TransportError(
                f"The pump is offline on "
                f"{topics.availability_topic(self._prefix, self._serial, self._layout)}"
            )

    @property
    def online(self) -> bool:
        """Whether the pump last reported itself online."""
        return self._online

    @property
    def control_parameters(self) -> dict[str, Any] | None:
        """The last ``events/parameters`` payload, or ``None`` before the first."""
        return self._events.get(topics.PARAMETER_EVENTS)

    @property
    def events(self) -> dict[str, dict[str, Any]]:
        """The last payload per event topic, keyed by the layout's suffix."""
        return dict(self._events)

    # -- reads -------------------------------------------------------------

    async def get_metrics(
        self,
        device_id: str,
        enabled_metrics: list[str] | None = None,
    ) -> MetricsPayload:
        """Return the last snapshot; the pump pushes, we do not poll.

        ``latency`` is the **age of that snapshot** in milliseconds, not a
        round-trip: a push transport has nothing to time, and the snapshot's own
        ``latency`` belongs to whoever produced it — on a followed installation
        that is another instance's Modbus poll, which says nothing about this
        link.
        """
        self._require_online()
        if not self._metrics:
            raise TransportError("No MQTT state received yet")
        if enabled_metrics is None:
            metrics = dict(self._metrics)
        else:
            metrics = {
                key: value
                for key, value in self._metrics.items()
                if key in enabled_metrics
            }
        if self._last_state_at is not None:
            age_ms = (time.monotonic() - self._last_state_at) * 1000.0
            metrics["latency"] = int(age_ms)
        return {"metrics": metrics}

    async def get_settings(self, device_id: str) -> SettingsPayload:
        """Return the settings half of the last snapshot."""
        self._require_online()
        if not self._settings:
            raise TransportError("No MQTT state received yet")
        return {
            "settings": [
                {"name": name, "value": value}
                for name, value in self._settings.items()
            ]
        }

    # -- writes ------------------------------------------------------------

    @property
    def writable(self) -> bool:
        """Whether writes are allowed on this link."""
        return self._writable

    async def update_setting(
        self, device_id: str, name: str, value: Any
    ) -> dict[str, Any]:
        """Publish one setting and wait for the pump's acknowledgement."""
        return await self.update_settings(device_id, {name: value})

    async def update_settings(
        self, device_id: str, settings: dict[str, Any]
    ) -> dict[str, Any]:
        """Publish several settings in one command."""
        if not self._writable:
            raise TransportError("MQTT writes are disabled for this entry")
        if not settings:
            return {"status": "APPLIED"}
        await self._request(topics.VERB_SET, settings, label=sorted(settings))
        return {"status": "APPLIED"}

    async def send_command(
        self,
        device_id: str,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        writable_command: bool = True,
    ) -> dict[str, Any]:
        """Invoke a controller operation that is not a setting.

        The setpoint list, the compressor speed cap and anything else the
        pump exposes over a command rather than a register lands here: the
        state payload carries readings, ``set`` carries settings, and this is
        the third verb.

        ``writable_command`` is False for read-only operations, so a
        read-only link can still ask the pump questions.
        """
        if writable_command and not self._writable:
            raise TransportError("MQTT writes are disabled for this entry")
        payload = dict(args or {})
        response = await self._request(
            topics.VERB_COMMAND,
            {
                topics.COMMAND_NAME: name,
                topics.COMMAND_ARGS: payload,
            },
            label=name,
        )
        result = response.get(topics.RESPONSE_RESULT)
        return result if isinstance(result, dict) else {"result": result}

    async def get_telemetry(
        self, device_id: str, items: str | list[str] = "default"
    ) -> dict[str, Any]:
        """Ask the pump for a telemetry selection (pull, beside the push feed).

        The display publishes its configured ``items`` at ``frequency``; this is
        the display's on-demand read, for the first value
        without waiting out the interval, for items outside the published
        selection, and for a re-sync after a reconnect. It is a command
        round-trip, not a substitute for the interval.

        ``items`` is the selection the firmware validates: ``"default"``,
        ``"all"`` or a non-empty list of item keys.
        """
        if isinstance(items, str):
            if items not in ("default", "all"):
                raise ValueError(f"Unknown telemetry selection: {items}")
            selection: Any = items
        elif isinstance(items, (list, tuple)) and items:
            selection = [str(item) for item in items]
        else:
            raise ValueError(
                "items must be 'default', 'all' or a non-empty list of item keys"
            )
        return await self.send_command(
            device_id,
            "get_telemetry",
            {"items": selection},
            writable_command=False,
        )

    async def _request(
        self, verb: str, payload: dict[str, Any], *, label: Any
    ) -> dict[str, Any]:
        """Publish one request and return the pump's acknowledgement."""
        # Reads already fail fast when the last will says offline; a write that
        # waits five seconds for a pump that is known to be gone turns one clear
        # error into a timeout cascade in whatever called it.
        self._require_online()
        async with self._write_lock:
            loop = asyncio.get_running_loop()
            self._pending = loop.create_future()
            await self._publish(
                topics.command_topic(self._prefix, self._serial, self._layout),
                topics.encode_envelope(self._serial, {verb: payload}),
            )
            try:
                response = await asyncio.wait_for(self._pending, self._timeout)
            except TimeoutError as err:
                raise TransportError(
                    f"No MQTT response for {label} within {self._timeout}s"
                ) from err
            finally:
                self._pending = None
        if not response.get(topics.RESPONSE_OK):
            raise TransportError(
                f"MQTT request rejected: {response.get(topics.RESPONSE_ERROR)}"
            )
        return response

    async def set_indoor_temperature_target(
        self, device_id: str, temperature: float
    ) -> dict[str, Any]:
        return await self.update_setting(
            device_id, "indoor_temperature_target", temperature
        )

    async def set_indoor_temperature_offset(
        self, device_id: str, value: int
    ) -> dict[str, Any]:
        return await self.update_setting(device_id, "indoor_temperature_offset", value)

    async def set_curve_type_heating(
        self, device_id: str, value: int
    ) -> dict[str, Any]:
        return await self.update_setting(device_id, "curve_type_heating", int(value))

    async def set_heating_curve_point(
        self, device_id: str, metric_key: str, value: int
    ) -> dict[str, Any]:
        return await self.update_setting(device_id, metric_key, int(value))

    async def set_tap_water(
        self, device_id: str, start: int = 0, stop: int = 0
    ) -> dict[str, Any]:
        settings: dict[str, Any] = {}
        if start:
            settings["tap_water_start"] = start
        if stop:
            settings["tap_water_stop"] = stop
        return await self.update_settings(device_id, settings)

    async def set_tap_water_capacity_target(
        self, device_id: str, capacity: int
    ) -> dict[str, Any]:
        pair = TAP_WATER_CAPACITY_START_STOP.get(capacity)
        if pair is None:
            raise ValueError(f"Unknown tap-water capacity: {capacity}")
        start, stop = pair
        return await self.set_tap_water(device_id, start=start, stop=stop)

    async def set_fanspeedselector(
        self, device_id: str, preset_mode: str
    ) -> dict[str, Any]:
        return await self.update_setting(device_id, "fanspeedselector", preset_mode)

    async def set_extra_tap_water(
        self, device_id: str, minutes: int
    ) -> dict[str, Any]:
        """Write Extra/Normal only; the restore timer belongs to the caller."""
        mode = DHW_MODE_EXTRA if minutes else DHW_MODE_NORMAL
        return await self.update_setting(device_id, "extra_tap_water", mode)
