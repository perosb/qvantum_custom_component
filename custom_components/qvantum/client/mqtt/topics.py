"""Topic layout and message envelope for the MQTT transport (POC).

The envelope mirrors the display's own MQTT API: every message is

    {"hpid": "<serial>", "p": <payload>}

Qvantum signs their responses (``kid`` / ``signed_payload``) with a certificate
built into the display. We cannot, so this transport answers with a plain ``p``
and the difference is documented rather than faked.

Topics, all under ``<prefix>/<serial>``:

================  =========  ==============================================
topic             retained   payload
================  =========  ==============================================
``state``         yes        ``{"metrics": {...}, "settings": {...}}``
``cmd``           no         ``{"set": {name: value, ...}}`` or
                             ``{"cmd": {"name": ..., "args": {...}}}``
``cmd-res``       no         ``{"ok": true, "applied": {...}}`` or
                             ``{"ok": true, "result": {...}}``
``availability``  yes        ``{"status": "online"}`` / ``{"status": "offline",
                             "client_initiated_disconnect": <bool>}`` (last will)
================  =========  ==============================================

The three verbs are the three things a transport has to carry: **metrics**
(read), **settings** (read and write) and **commands** (the controller
operations that are neither, such as the setpoint list or the compressor speed
cap). ``set`` writes a canonical setting; ``cmd`` invokes an operation.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

#: Envelope keys, matching the display's own MQTT API.
ENVELOPE_SERIAL = "hpid"
ENVELOPE_PAYLOAD = "p"

#: Default suffixes appended to ``<prefix>/<serial>`` (this POC's own shape).
SUFFIX_STATE = "state"
SUFFIX_COMMAND = "cmd"
SUFFIX_RESPONSE = "cmd-res"
SUFFIX_AVAILABILITY = "availability"


@dataclass(frozen=True)
class TopicLayout:
    """The suffix each topic gets below ``<prefix>/<serial>``.

    ``POC_LAYOUT`` is this transport's own shape: the peer carries a whole
    snapshot, so reads and writes ride ``state`` / ``cmd`` / ``cmd-res``.

    ``DISPLAY_LAYOUT`` is the display's. It publishes **named telemetry items**
    instead of a snapshot and sends events on the topics below (the firmware's
    literals; how each one is composed with the prefix is the part a broker
    capture still has to settle — two of them carry a leading slash in the image,
    ``events/parameters`` does not, so the join differs somewhere). Its command
    object is not this POC's ``cmd`` verb either — see ``docs/mqtt-transport.md``.
    """

    state: str = SUFFIX_STATE
    command: str = SUFFIX_COMMAND
    response: str = SUFFIX_RESPONSE
    availability: str = SUFFIX_AVAILABILITY
    events: tuple[str, ...] = ()


POC_LAYOUT = TopicLayout()
#: The display publishes its control parameters on the first (the topic is
#: ``events/parameters`` — the payload is the parameter set), and alarm and
#: compressor-state *packages* on the other two.
PARAMETER_EVENTS = "events/parameters"
ALARM_EVENTS = "events/alarms"
COMPRESSOR_STATE_EVENTS = "events/compressor_state"
DISPLAY_LAYOUT = TopicLayout(
    events=(PARAMETER_EVENTS, ALARM_EVENTS, COMPRESSOR_STATE_EVENTS)
)

#: Availability payload, exactly as the display publishes it: a JSON document,
#: not the bare word.
#: The offline form carries ``client_initiated_disconnect`` — ``true`` when the
#: publisher disconnected on purpose, ``false`` for a last will (it died).
AVAILABILITY_STATUS = "status"
AVAILABILITY_STATUS_ONLINE = "online"
AVAILABILITY_STATUS_OFFLINE = "offline"
AVAILABILITY_CLIENT_INITIATED = "client_initiated_disconnect"
AVAILABILITY_ONLINE = AVAILABILITY_STATUS_ONLINE
AVAILABILITY_OFFLINE = AVAILABILITY_STATUS_OFFLINE

#: Payload verbs. ``set`` writes a canonical setting; ``cmd`` invokes a
#: controller operation that is not a setting (the setpoint list, the
#: compressor speed cap).
VERB_SET = "set"
VERB_COMMAND = "cmd"
COMMAND_NAME = "name"
COMMAND_ARGS = "args"
RESPONSE_OK = "ok"
RESPONSE_APPLIED = "applied"
RESPONSE_RESULT = "result"
RESPONSE_ERROR = "error"


def _base(prefix: str, serial: str) -> str:
    return f"{prefix.strip('/')}/{serial}"


def state_topic(prefix: str, serial: str, layout: TopicLayout = POC_LAYOUT) -> str:
    """Retained topic carrying the full metric and setting snapshot."""
    return f"{_base(prefix, serial)}/{layout.state}"


def command_topic(prefix: str, serial: str, layout: TopicLayout = POC_LAYOUT) -> str:
    """Topic the integration publishes writes to."""
    return f"{_base(prefix, serial)}/{layout.command}"


def response_topic(prefix: str, serial: str, layout: TopicLayout = POC_LAYOUT) -> str:
    """Topic the pump answers a write on."""
    return f"{_base(prefix, serial)}/{layout.response}"


def availability_topic(prefix: str, serial: str, layout: TopicLayout = POC_LAYOUT) -> str:
    """Topic carrying the online/offline document; the pump sets it as last will."""
    return f"{_base(prefix, serial)}/{layout.availability}"


def event_topics(
    prefix: str, serial: str, layout: TopicLayout = POC_LAYOUT
) -> tuple[str, ...]:
    """Every topic the peer pushes events on, in layout order.

    The display's ``events`` object carries only ``enabled`` — the topics are the
    firmware's own literals, not something the configuration names.
    """
    return tuple(f"{_base(prefix, serial)}/{suffix}" for suffix in layout.events)


def encode_availability(online: bool, *, client_initiated_disconnect: bool = False) -> str:
    """Serialise the display's availability document (retained)."""
    if online:
        return json.dumps(
            {AVAILABILITY_STATUS: AVAILABILITY_STATUS_ONLINE}, separators=(",", ":")
        )
    return json.dumps(
        {
            AVAILABILITY_STATUS: AVAILABILITY_STATUS_OFFLINE,
            AVAILABILITY_CLIENT_INITIATED: client_initiated_disconnect,
        },
        separators=(",", ":"),
    )


def decode_availability(raw: str | bytes | None) -> bool | None:
    """Whether the publisher says it is online, or ``None`` if unreadable.

    Accepts the display's JSON document and the bare ``online``/``offline``
    words an earlier run may still have retained, so a message published before
    the document form still reads correctly after an upgrade.
    """
    if raw is None:
        return None
    if isinstance(raw, bytes):
        try:
            raw = raw.decode()
        except UnicodeDecodeError:
            return None
    text = raw.strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered in (AVAILABILITY_STATUS_ONLINE, AVAILABILITY_STATUS_OFFLINE):
        return lowered == AVAILABILITY_STATUS_ONLINE
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    status = document.get(AVAILABILITY_STATUS)
    if not isinstance(status, str):
        return None
    status = status.lower()
    if status == AVAILABILITY_STATUS_ONLINE:
        return True
    if status == AVAILABILITY_STATUS_OFFLINE:
        return False
    return None


def encode_envelope(serial: str, payload: dict[str, Any]) -> str:
    """Serialise ``payload`` inside the ``{"hpid", "p"}`` envelope."""
    return json.dumps(
        {ENVELOPE_SERIAL: serial, ENVELOPE_PAYLOAD: payload},
        separators=(",", ":"),
    )


def decode_envelope(raw: str | bytes | None) -> dict[str, Any] | None:
    """Return the ``p`` object of an envelope, or ``None`` if it is malformed."""
    if raw is None:
        return None
    try:
        document = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    payload = document.get(ENVELOPE_PAYLOAD)
    return payload if isinstance(payload, dict) else None
