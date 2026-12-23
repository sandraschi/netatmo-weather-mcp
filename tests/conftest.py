"""
Pytest configuration and shared fixtures for Netatmo Weather MCP tests.
"""

import asyncio
import os
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from netatmo_weather_mcp.core import netatmo_client
from netatmo_weather_mcp.core.netatmo_client import NetatmoClient, WeatherData, WeatherStation


@pytest.fixture
def event_loop():
    """Create an instance of the default event loop for the test session."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def sample_weather_station() -> WeatherStation:
    """Sample weather station for testing."""
    return WeatherStation(
        id="70:ee:50:12:34:56",
        name="Test Station",
        home_id="home123",
        home_name="Test Home",
        reachable=True,
        modules=[{"id": "02:00:00:12:34:57", "name": "Outdoor Module", "type": "NAModule1", "reachable": True}],
        data_types=["temperature", "humidity", "pressure"],
        last_seen=None,
    )


@pytest.fixture
def sample_weather_data() -> WeatherData:
    """Sample weather data for testing."""
    from datetime import datetime

    return WeatherData(
        timestamp=datetime.now(),
        temperature=22.5,
        humidity=65,
        pressure=1013.2,
        co2=450,
        noise=35,
        rain=0.0,
        wind_strength=5.2,
        wind_angle=180,
        gust_strength=8.1,
        gust_angle=190,
    )


@pytest.fixture
def mock_netatmo_client(sample_weather_station, sample_weather_data):
    """Mock Netatmo client for testing."""
    client = MagicMock(spec=NetatmoClient)

    # Mock async methods
    client.get_stations = AsyncMock(return_value=[sample_weather_station])
    client.get_station_data = AsyncMock(return_value=sample_weather_data)
    client.get_historical_data = AsyncMock(return_value=[sample_weather_data])
    client.get_station_status = AsyncMock(
        return_value={
            "station_id": sample_weather_station.id,
            "reachable": True,
            "data_types": sample_weather_station.data_types,
        }
    )
    client.health_check = AsyncMock(return_value={"status": "healthy", "stations_count": 1, "reachable_stations": 1})

    return client


@pytest.fixture
def test_credentials() -> dict[str, str]:
    """Test Netatmo credentials."""
    return {
        "client_id": "test_client_id",
        "client_secret": "test_client_secret",
        "refresh_token": "test_refresh_token",
        "scope": "read_station",
    }


@pytest.fixture
def mock_env_vars(test_credentials):
    """Set up mock environment variables for testing."""
    original_env = dict(os.environ)

    # Set test environment variables
    os.environ.update(
        {
            "NETATMO_CLIENT_ID": test_credentials["client_id"],
            "NETATMO_CLIENT_SECRET": test_credentials["client_secret"],
            "NETATMO_REFRESH_TOKEN": test_credentials["refresh_token"],
            "NETATMO_SCOPE": test_credentials["scope"],
            "ENABLE_METRICS": "false",  # Disable metrics in tests
            "LOG_LEVEL": "WARNING",  # Reduce log noise in tests
        }
    )

    yield

    # Restore original environment
    os.environ.clear()
    os.environ.update(original_env)


@pytest.fixture
def sample_api_response() -> dict[str, Any]:
    """Sample /api/getstationsdata response for testing."""
    return {
        "status": "ok",
        "body": {
            "devices": [
                {
                    "_id": "70:ee:50:12:34:56",
                    "type": "NAMain",
                    "station_name": "Test Station",
                    "home_id": "home123",
                    "home_name": "Test Home",
                    "reachable": True,
                    "last_status_store": 1640995200,
                    "dashboard_data": {
                        "time_utc": 1640995100,
                        "Temperature": 22.5,
                        "Humidity": 65,
                        "Pressure": 1013.2,
                        "CO2": 450,
                        "Noise": 35,
                    },
                    "modules": [
                        {
                            "_id": "02:00:00:12:34:57",
                            "type": "NAModule1",
                            "module_name": "Outdoor Module",
                            "reachable": True,
                            "dashboard_data": {"time_utc": 1640995090, "Temperature": 3.1, "Humidity": 88},
                        },
                        {
                            "_id": "05:00:00:12:34:58",
                            "type": "NAModule3",
                            "module_name": "Rain Gauge",
                            "reachable": True,
                            "dashboard_data": {"time_utc": 1640995080, "Rain": 0.3},
                        },
                    ],
                }
            ]
        },
    }


@pytest.fixture
def sample_historical_data() -> dict[str, Any]:
    """Sample /api/getmeasure response (optimize=false), newest entry first."""
    from datetime import datetime, timedelta

    base_time = datetime.now()

    return {
        "body": {
            # Temperature, Humidity, Pressure, CO2, Noise
            str(int((base_time - timedelta(hours=i)).timestamp())): [22.5 + i * 0.1, 65 - i, 1013.2 + i, None, 35]
            for i in range(24)  # 24 hours of data
        }
    }


class FakeNetatmo:
    """Netatmo's token, station and measure endpoints, including refresh token rotation."""

    def __init__(self, stations: dict):
        self.stations = stations
        self.measures: dict = {"body": {}}
        self.refresh_token = "test_refresh_token"
        self.access_token = "none-issued"
        self.refreshes = 0
        self.requests: list[tuple[str, dict]] = []
        self.failures: list[tuple[int, int, str]] = []  # (HTTP status, error code, message)

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/oauth2/token", self.token)
        app.router.add_post("/api/getstationsdata", self.api)
        app.router.add_post("/api/getmeasure", self.api)
        return app

    async def token(self, request: web.Request) -> web.Response:
        form = await request.post()
        if form["grant_type"] != "refresh_token" or form["refresh_token"] != self.refresh_token:
            return web.json_response({"error": "invalid_grant"}, status=400)
        self.refreshes += 1
        self.refresh_token = f"refresh-{self.refreshes}"
        self.access_token = f"access-{self.refreshes}"
        return web.json_response(
            {"access_token": self.access_token, "refresh_token": self.refresh_token, "expires_in": 10800}
        )

    async def api(self, request: web.Request) -> web.Response:
        self.requests.append((request.path, dict(await request.post())))
        if self.failures:
            status, code, message = self.failures.pop(0)
            return web.json_response({"error": {"code": code, "message": message}}, status=status)
        if request.headers["Authorization"] != f"Bearer {self.access_token}":
            return web.json_response({"error": {"code": 3, "message": "Access token expired"}}, status=403)
        return web.json_response(self.stations if request.path == "/api/getstationsdata" else self.measures)


@pytest_asyncio.fixture
async def api(monkeypatch, tmp_path, mock_env_vars, sample_api_response):
    """Run the fake API and point the client and its token file at it."""
    fake = FakeNetatmo(sample_api_response)
    async with TestServer(fake.app()) as server:
        monkeypatch.setattr(netatmo_client, "DEFAULT_BASE_URL", str(server.make_url("/")))
        monkeypatch.setattr(netatmo_client, "TOKEN_FILE", tmp_path / "netatmo" / "tokens.json")
        monkeypatch.setattr(NetatmoClient, "_min_request_interval", 0)
        monkeypatch.setattr(NetatmoClient._make_request.retry, "wait", lambda _state: 0)
        yield fake


@pytest.fixture
def mock_httpx_client(sample_api_response):
    """Mock httpx client for API testing."""

    # Create a mock response
    mock_response = MagicMock()
    mock_response.json = MagicMock(return_value=sample_api_response)
    mock_response.status_code = 200
    mock_response.raise_for_status = MagicMock()

    # Mock the httpx client
    with pytest.mock.patch("httpx.AsyncClient") as mock_client:
        mock_instance = AsyncMock()
        mock_instance.get = AsyncMock(return_value=mock_response)
        mock_instance.post = AsyncMock(return_value=mock_response)
        mock_client.return_value.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_client.return_value.__aexit__ = AsyncMock()

        yield mock_instance


@pytest.fixture(scope="session")
def anyio_backend():
    """Specify the async backend for anyio tests."""
    return "asyncio"


# Test configuration
@pytest.fixture(scope="session", autouse=True)
def configure_test_logging():
    """Configure logging for tests."""
    import logging

    logging.getLogger().setLevel(logging.WARNING)

    # Suppress noisy loggers during tests
    for logger_name in ["httpx", "pyatmo", "fastmcp"]:
        logging.getLogger(logger_name).setLevel(logging.ERROR)


# Custom test markers
def pytest_configure(config):
    """Configure custom pytest markers."""
    config.addinivalue_line("markers", "ai: Tests for AI functionality")
    config.addinivalue_line("markers", "sampling: Tests for sampling algorithms")
    config.addinivalue_line("markers", "external: Tests requiring external services")
    config.addinivalue_line("markers", "slow: Slow-running tests")


# Test utilities
class AsyncMockHelper:
    """Helper for creating async mocks."""

    @staticmethod
    def create_async_mock(return_value=None, side_effect=None):
        """Create an async mock function."""

        async def mock_coro(*args, **kwargs):
            if side_effect:
                if callable(side_effect):
                    return side_effect(*args, **kwargs)
                else:
                    raise side_effect
            return return_value

        return mock_coro


# Export helper
async_mock_helper = AsyncMockHelper()
