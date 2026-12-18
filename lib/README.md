# qvantum-client

Async Python client for Qvantum heat pumps, with two transports:

- **cloud** — the Qvantum HTTP API (Firebase auth + REST), `qvantum_client.cloud`
- **local Modbus TCP** — the pump's register map over an injected
  `modbus_connection.ModbusUnit`, `qvantum_client.modbus`

The package imports neither Home Assistant nor either transport's dependency at
top level: `import qvantum_client` pulls only the standard library.

## Install

```bash
pip install "qvantum-client[cloud]"    # HTTP API
pip install "qvantum-client[modbus]"   # local Modbus TCP
pip install "qvantum-client[cloud,modbus]"
```

Python 3.13+.

## Cloud

The caller owns the `aiohttp.ClientSession` and passes it in; the client never
creates or closes a session it did not own.

```python
import aiohttp
from qvantum_client.cloud import QvantumCloudClient

async with aiohttp.ClientSession() as session:
    client = QvantumCloudClient(
        username="user@example.com",
        password="secret",
        user_agent="my-app/1.0",
        session=session,
    )
    await client.authenticate()
    # The cloud values endpoint answers only the names you ask for (the supply
    # limits and lifetime counters are appended automatically), so pass the
    # canonical metrics you need — an empty list fetches just those aliases.
    metrics = await client.get_metrics(
        device_id, ["bt1", "bt2", "bt30", "powertotal", "hp_status"]
    )
    settings = await client.get_settings(device_id)
    await client.close()
```

`get_metrics` returns `{"metrics": {name: value, ...}}`; `get_settings` returns
`{"settings": [{"name": ..., "value": ...}, ...]}`.

Writes that change the pump's configuration (SmartControl, a curve point, a
setpoint) may need an elevated access level — call `get_access_level(device_id)`
and, if it is below 20, `elevate_access(device_id)` first. A plain account gets
HTTP 403 from the write endpoints.

## Modbus

The library never opens or closes TCP. Hand it a `ModbusUnit` from
`modbus_connection`; `writable` defaults to off so no holding register is
written unless you ask for it.

```python
from modbus_connection import ModbusUnit
from qvantum_client.modbus import QvantumModbusClient

client = QvantumModbusClient(unit, writable=True)
try:
    metrics = await client.get_metrics(device_id)
    settings = await client.get_settings(device_id)
    identity = await client.probe_identity()
    await client.write_metric(device_id, "tap_water_start", 55.0)
finally:
    await client.close()
```

## Write results

Both transports return the raw response body for a write. A successful write is
`{"status": "APPLIED"}`, a cloud settings PATCH adds `"res"`, and a cloud
command answers `{"heatpump_status": "APPLIED"}`. Check with `result_applied`
before treating a write as applied; anything else means the caller should wait
for the next poll.

```python
from qvantum_client import result_applied

if result_applied(await client.update_setting(device_id, "tap_water_start", 55)):
    ...
```

## Errors

Every error derives from `QvantumError`:

| Exception | Meaning | Aliases |
|---|---|---|
| `AuthError` | credentials rejected / token refresh failed | `APIAuthError` |
| `TransportError` | network failure, HTTP 5xx, Modbus failure | `APIConnectionError` |
| `RateLimitError` | HTTP 429, carries `retry_after` seconds | `APIRateLimitError` |

## Public API

`QvantumClient` is the transport-agnostic protocol both clients satisfy.
`QvantumCloudClientProtocol` narrows it to the cloud-only operations (inventory,
metadata, access, SmartControl); `QvantumModbusClientProtocol` to the
Modbus-only ones (holding writes, identity probe).

The register and setting names live in `qvantum_client.constants`,
`qvantum_client.modbus.maps` and `qvantum_client.cloud.endpoints` — a caller
that needs a canonical key (e.g. `HEATING_CURVE_OUTDOOR_TEMPS`) imports it from
there rather than hard-coding a string.

## License

MIT — see `LICENSE`.
