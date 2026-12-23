"""
Netatmo API client for weather station data access.

Provides authenticated access to Netatmo weather stations with comprehensive
error handling, caching, and rate limiting.
"""

import asyncio
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import structlog
from aiohttp import ClientError, ClientSession, ClientTimeout
from dotenv import load_dotenv
from pyatmo import AbstractAsyncAuth, ApiThrottlingError
from pyatmo.const import AUTH_REQ_ENDPOINT, DEFAULT_BASE_URL, GETMEASURE_ENDPOINT, GETSTATIONDATA_ENDPOINT
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from .exceptions import (
    AuthenticationError,
    ConfigurationError,
    DataUnavailableError,
    DeviceNotFoundError,
    NetatmoError,
    NetworkError,
    RateLimitError,
    TokenExpiredError,
)

logger = structlog.get_logger(__name__)

TOKEN_FILE = Path.home() / ".netatmo-weather-mcp" / "tokens.json"
ENV_FILE = Path(__file__).resolve().parents[3] / ".env"  # repo root

# One request at a time per process: a token refresh invalidates the tokens other clients hold.
_request_lock = asyncio.Lock()


def load_env_file() -> None:
    """Read settings from the .env file in the repo, if there is one. Variables already set win."""
    load_dotenv(ENV_FILE)


# WeatherData field -> /api/getmeasure type, for what the main station module measures
STATION_MEASURES = {
    "temperature": "Temperature",
    "humidity": "Humidity",
    "pressure": "Pressure",
    "co2": "CO2",
    "noise": "Noise",
}

# /api/getmeasure returns at most 1024 values; "max" is one value every 5 minutes.
MEASURE_LIMIT = 1024
MEASURE_SCALES = {"max": 300, "30min": 1800, "1hour": 3600, "3hours": 10800, "1day": 86400}


@dataclass
class NetatmoCredentials:
    """Netatmo OAuth2 credentials."""

    client_id: str
    client_secret: str
    refresh_token: str
    scope: str = "read_station"


@dataclass
class WeatherStation:
    """Netatmo weather station information."""

    id: str
    name: str
    home_id: str
    home_name: str
    reachable: bool
    modules: list[dict[str, Any]]
    data_types: list[str]
    last_seen: datetime | None
    dashboard_data: dict[str, Any] = field(default_factory=dict)


@dataclass
class WeatherData:
    """Weather measurement data."""

    timestamp: datetime
    temperature: float | None = None
    humidity: int | None = None
    pressure: float | None = None
    co2: int | None = None
    noise: int | None = None
    rain: float | None = None
    wind_strength: float | None = None
    wind_angle: int | None = None
    gust_strength: float | None = None
    gust_angle: int | None = None

    @classmethod
    def from_dashboard_data(cls, dashboard_data: dict[str, Any]) -> "WeatherData":
        """Create WeatherData from the dashboard_data of a Netatmo device."""
        return cls(
            timestamp=datetime.fromtimestamp(dashboard_data["time_utc"]),
            temperature=dashboard_data.get("Temperature"),
            humidity=dashboard_data.get("Humidity"),
            pressure=dashboard_data.get("Pressure"),
            co2=dashboard_data.get("CO2"),
            noise=dashboard_data.get("Noise"),
            rain=dashboard_data.get("Rain"),
            wind_strength=dashboard_data.get("WindStrength"),
            wind_angle=dashboard_data.get("WindAngle"),
            gust_strength=dashboard_data.get("GustStrength"),
            gust_angle=dashboard_data.get("GustAngle"),
        )


class NetatmoAuth(AbstractAsyncAuth):
    """pyatmo authentication with a refresh token.

    Netatmo issues a new token pair on every refresh and invalidates the old one at once, so the
    current pair is kept in TOKEN_FILE. All clients (MCP tools, web backend) read it from there.
    """

    def __init__(self, websession: ClientSession, credentials: NetatmoCredentials, tokens: dict[str, Any]):
        super().__init__(websession, DEFAULT_BASE_URL)
        self._credentials = credentials
        self._tokens = tokens  # owned by the client; used when TOKEN_FILE cannot be written
        # Keyed by the configured token, so configuring a new one overrides what was saved.
        self._key = hashlib.sha256(credentials.refresh_token.encode()).hexdigest()

    @staticmethod
    def _read_file() -> dict[str, Any]:
        try:
            return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _load(self) -> dict[str, Any]:
        saved = self._read_file().get(self._key, {})
        return max(saved, self._tokens, key=lambda t: t.get("issued_at", 0))

    def _save(self, tokens: dict[str, Any]) -> None:
        self._tokens.update(tokens)
        try:
            TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            temp_file = TOKEN_FILE.with_suffix(".tmp")
            temp_file.touch(mode=0o600)
            temp_file.write_text(json.dumps({**self._read_file(), self._key: tokens}), encoding="utf-8")
            temp_file.replace(TOKEN_FILE)
        except OSError as e:
            logger.warning("Could not save the Netatmo tokens; a restart will need a new refresh token", error=str(e))

    def expire_access_token(self) -> None:
        """Force a refresh on the next request."""
        self._save({**self._load(), "expires_at": 0})

    async def async_get_access_token(self) -> str:
        """Return a valid access token, refreshing it if needed."""
        tokens = self._load()
        if time.time() < tokens.get("expires_at", 0) - 60:
            return tokens["access_token"]

        logger.info("Refreshing Netatmo access token")
        async with self.websession.post(
            self.base_url + AUTH_REQ_ENDPOINT,
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens.get("refresh_token", self._credentials.refresh_token),
                "client_id": self._credentials.client_id,
                "client_secret": self._credentials.client_secret,
            },
            timeout=ClientTimeout(total=10),
        ) as resp:
            if resp.status in (400, 401, 403):
                raise AuthenticationError(
                    f"Netatmo rejected the refresh token ({resp.status}: {await resp.text()}). "
                    "Generate a new one at https://dev.netatmo.com and set NETATMO_REFRESH_TOKEN."
                )
            if resp.status != 200:
                raise NetworkError(f"Netatmo token refresh failed with HTTP {resp.status}")
            reply = await resp.json()

        now = time.time()
        self._save(
            {
                "access_token": reply["access_token"],
                "refresh_token": reply["refresh_token"],
                "expires_at": now + reply["expires_in"],
                "issued_at": now,
            }
        )
        return reply["access_token"]


class NetatmoClient:
    """Async Netatmo API client with authentication and caching."""

    _min_request_interval = 1.0  # 1 second between requests

    def __init__(self, credentials: NetatmoCredentials | None = None):
        self.credentials = credentials or self._load_credentials_from_env()
        self._tokens: dict[str, Any] = {}
        self._stations_cache: tuple[list[WeatherStation], float] | None = None  # (stations, timestamp)
        self._cache_ttl = 300  # 5 minutes
        self._last_request_time = 0

    def _load_credentials_from_env(self) -> NetatmoCredentials:
        """Load credentials from environment variables."""
        required_vars = ["NETATMO_CLIENT_ID", "NETATMO_CLIENT_SECRET", "NETATMO_REFRESH_TOKEN"]

        missing_vars = [var for var in required_vars if not os.getenv(var)]
        if missing_vars:
            raise ConfigurationError(
                f"Missing required environment variables: {', '.join(missing_vars)}",
                context={"missing_vars": missing_vars},
            )

        return NetatmoCredentials(
            client_id=os.getenv("NETATMO_CLIENT_ID"),
            client_secret=os.getenv("NETATMO_CLIENT_SECRET"),
            refresh_token=os.getenv("NETATMO_REFRESH_TOKEN"),
            scope=os.getenv("NETATMO_SCOPE", "read_station"),
        )

    async def _rate_limit_wait(self) -> None:
        """Enforce rate limiting between requests."""
        now = time.time()
        time_since_last = now - self._last_request_time

        if time_since_last < self._min_request_interval:
            wait_time = self._min_request_interval - time_since_last
            await asyncio.sleep(wait_time)

        self._last_request_time = time.time()

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type((NetworkError, RateLimitError, TokenExpiredError)),
        reraise=True,
    )
    async def _make_request(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        """Make a rate-limited API request with retry logic and return the decoded reply."""
        async with _request_lock, ClientSession() as session:
            await self._rate_limit_wait()
            auth = NetatmoAuth(session, self.credentials, self._tokens)
            try:
                # pyatmo's AsyncAccount has no history for weather stations, so use its request layer.
                resp = await auth.async_post_api_request(endpoint, params=params)
                return await resp.json()

            except NetatmoError:
                raise
            except ApiThrottlingError as e:
                raise RateLimitError(context={"original_error": str(e)}) from e
            except (ClientError, TimeoutError) as e:
                raise NetworkError(f"Network error during {endpoint}: {type(e).__name__} {e!s}") from e
            except Exception as e:
                error_msg = str(e).lower()
                if "token" in error_msg and ("expired" in error_msg or "invalid" in error_msg):
                    logger.warning("Access token rejected, refreshing it")
                    auth.expire_access_token()
                    raise TokenExpiredError(context={"original_error": str(e)}) from e
                logger.error(f"API request failed: {endpoint}", error=str(e))
                raise NetatmoError(f"API request failed: {e!s}") from e

    @staticmethod
    def _parse_station(device: dict[str, Any]) -> WeatherStation:
        """Create a WeatherStation from a /api/getstationsdata device."""
        dashboard_data = dict(device.get("dashboard_data", {}))  # missing while unreachable

        # Get available data types
        data_types = [name for name, key in STATION_MEASURES.items() if key in dashboard_data]

        modules = []
        for module in device.get("modules", []):
            modules.append(
                {
                    "id": module["_id"],
                    "name": module.get("module_name", module["_id"]),
                    "type": module["type"],
                    "reachable": module.get("reachable", False),
                }
            )
            # Add module-specific data types
            if module["type"] == "NAModule1":  # Outdoor module
                data_types.extend(["temperature", "humidity"])
            elif module["type"] == "NAModule2":  # Wind module
                data_types.extend(["wind_strength", "wind_angle", "gust_strength", "gust_angle"])
            elif module["type"] == "NAModule3":  # Rain module
                data_types.append("rain")

            # Wind and rain are only measured by modules; add them to the station's own readings.
            for key in ("Rain", "WindStrength", "WindAngle", "GustStrength", "GustAngle"):
                if dashboard_data and key in module.get("dashboard_data", {}):
                    dashboard_data[key] = module["dashboard_data"][key]

        last_seen = device.get("last_status_store")
        return WeatherStation(
            id=device["_id"],
            name=device.get("station_name", device["_id"]),
            home_id=device.get("home_id", ""),
            home_name=device.get("home_name", ""),
            reachable=device.get("reachable", False),
            modules=modules,
            data_types=list(dict.fromkeys(data_types)),  # Remove duplicates
            last_seen=datetime.fromtimestamp(last_seen) if last_seen else None,
            dashboard_data=dashboard_data,
        )

    async def get_stations(self) -> list[WeatherStation]:
        """Get all available weather stations."""
        try:
            # Check cache first
            if self._stations_cache:
                cached_data, cache_time = self._stations_cache
                if time.time() - cache_time < self._cache_ttl:
                    return cached_data

            logger.info("Fetching weather stations from Netatmo API")
            data = await self._make_request(GETSTATIONDATA_ENDPOINT, {"get_favorites": "false"})
            stations = [self._parse_station(device) for device in data["body"]["devices"]]

            # Cache the results
            self._stations_cache = (stations, time.time())
            logger.info(f"Retrieved {len(stations)} weather stations")
            return stations

        except NetatmoError:
            raise
        except Exception as e:
            logger.error("Failed to get weather stations", error=str(e))
            raise NetatmoError(f"Failed to retrieve weather stations: {e!s}") from e

    async def get_station_data(self, station_id: str) -> WeatherData:
        """Get current weather data for a specific station."""
        stations = await self.get_stations()

        station = next((s for s in stations if s.id == station_id), None)
        if not station:
            raise DeviceNotFoundError(station_id, "station")

        if not station.reachable:
            raise DataUnavailableError(station_id, "station_offline")

        if not station.dashboard_data:
            raise DataUnavailableError(station_id, "current_weather")

        return WeatherData.from_dashboard_data(station.dashboard_data)

    async def get_historical_data(
        self,
        station_id: str,
        start_date: datetime,
        end_date: datetime,
        data_types: list[str] | None = None,
        scale: str | None = None,
    ) -> list[WeatherData]:
        """Get historical weather data for a station, oldest first.

        Covers what the main station module measures (see STATION_MEASURES).
        scale is a key of MEASURE_SCALES; by default the finest one that fits in one reply.
        """
        try:
            logger.info(
                f"Fetching historical data for station {station_id}",
                start_date=start_date.isoformat(),
                end_date=end_date.isoformat(),
            )

            fields = [t.lower() for t in data_types] if data_types else list(STATION_MEASURES)
            unsupported = [f for f in fields if f not in STATION_MEASURES]
            if unsupported:
                raise NetatmoError(
                    f"No history for data types: {', '.join(unsupported)}. Supported: {', '.join(STATION_MEASURES)}"
                )

            date_begin, date_end = int(start_date.timestamp()), int(end_date.timestamp())
            scale = scale or next(
                (s for s, sec in MEASURE_SCALES.items() if (date_end - date_begin) / sec <= MEASURE_LIMIT), "1day"
            )

            data = await self._make_request(
                GETMEASURE_ENDPOINT,
                {
                    "device_id": station_id,
                    "scale": scale,
                    "type": ",".join(STATION_MEASURES[f] for f in fields),
                    "date_begin": date_begin,
                    "date_end": date_end,
                    "optimize": "false",
                },
            )

            # {"<unix time>": [one value per requested type]}, or an empty list without data
            body = data.get("body") or {}
            weather_data_list = [
                WeatherData(timestamp=datetime.fromtimestamp(int(ts)), **dict(zip(fields, values, strict=True)))
                for ts, values in sorted(body.items(), key=lambda item: int(item[0]))
            ]

            logger.info(f"Retrieved {len(weather_data_list)} historical data points")
            return weather_data_list

        except NetatmoError:
            raise
        except Exception as e:
            logger.error(f"Failed to get historical data for station {station_id}", error=str(e))
            raise NetatmoError(f"Failed to retrieve historical data: {e!s}") from e

    async def get_station_status(self, station_id: str) -> dict[str, Any]:
        """Get detailed status information for a station."""
        stations = await self.get_stations()

        for station in stations:
            if station.id == station_id:
                return {
                    "station_id": station.id,
                    "station_name": station.name,
                    "reachable": station.reachable,
                    "last_seen": station.last_seen.isoformat() if station.last_seen else None,
                    "data_types": station.data_types,
                    "modules_count": len(station.modules),
                    "home_id": station.home_id,
                    "home_name": station.home_name,
                }

        raise DeviceNotFoundError(station_id, "station")

    async def health_check(self) -> dict[str, Any]:
        """Perform a health check of the Netatmo connection."""
        try:
            # Try to get stations as a connectivity test
            stations = await self.get_stations()

            return {
                "status": "healthy",
                "stations_count": len(stations),
                "reachable_stations": sum(1 for s in stations if s.reachable),
                "timestamp": datetime.now().isoformat(),
            }

        except AuthenticationError as e:
            return {
                "status": "auth_failed",
                "error": f"Authentication failed: {e!s}",
                "timestamp": datetime.now().isoformat(),
            }
        except Exception as e:
            return {"status": "unhealthy", "error": str(e), "timestamp": datetime.now().isoformat()}
