"""Tests for the MQTT transport POC (client side, no broker)."""

from __future__ import annotations

import asyncio
import json

import pytest

from custom_components.qvantum.client.exceptions import TransportError
from custom_components.qvantum.client.mqtt import (
    DISPLAY_LAYOUT,
    POC_LAYOUT,
    QvantumMqttClient,
    TopicLayout,
    availability_topic,
    command_topic,
    decode_availability,
    decode_envelope,
    encode_availability,
    encode_envelope,
    event_topics,
    response_topic,
    state_topic,
)

PREFIX = "qvantum"
SERIAL = "3010100244154033"
#: A layout that still names event topics. The display's own suffixes are gone
#: from the image, so the generic event path is pinned with a synthetic layout.
EVENT_LAYOUT = TopicLayout(events=("events/alarms", "events/compressor_state"))


class FakeBroker:
    """Minimal broker: records publishes and lets a test push messages."""

    def __init__(self) -> None:
        self.published: list[tuple[str, str, bool]] = []
        self.subscriptions: dict[str, object] = {}
        self.unsubscribed: list[str] = []

    async def subscribe(self, topic, callback):
        self.subscriptions[topic] = callback

        def _unsubscribe() -> None:
            self.subscriptions.pop(topic, None)
            self.unsubscribed.append(topic)

        return _unsubscribe

    async def publish(self, topic, payload, retain=False):
        self.published.append((topic, payload, retain))

    def deliver(self, topic, payload) -> None:
        callback = self.subscriptions.get(topic)
        assert callback is not None, f"nothing subscribed to {topic}"
        callback(payload)


def _client(
    broker: FakeBroker,
    *,
    writable: bool = True,
    timeout: float = 0.2,
    layout=POC_LAYOUT,
):
    return QvantumMqttClient(
        topic_prefix=PREFIX,
        serial=SERIAL,
        device_id="dev-1",
        subscribe=broker.subscribe,
        publish=broker.publish,
        writable=writable,
        response_timeout=timeout,
        layout=layout,
    )


def _without_age(payload: dict) -> dict:
    """The metrics without the injected ``latency`` (the snapshot's age).

    A push transport has no round-trip to time, so ``get_metrics`` reports how
    old the snapshot is instead. The age is asserted on its own below.
    """
    metrics = dict(payload["metrics"])
    metrics.pop("latency", None)
    return metrics


def _state(metrics: dict, settings: dict) -> str:
    return encode_envelope(SERIAL, {"metrics": metrics, "settings": settings})


def test_topics_are_built_under_prefix_and_serial():
    assert state_topic(PREFIX, SERIAL) == f"qvantum/{SERIAL}/state"
    assert command_topic(PREFIX, SERIAL) == f"qvantum/{SERIAL}/cmd"
    assert response_topic(PREFIX, SERIAL) == f"qvantum/{SERIAL}/cmd-res"
    assert availability_topic(PREFIX, SERIAL) == f"qvantum/{SERIAL}/availability"
    # A trailing slash on the prefix must not double up.
    assert state_topic("qvantum/", SERIAL) == f"qvantum/{SERIAL}/state"


def test_envelope_round_trip():
    raw = encode_envelope(SERIAL, {"set": {"curve_10": 30}})
    assert json.loads(raw) == {"hpid": SERIAL, "p": {"set": {"curve_10": 30}}}
    assert decode_envelope(raw) == {"set": {"curve_10": 30}}


@pytest.mark.parametrize(
    "raw",
    [None, "", "not json", "[]", '{"hpid":"x"}', '{"hpid":"x","p":[]}'],
)
def test_decode_envelope_rejects_malformed(raw):
    assert decode_envelope(raw) is None


async def test_start_subscribes_and_does_not_speak_for_the_pump():
    """Subscribes to availability but never publishes it.

    The display owns that topic: it announces itself and sets its own last will.
    A client that published ``online`` on the same retained topic would hide a
    dead pump, and its own subscription would read the message back as if the
    pump had sent it.
    """
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    assert set(broker.subscriptions) == {
        state_topic(PREFIX, SERIAL),
        response_topic(PREFIX, SERIAL),
        # The last will is what separates "nothing changed" from "nothing is
        # there"; without it a dead pump keeps serving its last snapshot.
        availability_topic(PREFIX, SERIAL),
    }
    assert broker.published == []


async def test_latency_is_the_age_of_the_snapshot(monkeypatch):
    """A push transport has no round-trip, so `latency` is how old the data is.

    The snapshot's own `latency` belongs to whoever produced it — on a followed
    installation that is another instance's Modbus poll, which says nothing
    about this link.
    """
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    now = 1000.0
    monkeypatch.setattr("custom_components.qvantum.client.mqtt.client.time.monotonic", lambda: now)
    broker.deliver(state_topic(PREFIX, SERIAL), _state({"bt1": 1.0, "latency": 42}, {}))
    first = (await client.get_metrics("dev-1"))["metrics"]["latency"]
    assert first == 0

    now += 12.5
    later = (await client.get_metrics("dev-1"))["metrics"]["latency"]
    assert later == 12_500


async def test_reads_are_served_from_the_pushed_snapshot():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    broker.deliver(
        state_topic(PREFIX, SERIAL),
        _state({"bt1": 3.2, "bt2": 20.4}, {"curve_10": 29, "curve_0": 20}),
    )

    metrics = await client.get_metrics("dev-1")
    assert _without_age(metrics) == {"bt1": 3.2, "bt2": 20.4}
    # The age of the snapshot, not a round-trip — and it travels even through
    # the filter, because freshness is a property of the link.
    assert isinstance(metrics["metrics"]["latency"], int)

    filtered = await client.get_metrics("dev-1", enabled_metrics=["bt1"])
    assert _without_age(filtered) == {"bt1": 3.2}
    assert "latency" in filtered["metrics"]

    settings = await client.get_settings("dev-1")
    assert settings == {
        "settings": [
            {"name": "curve_10", "value": 29},
            {"name": "curve_0", "value": 20},
        ]
    }


async def test_reads_fail_before_the_first_snapshot():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    with pytest.raises(TransportError, match="No MQTT state"):
        await client.get_metrics("dev-1")
    with pytest.raises(TransportError, match="No MQTT state"):
        await client.get_settings("dev-1")


async def test_listener_fires_on_every_snapshot():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    calls: list[int] = []
    remove = client.add_listener(lambda: calls.append(1))

    broker.deliver(state_topic(PREFIX, SERIAL), _state({"bt1": 1.0}, {}))
    broker.deliver(state_topic(PREFIX, SERIAL), _state({"bt1": 2.0}, {}))
    assert len(calls) == 2

    remove()
    broker.deliver(state_topic(PREFIX, SERIAL), _state({"bt1": 3.0}, {}))
    assert len(calls) == 2


async def test_malformed_state_is_ignored():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    broker.deliver(state_topic(PREFIX, SERIAL), "garbage")
    with pytest.raises(TransportError):
        await client.get_metrics("dev-1")


async def test_write_publishes_a_command_and_waits_for_the_response():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    async def _answer() -> None:
        await asyncio.sleep(0)
        broker.deliver(
            response_topic(PREFIX, SERIAL),
            encode_envelope(SERIAL, {"ok": True, "applied": {"curve_10": 30}}),
        )

    task = asyncio.create_task(_answer())
    result = await client.update_setting("dev-1", "curve_10", 30)
    await task

    assert result == {"status": "APPLIED"}
    topic, payload, retain = broker.published[-1]
    assert topic == command_topic(PREFIX, SERIAL)
    assert retain is False
    assert json.loads(payload) == {
        "hpid": SERIAL,
        "p": {"set": {"curve_10": 30}},
    }


async def test_write_times_out_without_a_response():
    broker = FakeBroker()
    client = _client(broker, timeout=0.05)
    await client.async_start(wait_for_state=False)

    with pytest.raises(TransportError, match="No MQTT response"):
        await client.update_setting("dev-1", "curve_10", 30)


async def test_write_rejected_by_the_pump():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    async def _reject() -> None:
        await asyncio.sleep(0)
        broker.deliver(
            response_topic(PREFIX, SERIAL),
            encode_envelope(SERIAL, {"ok": False, "error": "out of range"}),
        )

    task = asyncio.create_task(_reject())
    with pytest.raises(TransportError, match="out of range"):
        await client.update_setting("dev-1", "curve_10", 99)
    await task


async def test_writes_are_refused_when_disabled():
    broker = FakeBroker()
    client = _client(broker, writable=False)
    await client.async_start(wait_for_state=False)

    assert client.writable is False
    with pytest.raises(TransportError, match="writes are disabled"):
        await client.update_setting("dev-1", "curve_10", 30)


async def test_empty_write_is_a_no_op():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    assert await client.update_settings("dev-1", {}) == {"status": "APPLIED"}
    assert broker.published == []


async def test_tap_water_capacity_maps_to_the_start_stop_pair():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    async def _answer() -> None:
        await asyncio.sleep(0)
        broker.deliver(
            response_topic(PREFIX, SERIAL),
            encode_envelope(SERIAL, {"ok": True}),
        )

    task = asyncio.create_task(_answer())
    await client.set_tap_water_capacity_target("dev-1", 3)
    await task

    sent = json.loads(broker.published[-1][1])["p"]["set"]
    assert set(sent) == {"tap_water_start", "tap_water_stop"}


async def test_extra_tap_water_writes_the_mode_only():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    async def _answer() -> None:
        await asyncio.sleep(0)
        broker.deliver(
            response_topic(PREFIX, SERIAL),
            encode_envelope(SERIAL, {"ok": True}),
        )

    task = asyncio.create_task(_answer())
    await client.set_extra_tap_water("dev-1", 120)
    await task

    sent = json.loads(broker.published[-1][1])["p"]["set"]
    assert sent == {"extra_tap_water": 2}


async def test_close_unsubscribes_and_publishes_nothing():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)
    await client.close()

    assert broker.subscriptions == {}
    # Our shutdown is not the pump's death: the availability topic is the
    # publisher's, so closing the entry must not write to it.
    assert broker.published == []
    assert client.online is False


def test_client_satisfies_the_shared_protocol():
    """The coordinator types its client as ``QvantumClient``; MQTT must fit."""
    from custom_components.qvantum.client.protocol import QvantumClient

    broker = FakeBroker()
    client = _client(broker)
    assert isinstance(client, QvantumClient)


async def test_start_waits_for_the_first_snapshot():
    """A push transport has nothing to read until the retained state lands."""
    broker = FakeBroker()
    client = _client(broker)

    async def _publish_soon() -> None:
        await asyncio.sleep(0.01)
        broker.deliver(state_topic(PREFIX, SERIAL), _state({"bt1": 1.0}, {}))

    task = asyncio.create_task(_publish_soon())
    await client.async_start(timeout=1.0)
    await task

    assert _without_age(await client.get_metrics("dev-1")) == {"bt1": 1.0}


async def test_start_times_out_when_the_pump_never_answers():
    broker = FakeBroker()
    client = _client(broker)

    with pytest.raises(TransportError, match="No MQTT state"):
        await client.async_start(timeout=0.05)


async def test_command_publishes_and_returns_the_result():
    """The third verb: an operation that is not a setting."""
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    async def _answer() -> None:
        await asyncio.sleep(0)
        broker.deliver(
            response_topic(PREFIX, SERIAL),
            encode_envelope(
                SERIAL,
                {"ok": True, "result": {"points": [{"id": 721, "value": 3600}]}},
            ),
        )

    task = asyncio.create_task(_answer())
    result = await client.send_command("dev-1", "read_all_setpoints")
    await task

    assert result == {"points": [{"id": 721, "value": 3600}]}
    assert json.loads(broker.published[-1][1]) == {
        "hpid": SERIAL,
        "p": {"cmd": {"name": "read_all_setpoints", "args": {}}},
    }


async def test_read_only_command_works_on_a_read_only_link():
    """Reading the setpoint list must not need a write-enabled entry."""
    broker = FakeBroker()
    client = _client(broker, writable=False)
    await client.async_start(wait_for_state=False)

    async def _answer() -> None:
        await asyncio.sleep(0)
        broker.deliver(
            response_topic(PREFIX, SERIAL),
            encode_envelope(SERIAL, {"ok": True, "result": {"points": []}}),
        )

    task = asyncio.create_task(_answer())
    result = await client.send_command(
        "dev-1", "read_all_setpoints", writable_command=False
    )
    await task
    assert result == {"points": []}


async def test_writing_command_is_refused_when_disabled():
    broker = FakeBroker()
    client = _client(broker, writable=False)
    await client.async_start(wait_for_state=False)

    with pytest.raises(TransportError, match="writes are disabled"):
        await client.send_command("dev-1", "limit_max_compressor_speed")


async def test_command_rejection_surfaces_the_pump_error():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    async def _reject() -> None:
        await asyncio.sleep(0)
        broker.deliver(
            response_topic(PREFIX, SERIAL),
            encode_envelope(
                SERIAL,
                {"ok": False, "error": "'limitStep' has invalid value, expecting 0 - 5"},
            ),
        )

    task = asyncio.create_task(_reject())
    with pytest.raises(TransportError, match="expecting 0 - 5"):
        await client.send_command(
            "dev-1", "limit_max_compressor_speed", {"limitStep": 9}
        )
    await task


async def test_get_telemetry_asks_the_pump_for_a_selection():
    """A pull beside the push: the display answers on the command channel."""
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    async def _answer() -> None:
        await asyncio.sleep(0)
        broker.deliver(
            response_topic(PREFIX, SERIAL),
            encode_envelope(SERIAL, {"ok": True, "result": {"items": {"bt1": 3.2}}}),
        )

    task = asyncio.create_task(_answer())
    result = await client.get_telemetry("dev-1", "all")
    await task

    assert result == {"items": {"bt1": 3.2}}
    topic, payload, _ = broker.published[-1]
    assert topic == command_topic(PREFIX, SERIAL)
    assert json.loads(payload)["p"] == {
        "cmd": {"name": "get_telemetry", "args": {"items": "all"}}
    }


async def test_get_telemetry_is_a_read_but_validates_the_selection():
    """A read-only link can still ask; a selection the firmware rejects does not leave."""
    broker = FakeBroker()
    client = _client(broker, writable=False)
    await client.async_start(wait_for_state=False)

    async def _answer() -> None:
        await asyncio.sleep(0)
        broker.deliver(
            response_topic(PREFIX, SERIAL),
            encode_envelope(SERIAL, {"ok": True, "result": {}}),
        )

    task = asyncio.create_task(_answer())
    await client.get_telemetry("dev-1", ["bt1", "heatingenergy"])
    await task
    assert json.loads(broker.published[-1][1])["p"]["cmd"]["args"] == {
        "items": ["bt1", "heatingenergy"]
    }

    published = len(broker.published)
    for bad in ("everything", [], ()):
        with pytest.raises(ValueError):
            await client.get_telemetry("dev-1", bad)
    assert len(broker.published) == published  # nothing left the broker


async def test_offline_pump_makes_reads_fail():
    """A dead pump must not keep serving frozen values."""
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)
    broker.deliver(state_topic(PREFIX, SERIAL), _state({"bt1": 1.0}, {"curve_0": 20}))

    assert client.online is True
    assert _without_age(await client.get_metrics("dev-1")) == {"bt1": 1.0}

    # The display's offline document; a last will carries false here.
    broker.deliver(
        availability_topic(PREFIX, SERIAL),
        encode_availability(False, client_initiated_disconnect=False),
    )

    assert client.online is False
    with pytest.raises(TransportError, match="offline"):
        await client.get_metrics("dev-1")
    with pytest.raises(TransportError, match="offline"):
        await client.get_settings("dev-1")


async def test_the_pump_comes_back_online():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)
    broker.deliver(state_topic(PREFIX, SERIAL), _state({"bt1": 1.0}, {}))

    broker.deliver(
        availability_topic(PREFIX, SERIAL),
        encode_availability(False, client_initiated_disconnect=False),
    )
    broker.deliver(availability_topic(PREFIX, SERIAL), encode_availability(True))

    assert client.online is True
    assert _without_age(await client.get_metrics("dev-1")) == {"bt1": 1.0}


async def test_availability_changes_notify_listeners():
    """The coordinator learns about the flip the same way it learns about data."""
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    calls: list[int] = []
    client.add_listener(lambda: calls.append(1))

    broker.deliver(state_topic(PREFIX, SERIAL), _state({"bt1": 1.0}, {}))
    broker.deliver(availability_topic(PREFIX, SERIAL), encode_availability(False))
    # A repeat of the same value is not a change.
    broker.deliver(availability_topic(PREFIX, SERIAL), encode_availability(False))
    broker.deliver(availability_topic(PREFIX, SERIAL), encode_availability(True))

    assert len(calls) == 3


async def test_unknown_availability_payload_stays_online():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    broker.deliver(availability_topic(PREFIX, SERIAL), "garbage")
    assert client.online is False  # anything that is not "online" is not online

    broker.deliver(availability_topic(PREFIX, SERIAL), '{"status":"maintenance"}')
    assert client.online is False

    broker.deliver(availability_topic(PREFIX, SERIAL), encode_availability(True))
    assert client.online is True


async def test_a_bare_word_availability_payload_still_reads():
    """A retained ``online`` from an earlier run must not strand anything."""
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    broker.deliver(availability_topic(PREFIX, SERIAL), "offline")
    assert client.online is False

    broker.deliver(availability_topic(PREFIX, SERIAL), "online")
    assert client.online is True


def test_availability_documents_round_trip():
    assert encode_availability(True) == '{"status":"online"}'
    assert encode_availability(False) == (
        '{"status":"offline","client_initiated_disconnect":false}'
    )
    assert encode_availability(False, client_initiated_disconnect=True) == (
        '{"status":"offline","client_initiated_disconnect":true}'
    )
    assert decode_availability('{"status":"online"}') is True
    assert decode_availability('{"status":"offline"}') is False
    assert decode_availability(
        '{"status":"offline","client_initiated_disconnect":true}'
    ) is False
    assert decode_availability("online") is True
    assert decode_availability("offline") is False
    # Unreadable stays unknown, so the caller decides (it says offline).
    for raw in (None, "", "  ", "garbage", "[]", '{"status":42}', '{"x":1}'):
        assert decode_availability(raw) is None


async def test_an_identical_snapshot_does_not_wake_anyone():
    """Republishing the same values is not news and must not refresh."""
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    calls: list[int] = []
    client.add_listener(lambda: calls.append(1))
    snapshot = _state({"bt1": 1.0}, {"curve_0": 20})

    broker.deliver(state_topic(PREFIX, SERIAL), snapshot)
    broker.deliver(state_topic(PREFIX, SERIAL), snapshot)
    assert len(calls) == 1

    broker.deliver(state_topic(PREFIX, SERIAL), _state({"bt1": 2.0}, {"curve_0": 20}))
    assert len(calls) == 2


async def test_a_write_while_offline_fails_fast():
    """A known-dead pump must not cost a five-second timeout on every write."""
    broker = FakeBroker()
    client = _client(broker, timeout=5.0)
    await client.async_start(wait_for_state=False)
    broker.deliver(state_topic(PREFIX, SERIAL), _state({"bt1": 1.0}, {}))
    broker.deliver(availability_topic(PREFIX, SERIAL), encode_availability(False))

    started = asyncio.get_running_loop().time()
    with pytest.raises(TransportError, match="offline"):
        await client.update_setting("dev-1", "curve_0", 20)
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 1.0  # not the 5 s response timeout
    # Nothing was published: the command never left, and the client never
    # speaks for the pump's availability.
    assert broker.published == []


def test_a_flat_telemetry_document_is_read_as_metrics() -> None:
    """The display publishes named items, not this POC's snapshot shape."""
    client = _client(FakeBroker())
    client._handle_state(
        '{"hpid":"S1","p":{"bt11":39.0,"compressor_power":1328,'
        '"compressor_energy":6394.6,"qn8":0}}'
    )

    metrics = client._metrics
    # Register names pass through; the firmware's own names are mapped.
    assert metrics["bt11"] == 39.0
    assert metrics["compressor_power"] == 1328
    assert metrics["compressorenergy"] == 6394.6
    assert metrics["qn8position"] == 0


def test_an_unknown_telemetry_item_passes_through() -> None:
    """A firmware that adds an item must not need a client release."""
    client = _client(FakeBroker())
    client._handle_state('{"hpid":"S1","p":{"brand_new_reading":12.5}}')

    assert client._metrics["brand_new_reading"] == 12.5


def test_a_document_that_is_neither_shape_is_ignored() -> None:
    client = _client(FakeBroker())
    client._handle_state('{"hpid":"S1","p":{"nested":{"deep":1}}}')

    assert client._metrics == {}


def test_the_inventory_maps_the_firmware_item_names() -> None:
    """Item names as the display's inventory reports them, not guessed."""
    from custom_components.qvantum.client.mqtt.inventory import (
        TELEMETRY_ITEM_KEYS,
        canonical_key,
    )

    # Current names, and the spellings older images still use.
    assert canonical_key("compressor_energy") == "compressorenergy"
    assert canonical_key("compressor_energy_kwh") == "compressorenergy"
    assert canonical_key("additional_energy") == "additionalenergy"
    assert canonical_key("additional_energy_kwh") == "additionalenergy"
    assert canonical_key("heater_l1") == "picpin_relay_heat_l1"
    assert canonical_key("qm10") == "picpin_relay_qm10"
    assert canonical_key("qn8") == "qn8position"
    assert canonical_key("qn8_position") == "qn8position"
    assert canonical_key("calculated_heating_supply_temperature") == "cal_heat_temp"
    # Older images advertise ``gp1`` for both pumps; the current feed has gp2.
    assert canonical_key("gp1") == "gp1_speed"
    assert canonical_key("gp2") == "gp2_speed"
    # Degree minutes arrive under the register name ``dm``.
    assert canonical_key("dm") == "degree_minute"
    # Register names are already canonical and absent from the map by design.
    assert "bt11" not in TELEMETRY_ITEM_KEYS
    assert canonical_key("bt11") == "bt11"
    # The per-unit QG set is generated for both modules, both name generations.
    assert len(TELEMETRY_ITEM_KEYS) == 44
    assert sum(1 for key in TELEMETRY_ITEM_KEYS if key.startswith("qg1_")) == 13
    assert canonical_key("qg2_bp1") == "qg2_bp1_pressure"
    assert canonical_key("qg2_compressor_speed") == "qg2_compressor_rpm"
    assert canonical_key("qg2_compressor_speed_rps") == "qg2_compressor_rpm"


def test_poc_layout_has_no_event_topics():
    assert POC_LAYOUT.events == ()
    assert event_topics(PREFIX, SERIAL) == ()


def test_display_layout_has_no_known_event_topics():
    """The display's event suffixes were withdrawn; a capture has to name them."""
    assert DISPLAY_LAYOUT.events == ()
    assert event_topics(PREFIX, SERIAL, DISPLAY_LAYOUT) == ()
    # Everything else keeps the base shape until a broker capture says otherwise.
    assert state_topic(PREFIX, SERIAL, DISPLAY_LAYOUT) == f"qvantum/{SERIAL}/state"
    assert availability_topic(PREFIX, SERIAL, DISPLAY_LAYOUT) == (
        f"qvantum/{SERIAL}/availability"
    )


async def test_a_layout_with_event_topics_subscribes_and_keeps_the_document():
    broker = FakeBroker()
    client = _client(broker, layout=EVENT_LAYOUT)
    seen: list[str] = []
    client.add_listener(lambda: seen.append("woken"))

    await client.async_start(wait_for_state=False)

    assert f"qvantum/{SERIAL}/events/alarms" in broker.subscriptions
    assert client.events == {}

    payload = {"desired_room_temp": 20.5, "timestamp": "2024-01-01T00:00:00Z"}
    broker.deliver(f"qvantum/{SERIAL}/events/alarms", json.dumps(payload))

    assert client.events["events/alarms"] == payload
    assert seen == ["woken"]


async def test_an_envelope_wrapped_event_is_accepted_too():
    """The display wraps what it forwards; the push need not be wrapped."""
    broker = FakeBroker()
    client = _client(broker, layout=EVENT_LAYOUT)
    await client.async_start(wait_for_state=False)

    broker.deliver(
        f"qvantum/{SERIAL}/events/alarms",
        encode_envelope(SERIAL, {"desired_room_temp": 20.5}),
    )

    assert client.events["events/alarms"] == {"desired_room_temp": 20.5}


async def test_malformed_events_are_ignored():
    broker = FakeBroker()
    client = _client(broker, layout=EVENT_LAYOUT)
    await client.async_start(wait_for_state=False)

    broker.deliver(f"qvantum/{SERIAL}/events/alarms", "not json")
    broker.deliver(f"qvantum/{SERIAL}/events/alarms", "[1, 2]")

    assert client.events == {}


async def test_poc_layout_does_not_subscribe_to_events():
    broker = FakeBroker()
    client = _client(broker)
    await client.async_start(wait_for_state=False)

    assert not any(topic.endswith("events/parameters") for topic in broker.subscriptions)


async def test_alarm_and_compressor_events_are_kept_per_topic():
    """A layout with two event topics keeps each document separately."""
    broker = FakeBroker()
    client = _client(broker, layout=EVENT_LAYOUT)
    await client.async_start(wait_for_state=False)

    broker.deliver(f"qvantum/{SERIAL}/events/alarms", '{"code": 8, "source": 1}')
    broker.deliver(
        f"qvantum/{SERIAL}/events/compressor_state", '{"state": 2}'
    )

    assert client.events == {
        "events/alarms": {"code": 8, "source": 1},
        "events/compressor_state": {"state": 2},
    }


async def test_an_unreadable_event_does_not_clear_the_last_one():
    broker = FakeBroker()
    client = _client(broker, layout=EVENT_LAYOUT)
    await client.async_start(wait_for_state=False)

    broker.deliver(f"qvantum/{SERIAL}/events/alarms", '{"code": 8}')
    broker.deliver(f"qvantum/{SERIAL}/events/alarms", "truncated")

    assert client.events["events/alarms"] == {"code": 8}
