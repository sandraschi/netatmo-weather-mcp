"""
Unit tests for Netatmo API client.

The client talks to a fake Netatmo API on 127.0.0.1, so the installed pyatmo runs for real.
Patching pyatmo by name is what let this client drift away from the library unnoticed.
"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from netatmo_weather_mcp import web_app
from netatmo_weather_mcp.core import netatmo_client
from netatmo_weather_mcp.core.exceptions import (
    AuthenticationError,
    ConfigurationError,
    DataUnavailableError,
    DeviceNotFoundError,
    NetatmoError,
    RateLimitError,
)
from netatmo_weather_mcp.core.netatmo_client import NetatmoClient, WeatherData

STATION_ID = "70:ee:50:12:34:56"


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


@pytest.mark.asyncio
class TestStations:
    async def test_get_stations_success(self, api):
        stations = await NetatmoClient().get_stations()

        assert len(stations) == 1
        station = stations[0]
        assert station.id == STATION_ID
        assert station.name == "Test Station"
        assert station.home_name == "Test Home"
        assert station.reachable is True
        assert [m["name"] for m in station.modules] == ["Outdoor Module", "Rain Gauge"]
        assert set(station.data_types) == {"temperature", "humidity", "pressure", "co2", "noise", "rain"}
        assert station.last_seen == datetime.fromtimestamp(1640995200)

    async def test_stations_are_cached(self, api):
        client = NetatmoClient()
        await client.get_stations()
        await client.get_stations()

        assert len(api.requests) == 1

    async def test_get_station_data_success(self, api):
        data = await NetatmoClient().get_station_data(STATION_ID)

        assert data.timestamp == datetime.fromtimestamp(1640995100)
        assert (data.temperature, data.humidity, data.pressure) == (22.5, 65, 1013.2)
        assert (data.co2, data.noise) == (450, 35)
        assert data.rain == 0.3  # measured by the rain gauge module, not the station

    async def test_get_station_data_not_found(self, api):
        with pytest.raises(DeviceNotFoundError):
            await NetatmoClient().get_station_data("nonexistent")

    async def test_get_station_data_offline(self, api):
        # Netatmo leaves dashboard_data out for unreachable stations.
        api.stations["body"]["devices"][0]["reachable"] = False
        del api.stations["body"]["devices"][0]["dashboard_data"]

        with pytest.raises(DataUnavailableError):
            await NetatmoClient().get_station_data(STATION_ID)


@pytest.mark.asyncio
class TestHistory:
    async def test_get_historical_data_success(self, api, sample_historical_data):
        api.measures = sample_historical_data
        end = datetime.now()

        data = await NetatmoClient().get_historical_data(STATION_ID, end - timedelta(hours=24), end)

        assert len(data) == 24
        assert all(isinstance(d, WeatherData) for d in data)
        assert [d.timestamp for d in data] == sorted(d.timestamp for d in data)
        assert (data[-1].temperature, data[-1].humidity, data[-1].pressure) == (22.5, 65, 1013.2)
        assert data[-1].co2 is None
        path, params = api.requests[0]
        assert path == "/api/getmeasure"
        assert params["device_id"] == STATION_ID
        assert params["type"] == "Temperature,Humidity,Pressure,CO2,Noise"
        assert params["optimize"] == "false"
        assert int(params["date_end"]) - int(params["date_begin"]) == 24 * 3600

    async def test_only_requested_types(self, api):
        api.measures = {"body": {"1640995200": [450, 21.0]}}

        data = await NetatmoClient().get_historical_data(
            STATION_ID, datetime.now() - timedelta(hours=1), datetime.now(), ["co2", "Temperature"]
        )

        assert api.requests[0][1]["type"] == "CO2,Temperature"
        assert (data[0].co2, data[0].temperature, data[0].humidity) == (450, 21.0, None)

    async def test_unsupported_type_is_an_error(self, api):
        with pytest.raises(NetatmoError, match="rain"):
            await NetatmoClient().get_historical_data(STATION_ID, datetime.now(), datetime.now(), ["rain"])

    async def test_no_data(self, api):
        api.measures = {"body": []}  # what PHP sends for an empty map
        assert await NetatmoClient().get_historical_data(STATION_ID, datetime.now(), datetime.now()) == []

    @pytest.mark.parametrize(
        ("days", "scale"), [(1, "max"), (7, "30min"), (30, "1hour"), (90, "3hours"), (365, "1day")]
    )
    async def test_scale_fits_in_one_reply(self, api, days, scale):
        end = datetime.now()
        await NetatmoClient().get_historical_data(STATION_ID, end - timedelta(days=days), end)
        assert api.requests[0][1]["scale"] == scale


@pytest.mark.asyncio
class TestAuthentication:
    async def test_rejected_refresh_token(self, api):
        api.refresh_token = "something-else"

        with pytest.raises(AuthenticationError, match="NETATMO_REFRESH_TOKEN"):
            await NetatmoClient().get_stations()

    async def test_tokens_are_shared_between_clients(self, api):
        """A refresh invalidates earlier tokens, so every client must use the newest pair."""
        await NetatmoClient().get_stations()
        await NetatmoClient().get_stations()

        assert api.refreshes == 1

    async def test_rotated_refresh_token_survives_restart(self, api, monkeypatch):
        await NetatmoClient().get_stations()
        now = netatmo_client.time.time()
        monkeypatch.setattr(netatmo_client.time, "time", lambda: now + 4 * 3600)

        await NetatmoClient().get_stations()

        assert api.refreshes == 2

    async def test_works_when_token_file_is_not_writable(self, api, monkeypatch, tmp_path):
        (tmp_path / "blocker").write_text("a file, not a directory")
        monkeypatch.setattr(netatmo_client, "TOKEN_FILE", tmp_path / "blocker" / "tokens.json")
        client = NetatmoClient()

        await client.get_stations()
        await client.get_historical_data(STATION_ID, datetime.now(), datetime.now())

        assert api.refreshes == 1

    async def test_expired_access_token_is_renewed(self, api):
        api.failures = [(403, 3, "Access token expired")]

        assert len(await NetatmoClient().get_stations()) == 1
        assert api.refreshes == 2


@pytest.mark.asyncio
class TestFailures:
    async def test_throttling_is_retried_then_reported(self, api):
        api.failures = [(403, 26, "User usage reached")] * 3

        with pytest.raises(RateLimitError):
            await NetatmoClient().get_stations()
        assert len(api.requests) == 3

    async def test_api_error_is_not_retried(self, api):
        api.failures = [(400, 21, "Invalid device_id")]

        with pytest.raises(NetatmoError, match="Invalid device_id"):
            await NetatmoClient().get_stations()
        assert len(api.requests) == 1

    async def test_rate_limiting(self, api, monkeypatch):
        monkeypatch.setattr(NetatmoClient, "_min_request_interval", 60)
        client = NetatmoClient()
        with patch("netatmo_weather_mcp.core.netatmo_client.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await client.get_stations()
            mock_sleep.assert_not_called()
            await client.get_historical_data(STATION_ID, datetime.now(), datetime.now())

            mock_sleep.assert_called_once()

    async def test_health_check_success(self, mock_env_vars):
        with patch.object(NetatmoClient, "get_stations", new_callable=AsyncMock) as mock_get_stations:
            mock_get_stations.return_value = [MagicMock(reachable=True)]

            health = await NetatmoClient().health_check()

            assert health["status"] == "healthy"
            assert health["stations_count"] == 1
            assert health["reachable_stations"] == 1

    async def test_health_check_failure(self, api):
        api.refresh_token = "something-else"

        health = await NetatmoClient().health_check()

        assert health["status"] == "auth_failed"
        assert "invalid_grant" in health["error"]


class TestCredentials:
    def test_credentials_from_env(self, mock_env_vars, test_credentials):
        """Test loading credentials from environment."""
        client = NetatmoClient()

        assert client.credentials.client_id == test_credentials["client_id"]
        assert client.credentials.client_secret == test_credentials["client_secret"]
        assert client.credentials.refresh_token == test_credentials["refresh_token"]

    def test_missing_credentials_error(self, monkeypatch):
        """Test error when required credentials are missing."""
        for var in ["NETATMO_CLIENT_ID", "NETATMO_CLIENT_SECRET", "NETATMO_REFRESH_TOKEN"]:
            monkeypatch.delenv(var, raising=False)

        with pytest.raises(ConfigurationError, match="NETATMO_REFRESH_TOKEN"):
            NetatmoClient()

    @pytest.mark.asyncio
    async def test_credentials_from_web_settings(self, api, monkeypatch, test_credentials):
        """The web backend must list stations with the credentials posted by the Settings page."""
        monkeypatch.setattr(web_app, "_tools", None)
        monkeypatch.setattr(web_app, "_credentials_override", None)
        monkeypatch.delenv("NETATMO_REFRESH_TOKEN")

        async with httpx.AsyncClient(transport=httpx.ASGITransport(web_app.app), base_url="http://test") as http:
            assert (await http.post("/api/config/credentials", json=test_credentials)).status_code == 200
            reply = await http.get("/api/stations")

        assert reply.status_code == 200
        assert reply.json()["stations"][0]["name"] == "Test Station"
