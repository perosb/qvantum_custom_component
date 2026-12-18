"""Coverage for the cloud client's write helpers, cached reads and grant flow.

``test_cloud_client.py`` covers authentication, close/drain and the core metric
and settings reads. This file exercises the setters (which pick one of three
wire shapes), the error/304 branches of the remaining reads, and the
access-grant flow behind ``elevate_access``.
"""

import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import AsyncMock, Mock

import pytest
from qvantum_client.cloud import QvantumCloudClient
from qvantum_client.cloud.client import _parse_retry_after
from qvantum_client.cloud.endpoints import VENTILATION_BOOST_MINUTES
from qvantum_client.exceptions import AuthError, RateLimitError, TransportError

APPLIED = {"status": "APPLIED"}


def _client(mock_session, *, authed=True) -> QvantumCloudClient:
    client = QvantumCloudClient(
        "test@example.com", "password", "test-agent", session=mock_session
    )
    if authed:
        client._token = "test_token"
        client._token_expiry = time.monotonic() + 3600
    return client


def _ok(mock_session, status=200, json_data=None, headers=None):
    cm, resp = mock_session.make_cm_response(
        status=status, json_data=json_data, headers=headers
    )
    mock_session.get.return_value = cm
    mock_session.post.return_value = cm
    mock_session.patch.return_value = cm
    return cm, resp


# --- Retry-After parsing -----------------------------------------------------


def test_parse_retry_after_handles_every_header_shape():
    assert _parse_retry_after(Mock(spec=[])) is None
    assert _parse_retry_after(Mock(headers={})) is None
    assert _parse_retry_after(Mock(headers={"X-Other": "1"})) is None
    assert _parse_retry_after(Mock(headers={"Retry-After": "   "})) is None
    assert _parse_retry_after(Mock(headers={"Retry-After": "not a date"})) is None
    assert _parse_retry_after(Mock(headers={"Retry-After": " 7 "})) == 7.0
    # A date without a timezone (no GMT) is read as UTC; a past date clamps to 0.
    past = Mock(headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00"})
    assert _parse_retry_after(past) == 0.0
    future = format_datetime(datetime.now(UTC) + timedelta(seconds=60), usegmt=True)
    assert 0 < _parse_retry_after(Mock(headers={"Retry-After": future})) <= 60


# --- Session ownership and close --------------------------------------------


@pytest.mark.asyncio
async def test_owned_session_is_created_and_closed():
    client = QvantumCloudClient("u@example.com", "p", "agent")
    assert client._session_owner is True
    await client.close()
    assert client._closed is True
    assert client._session is None


@pytest.mark.asyncio
async def test_owned_session_close_error_is_swallowed():
    client = QvantumCloudClient("u@example.com", "p", "agent")
    client._session = Mock()
    client._session.close = AsyncMock(side_effect=RuntimeError("boom"))
    client._session_owner = True
    await client.close()
    assert client._session is None


@pytest.mark.asyncio
async def test_cancelled_owned_session_close_clears_the_session():
    client = QvantumCloudClient("u@example.com", "p", "agent")
    client._session = Mock()
    client._session.close = AsyncMock(side_effect=__import__("asyncio").CancelledError())
    client._session_owner = True
    with pytest.raises(__import__("asyncio").CancelledError):
        await client.close()
    assert client._session is None


# --- Authentication branches ------------------------------------------------


@pytest.mark.asyncio
async def test_authenticate_429_raises_rate_limit_with_retry_after(mock_session):
    _ok(mock_session, status=429, json_data={}, headers={"Retry-After": "30"})
    client = _client(mock_session, authed=False)
    with pytest.raises(RateLimitError) as excinfo:
        await client.authenticate()
    assert excinfo.value.retry_after == 30.0


@pytest.mark.asyncio
async def test_authenticate_unexpected_status_raises_auth_error(mock_session):
    _ok(mock_session, status=418, json_data={})
    client = _client(mock_session, authed=False)
    with pytest.raises(AuthError) as excinfo:
        await client.authenticate()
    assert excinfo.value.status == 418


@pytest.mark.asyncio
async def test_refresh_success_stores_new_tokens(mock_session):
    _ok(
        mock_session,
        status=200,
        json_data={
            "access_token": "new-token",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
        },
    )
    client = _client(mock_session, authed=False)
    client._refreshtoken = "old-refresh"
    await client._ensure_valid_token()
    assert client._token == "new-token"
    assert client._refreshtoken == "new-refresh"


@pytest.mark.asyncio
async def test_refresh_429_raises_rate_limit(mock_session):
    _ok(mock_session, status=429, json_data={}, headers={"Retry-After": "12"})
    client = _client(mock_session, authed=False)
    client._refreshtoken = "old-refresh"
    with pytest.raises(RateLimitError) as excinfo:
        await client._ensure_valid_token()
    assert excinfo.value.retry_after == 12.0


@pytest.mark.asyncio
async def test_refresh_rejected_falls_back_to_sign_in(mock_session):
    refresh_cm, _ = mock_session.make_cm_response(status=401, json_data={})
    signin_cm, _ = mock_session.make_cm_response(
        status=200,
        json_data={"idToken": "fresh", "refreshToken": "r2", "expiresIn": "3600"},
    )
    mock_session.post.side_effect = [refresh_cm, signin_cm]
    client = _client(mock_session, authed=False)
    client._refreshtoken = "old-refresh"
    await client._ensure_valid_token()
    assert client._token == "fresh"
    assert mock_session.post.call_count == 2


@pytest.mark.asyncio
async def test_missing_token_after_sign_in_raises_auth_error(mock_session):
    client = _client(mock_session, authed=False)
    client.authenticate = AsyncMock(return_value=True)
    with pytest.raises(AuthError, match="Failed to obtain authentication token"):
        await client._ensure_valid_token()


# --- Write helpers: commands endpoint ---------------------------------------


@pytest.mark.asyncio
async def test_set_smartcontrol_with_modes_sends_all_three_fields(mock_session):
    _ok(mock_session, json_data={"heatpump_status": "APPLIED"})
    client = _client(mock_session)
    await client.set_smartcontrol("dev1", sh=2, dhw=3)
    payload = mock_session.post.call_args.kwargs["json"]
    assert payload == {
        "command": {
            "update_settings": {
                "use_adaptive": True,
                "smart_sh_mode": 2,
                "smart_dhw_mode": 3,
            }
        }
    }


@pytest.mark.asyncio
async def test_set_smartcontrol_with_minus_one_disables_adaptive(mock_session):
    _ok(mock_session, json_data={"heatpump_status": "APPLIED"})
    client = _client(mock_session)
    await client.set_smartcontrol("dev1", sh=-1, dhw=3)
    payload = mock_session.post.call_args.kwargs["json"]
    assert payload == {"command": {"update_settings": {"use_adaptive": False}}}


@pytest.mark.asyncio
async def test_update_settings_sends_every_key_in_one_command(mock_session):
    _ok(mock_session, json_data={"heatpump_status": "APPLIED"})
    client = _client(mock_session)
    await client.update_settings("dev1", {"a": 1, "b": 2})
    payload = mock_session.post.call_args.kwargs["json"]
    assert payload == {"command": {"update_settings": {"a": 1, "b": 2}}}


@pytest.mark.asyncio
async def test_set_curve_type_heating_sends_int_value(mock_session):
    _ok(mock_session, json_data={"heatpump_status": "APPLIED"})
    client = _client(mock_session)
    await client.set_curve_type_heating("dev1", value=0)
    payload = mock_session.post.call_args.kwargs["json"]
    assert payload == {"command": {"update_settings": {"curve_type_heating": 0}}}


@pytest.mark.asyncio
async def test_set_heating_curve_point_translates_to_http_key(mock_session):
    _ok(mock_session, json_data={"heatpump_status": "APPLIED"})
    client = _client(mock_session)
    await client.set_heating_curve_point("dev1", "curve_0", 37.9)
    payload = mock_session.post.call_args.kwargs["json"]
    assert payload == {"command": {"update_settings": {"ud_curve_0": 37}}}


@pytest.mark.asyncio
async def test_set_heating_curve_point_rejects_unknown_key(mock_session):
    client = _client(mock_session)
    with pytest.raises(ValueError, match="Unknown heating-curve point"):
        await client.set_heating_curve_point("dev1", "curve_99", 20)


@pytest.mark.parametrize(
    ("preset", "expected_mode"),
    [("off", 0)],
)
@pytest.mark.asyncio
async def test_set_fanspeedselector_off_sends_mode_zero(
    mock_session, preset, expected_mode
):
    _ok(mock_session, json_data={"heatpump_status": "APPLIED"})
    client = _client(mock_session)
    await client.set_fanspeedselector("dev1", preset)
    payload = mock_session.post.call_args.kwargs["json"]
    assert payload == {"command": {"set_fan_mode": {"mode": expected_mode}}}


@pytest.mark.asyncio
async def test_set_fanspeedselector_normal_uses_now_as_stop_time(mock_session):
    _ok(mock_session, json_data={"heatpump_status": "APPLIED"})
    client = _client(mock_session)
    before = int(datetime.now(UTC).timestamp())
    await client.set_fanspeedselector("dev1", "normal")
    after = int(datetime.now(UTC).timestamp())
    payload = mock_session.post.call_args.kwargs["json"]
    mode = payload["command"]["set_fan_mode"]
    assert mode["indefinite"] is False
    assert before <= mode["stopTime"] <= after


@pytest.mark.asyncio
async def test_set_fanspeedselector_extra_adds_boost_minutes(mock_session):
    _ok(mock_session, json_data={"heatpump_status": "APPLIED"})
    client = _client(mock_session)
    expected = int(
        (datetime.now(UTC) + timedelta(minutes=VENTILATION_BOOST_MINUTES)).timestamp()
    )
    await client.set_fanspeedselector("dev1", "extra")
    payload = mock_session.post.call_args.kwargs["json"]
    mode = payload["command"]["set_fan_mode"]
    assert mode["indefinite"] is False
    assert abs(mode["stopTime"] - expected) <= 5


@pytest.mark.asyncio
async def test_set_fanspeedselector_rejects_unknown_preset(mock_session):
    client = _client(mock_session)
    with pytest.raises(ValueError, match="Invalid preset_mode"):
        await client.set_fanspeedselector("dev1", "turbo")


@pytest.mark.asyncio
async def test_set_extra_tap_water_encodes_the_three_durations(mock_session):
    _ok(mock_session, json_data={"heatpump_status": "APPLIED"})
    client = _client(mock_session)

    await client.set_extra_tap_water("dev1", 0)
    cancel = mock_session.post.call_args.kwargs["json"]["command"][
        "set_additional_hot_water"
    ]
    assert cancel["cancel"] is True and cancel["indefinite"] is False

    before = int(datetime.now(UTC).timestamp())
    await client.set_extra_tap_water("dev1", 30)
    timed = mock_session.post.call_args.kwargs["json"]["command"][
        "set_additional_hot_water"
    ]
    assert timed["cancel"] is False and timed["indefinite"] is False
    assert before + 30 * 60 - 2 <= timed["stopTime"] <= before + 30 * 60 + 5

    await client.set_extra_tap_water("dev1", -1)
    indefinite = mock_session.post.call_args.kwargs["json"]["command"][
        "set_additional_hot_water"
    ]
    assert indefinite == {"stopTime": -1, "indefinite": True, "cancel": False}


# --- Write helpers: settings PATCH endpoint ---------------------------------


@pytest.mark.asyncio
async def test_set_indoor_temperature_offset_patches_settings(mock_session):
    _ok(mock_session, json_data=APPLIED)
    client = _client(mock_session)
    await client.set_indoor_temperature_offset("dev1", -2)
    payload = mock_session.patch.call_args.kwargs["json"]
    assert payload == {
        "settings": [{"name": "indoor_temperature_offset", "value": -2}]
    }


@pytest.mark.asyncio
async def test_set_tap_water_with_values_patches_stop_and_start(mock_session):
    _ok(mock_session, json_data=APPLIED)
    client = _client(mock_session)
    await client.set_tap_water("dev1", start=52, stop=58)
    payload = mock_session.patch.call_args.kwargs["json"]
    assert payload == {
        "settings": [
            {"name": "tap_water_stop", "value": 58},
            {"name": "tap_water_start", "value": 52},
        ]
    }


# --- Cached reads: metadata, settings, devices, metrics --------------------


@pytest.mark.asyncio
async def test_get_device_metadata_caches_and_reuses_etag(mock_session):
    cm, _ = mock_session.make_cm_response(
        status=200,
        json_data={"device_metadata": {"display_fw_version": "1.12.8"}},
        headers={"ETag": "meta-etag"},
    )
    mock_session.get.return_value = cm
    client = _client(mock_session)

    first = await client.get_device_metadata("dev1")
    assert first["device_metadata"]["display_fw_version"] == "1.12.8"

    cm_304, _ = mock_session.make_cm_response(status=304, json_data={})
    mock_session.get.return_value = cm_304
    second = await client.get_device_metadata("dev1")
    assert second == first
    assert mock_session.get.call_args.kwargs["headers"]["If-None-Match"] == "meta-etag"


@pytest.mark.asyncio
async def test_get_device_metadata_status_branches(mock_session):
    client = _client(mock_session)

    _ok(mock_session, status=401, json_data={})
    with pytest.raises(AuthError):
        await client.get_device_metadata("dev1")
    assert client._token is None

    client = _client(mock_session)
    _ok(mock_session, status=429, json_data={}, headers={"Retry-After": "9"})
    with pytest.raises(RateLimitError) as excinfo:
        await client.get_device_metadata("dev1")
    assert excinfo.value.retry_after == 9.0

    client = _client(mock_session)
    _ok(mock_session, status=503, json_data={})
    with pytest.raises(TransportError):
        await client.get_device_metadata("dev1")

    client = _client(mock_session)
    client._device_metadata = {"kept": True}
    _ok(mock_session, status=418, json_data={})
    assert await client.get_device_metadata("dev1") == {"kept": True}


@pytest.mark.asyncio
async def test_get_settings_handles_success_304_and_errors(mock_session):
    client = _client(mock_session)
    payload = {"settings": [{"name": "indoor_temperature_target", "value": 20.4}]}
    _ok(mock_session, status=200, json_data=payload, headers={"ETag": "s1"})
    assert await client.get_settings("dev1") == payload

    cm_304, _ = mock_session.make_cm_response(status=304, json_data={})
    mock_session.get.return_value = cm_304
    assert await client.get_settings("dev1") == payload
    assert mock_session.get.call_args.kwargs["headers"]["If-None-Match"] == "s1"

    client = _client(mock_session)
    _ok(mock_session, status=403, json_data={})
    with pytest.raises(AuthError):
        await client.get_settings("dev1")

    client = _client(mock_session)
    _ok(mock_session, status=429, json_data={}, headers={"Retry-After": "4"})
    with pytest.raises(RateLimitError):
        await client.get_settings("dev1")

    client = _client(mock_session)
    _ok(mock_session, status=500, json_data={})
    with pytest.raises(TransportError):
        await client.get_settings("dev1")

    client = _client(mock_session)
    client._settings_data = {"settings": []}
    _ok(mock_session, status=418, json_data={})
    assert await client.get_settings("dev1") == {"settings": []}


@pytest.mark.asyncio
async def test_get_devices_returns_list_or_none_and_handles_errors(mock_session):
    client = _client(mock_session)
    _ok(mock_session, status=200, json_data={"devices": [{"id": "d1"}]})
    assert await client.get_devices() == [{"id": "d1"}]

    _ok(mock_session, status=200, json_data={})
    assert await client.get_devices() is None

    client = _client(mock_session)
    _ok(mock_session, status=401, json_data={})
    with pytest.raises(AuthError):
        await client.get_devices()

    client = _client(mock_session)
    _ok(mock_session, status=429, json_data={})
    with pytest.raises(RateLimitError):
        await client.get_devices()

    client = _client(mock_session)
    _ok(mock_session, status=500, json_data={})
    with pytest.raises(TransportError):
        await client.get_devices()


@pytest.mark.asyncio
async def test_get_primary_device_merges_metadata(mock_session):
    client = _client(mock_session)
    client.get_devices = AsyncMock(return_value=[{"id": "d1", "model": "QE"}])
    client.get_device_metadata = AsyncMock(return_value={"status": "ok"})
    merged = await client.get_primary_device()
    assert merged == {"id": "d1", "model": "QE", "status": "ok"}


@pytest.mark.asyncio
async def test_get_primary_device_returns_none_without_devices(mock_session):
    client = _client(mock_session)
    client.get_devices = AsyncMock(return_value=None)
    assert await client.get_primary_device() is None


@pytest.mark.asyncio
async def test_get_access_level_returns_payload(mock_session):
    client = _client(mock_session)
    _ok(
        mock_session,
        status=200,
        json_data={"readAccessLevel": 20, "writeAccessLevel": 20},
    )
    assert await client.get_access_level("dev1") == {
        "readAccessLevel": 20,
        "writeAccessLevel": 20,
    }


@pytest.mark.asyncio
async def test_get_http_metrics_filters_and_handles_empty_values(mock_session):
    client = _client(mock_session)
    _ok(
        mock_session,
        status=200,
        json_data={"values": {"bt1": 2.5, "bt2": 21.4}},
    )
    result = await client.get_http_metrics("dev1", ["bt1"])
    assert result == {"metrics": {"bt1": 2.5}}

    _ok(mock_session, status=418, json_data={})
    assert await client.get_http_metrics("dev1", ["bt1"]) == {"metrics": {}}


@pytest.mark.asyncio
async def test_get_metrics_handles_error_and_not_modified_statuses(mock_session):
    client = _client(mock_session)
    _ok(
        mock_session,
        status=200,
        json_data={"values": {"bt1": 2.5}, "total_latency": 100},
        headers={"ETag": "m1"},
    )
    first = await client.get_metrics("dev1", ["bt1"])
    assert first["metrics"]["bt1"] == 2.5

    cm_304, _ = mock_session.make_cm_response(status=304, json_data={})
    mock_session.get.return_value = cm_304
    assert await client.get_metrics("dev1", ["bt1"]) == first

    client = _client(mock_session)
    _ok(mock_session, status=401, json_data={})
    with pytest.raises(AuthError):
        await client.get_metrics("dev1", ["bt1"])

    client = _client(mock_session)
    _ok(mock_session, status=429, json_data={}, headers={"Retry-After": "6"})
    with pytest.raises(RateLimitError):
        await client.get_metrics("dev1", ["bt1"])

    client = _client(mock_session)
    _ok(mock_session, status=502, json_data={})
    with pytest.raises(TransportError):
        await client.get_metrics("dev1", ["bt1"])

    client = _client(mock_session)
    client._metrics_data = {"metrics": {"bt1": 1.0}}
    _ok(mock_session, status=418, json_data={})
    assert await client.get_metrics("dev1", ["bt1"]) == {"metrics": {"bt1": 1.0}}


@pytest.mark.asyncio
async def test_get_metrics_warns_once_for_a_missing_metric(mock_session):
    client = _client(mock_session)
    _ok(mock_session, status=200, json_data={"values": {"bt1": 2.5}})
    first = await client.get_metrics("dev1", ["bt1", "missing_metric"])
    second = await client.get_metrics("dev1", ["bt1", "missing_metric"])
    assert "missing_metric" not in first["metrics"]
    assert "missing_metric" not in second["metrics"]
    assert "missing_metric" in client._missing_metrics_warned


@pytest.mark.asyncio
async def test_get_metrics_without_names_returns_every_value(mock_session):
    client = _client(mock_session)
    _ok(
        mock_session,
        status=200,
        json_data={"values": {"bt1": 2.5, "bt2": 21.4}, "total_latency": 50},
    )
    result = await client.get_metrics("dev1")
    assert result["metrics"]["bt1"] == 2.5
    assert result["metrics"]["bt2"] == 21.4
    assert result["metrics"]["latency"] == 50


# --- Access-grant flow -------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_code_success_and_failure(mock_session):
    client = _client(mock_session)
    _ok(mock_session, status=200, json_data={"accessCode": "abc"})
    assert await client._generate_code("dev1") == {"accessCode": "abc"}

    _ok(mock_session, status=500, json_data={})
    assert await client._generate_code("dev1") is None


@pytest.mark.asyncio
async def test_claim_grant_success_and_failure(mock_session):
    client = _client(mock_session)
    _ok(mock_session, status=200, json_data={"ok": True})
    assert await client._claim_grant("dev1", "abc") is True

    _ok(mock_session, status=409, json_data={})
    assert await client._claim_grant("dev1", "abc") is False


@pytest.mark.asyncio
async def test_approve_access_success_and_failure(mock_session):
    client = _client(mock_session)
    _ok(mock_session, status=200, json_data={})
    assert await client._approve_access("dev1", "abc") is True

    _ok(mock_session, status=403, json_data={})
    assert await client._approve_access("dev1", "abc") is False


@pytest.mark.asyncio
async def test_elevate_access_returns_existing_grant_without_asking_for_a_code(
    mock_session,
):
    client = _client(mock_session)
    client.get_access_level = AsyncMock(
        return_value={"writeAccessLevel": 20, "expiresAt": "2027-01-01T00:00:00Z"}
    )
    client._generate_code = AsyncMock()
    result = await client.elevate_access("dev1")
    assert result == {"writeAccessLevel": 20, "expiresAt": "2027-01-01T00:00:00Z"}
    client._generate_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_elevate_access_runs_generate_claim_approve_then_rechecks(mock_session):
    client = _client(mock_session)
    client.get_access_level = AsyncMock(
        side_effect=[
            {"writeAccessLevel": 0},
            {"writeAccessLevel": 20, "expiresAt": "2027-01-01T00:00:00Z"},
        ]
    )
    client._generate_code = AsyncMock(return_value={"accessCode": "abc"})
    client._claim_grant = AsyncMock(return_value=True)
    client._approve_access = AsyncMock(return_value=True)
    result = await client.elevate_access("dev1")
    assert result["writeAccessLevel"] == 20
    client._claim_grant.assert_awaited_once_with("dev1", "abc")
    client._approve_access.assert_awaited_once_with("dev1", "abc")
    assert client.get_access_level.await_count == 2


@pytest.mark.asyncio
async def test_elevate_access_stops_at_each_failed_step(mock_session):
    client = _client(mock_session)
    client.get_access_level = AsyncMock(return_value={"writeAccessLevel": 0})

    client._generate_code = AsyncMock(return_value=None)
    assert await client.elevate_access("dev1") is None

    client._generate_code = AsyncMock(return_value={})
    assert await client.elevate_access("dev1") is None

    client._generate_code = AsyncMock(return_value={"accessCode": "abc"})
    client._claim_grant = AsyncMock(return_value=False)
    assert await client.elevate_access("dev1") is None

    client._claim_grant = AsyncMock(return_value=True)
    client._approve_access = AsyncMock(return_value=False)
    assert await client.elevate_access("dev1") is None


def test_parse_retry_after_treats_a_none_date_as_missing(monkeypatch):
    import qvantum_client.cloud.client as cloud_client

    monkeypatch.setattr(cloud_client, "parsedate_to_datetime", lambda _raw: None)
    assert _parse_retry_after(Mock(headers={"Retry-After": "never"})) is None


@pytest.mark.asyncio
async def test_expired_token_without_refresh_token_signs_in(mock_session):
    _ok(
        mock_session,
        status=200,
        json_data={"idToken": "fresh", "refreshToken": "r", "expiresIn": "3600"},
    )
    client = _client(mock_session, authed=False)
    client._token = "stale"
    client._token_expiry = time.monotonic() - 10
    await client._ensure_valid_token()
    assert client._token == "fresh"


@pytest.mark.asyncio
async def test_error_detail_handles_unreadable_and_odd_bodies():
    response = Mock()
    response.text = AsyncMock(side_effect=ValueError("bad body"))
    assert await QvantumCloudClient._error_detail(response) == "API request failed"

    response = Mock()
    response.text = AsyncMock(return_value=123)
    assert await QvantumCloudClient._error_detail(response) == "API request failed"

    response = Mock()
    response.text = AsyncMock(return_value="   \n  ")
    assert await QvantumCloudClient._error_detail(response) == "API request failed"

    response = Mock(headers={})
    response.text = AsyncMock(return_value="x" * 250)
    detail = await QvantumCloudClient._error_detail(response)
    assert detail.endswith("…")
    assert len(detail) <= 225


@pytest.mark.asyncio
async def test_get_access_level_401_clears_the_token(mock_session):
    client = _client(mock_session)
    _ok(mock_session, status=401, json_data={})
    with pytest.raises(AuthError) as excinfo:
        await client.get_access_level("dev1")
    assert excinfo.value.status == 401
    assert client._token is None


@pytest.mark.asyncio
async def test_get_metrics_aliases_extra_values_and_keeps_them_in_payload(mock_session):
    client = _client(mock_session)
    _ok(
        mock_session,
        status=200,
        json_data={"values": {"min_supply": 20, "bt1": 2.5}, "total_latency": 40},
    )
    result = await client.get_metrics("dev1", ["bt1"])
    assert result["metrics"]["min_heating_supply"] == 20
    assert result["metrics"]["bt1"] == 2.5
