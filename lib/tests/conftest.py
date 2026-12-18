"""Shared fixtures for the library's Home-Assistant-free test suite."""

from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
def mock_session():
    """Provide a reusable mocked aiohttp ClientSession for tests."""

    def make_cm_response(status=200, json_data=None, headers=None):
        resp = Mock()
        resp.status = status
        resp.headers = headers or {}
        resp.ok = 200 <= status < 400
        resp.json = AsyncMock(return_value=json_data or {})

        cm = Mock()
        cm.__aenter__ = AsyncMock(return_value=resp)
        cm.__aexit__ = AsyncMock(return_value=None)
        return cm, resp

    session = Mock()
    session.make_cm_response = make_cm_response
    return session
