"""Tests for the public package surface: exports, protocols, errors, results."""

import qvantum_client as qvantum_client
from qvantum_client import result_applied
from qvantum_client.exceptions import (
    APIAuthError,
    APIConnectionError,
    APIRateLimitError,
    AuthError,
    RateLimitError,
    TransportError,
)


def test_exception_aliases_match_canonical_types():
    assert APIAuthError is AuthError
    assert APIConnectionError is TransportError
    assert APIRateLimitError is RateLimitError


def test_auth_error_without_status_keeps_message():
    err = AuthError(None, "Invalid credentials")
    assert err.status is None
    assert err.message == "Invalid credentials"
    assert str(err) == "Invalid credentials"


def test_transport_error_with_status_appends_code():
    err = TransportError(500, "API request failed")
    assert err.status == 500
    assert err.message == "API request failed"
    assert str(err) == "API request failed: 500"


def test_rate_limit_error_default_message():
    err = RateLimitError(429)
    assert err.status == 429
    assert err.message == "Rate limit exceeded"
    assert str(err) == "Rate limit exceeded: 429"


def test_client_package_exports_protocol():
    assert hasattr(qvantum_client, "QvantumClient")
    assert hasattr(qvantum_client, "MetricsPayload")
    assert hasattr(qvantum_client, "QvantumCloudClientProtocol")
    assert hasattr(qvantum_client, "QvantumModbusClientProtocol")
    assert not hasattr(qvantum_client, "QvantumModbusClient")
    assert not hasattr(qvantum_client, "QvantumCloudClient")
    assert isinstance(qvantum_client.__version__, str)
    assert "__version__" in qvantum_client.__all__


def test_transport_protocols_match_concrete_clients():
    """Each client satisfies its transport protocol and not the other's."""
    from unittest.mock import Mock

    from qvantum_client.cloud import QvantumCloudClient
    from qvantum_client.modbus import QvantumModbusClient
    from qvantum_client.protocol import (
        QvantumClient,
        QvantumCloudClientProtocol,
        QvantumModbusClientProtocol,
    )

    cloud = QvantumCloudClient("user", "pass", "agent", session=Mock())
    modbus = QvantumModbusClient()

    assert isinstance(cloud, QvantumClient)
    assert isinstance(modbus, QvantumClient)
    assert isinstance(cloud, QvantumCloudClientProtocol)
    assert isinstance(modbus, QvantumModbusClientProtocol)
    assert not isinstance(cloud, QvantumModbusClientProtocol)
    assert not isinstance(modbus, QvantumCloudClientProtocol)


def test_result_applied_accepts_both_success_shapes():
    """Both transports report success with an APPLIED marker."""
    assert result_applied({"status": "APPLIED"}) is True
    assert result_applied({"heatpump_status": "APPLIED"}) is True


def test_result_applied_rejects_failure_shapes():
    """Missing or state-less bodies are not treated as applied."""
    assert result_applied(None) is False
    assert result_applied({}) is False
    assert result_applied({"status": "FAILED"}) is False
    assert result_applied({"success": True}) is False


def test_every_client_error_shares_one_base() -> None:
    """`except QvantumError` must catch the client's whole vocabulary."""
    from qvantum_client.exceptions import QvantumError

    for error in (AuthError, TransportError, RateLimitError):
        assert issubclass(error, QvantumError)


def test_the_error_message_keeps_its_shape() -> None:
    assert str(AuthError()) == "Authentication failed"
    assert str(AuthError(401)) == "Authentication failed: 401"
    assert str(AuthError(None, "token refresh failed")) == "token refresh failed"
    assert str(TransportError()) == "API request failed"
    assert str(RateLimitError(429, retry_after=2.0)) == "Rate limit exceeded: 429"
    assert RateLimitError(429, retry_after=2.0).retry_after == 2.0
