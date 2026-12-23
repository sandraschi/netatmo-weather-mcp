"""
FastAPI web application for Netatmo Weather MCP webapp.

Exposes REST API for the frontend: health, stations list, station status, current weather.
Uses the same WeatherMonitoringTools as the MCP server.
"""

import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .core.netatmo_client import NetatmoCredentials, load_env_file
from .tools.weather_monitoring import WeatherMonitoringTools

# Ensure src is on path when run via uvicorn from repo root or web_sota
_current_file = Path(__file__).resolve()
_src = _current_file.parent.parent
if _src.exists() and str(_src) not in os.environ.get("PYTHONPATH", ""):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

logger = logging.getLogger(__name__)


class CredentialsBody(BaseModel):
    """Netatmo credentials from Settings UI."""

    client_id: str
    client_secret: str
    refresh_token: str
    scope: str = "read_station"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    load_env_file()
    yield


app = FastAPI(
    title="Netatmo Weather MCP API",
    description="REST API for Netatmo weather station data",
    version="1.0.0",
    lifespan=lifespan,
)

_origins = ["http://localhost:10822", "http://127.0.0.1:10822"]
_extra = os.environ.get("WEBAPP_ORIGIN", "").strip()
if _extra:
    _origins.append(_extra)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_tools: WeatherMonitoringTools | None = None
_credentials_override: NetatmoCredentials | None = None


def get_tools() -> WeatherMonitoringTools:
    global _tools
    if _tools is None:
        _tools = WeatherMonitoringTools(credentials=_credentials_override)
    return _tools


@app.get("/api/health")
async def health():
    """Health check for the webapp backend."""
    from . import __version__

    return {
        "success": True,
        "status": "online",
        "service": "netatmo-weather-mcp",
        "version": __version__,
        "uptime_seconds": 0,
        "tool_count": 4,
    }


@app.get("/api/v1/diagnostics")
async def diagnostics():
    from . import __version__

    return {
        "status": "ok",
        "server": "netatmo-weather-mcp",
        "version": __version__,
        "uptime_seconds": 0,
        "tool_count": 4,
        "tools": [
            {"name": "weather_station_management", "description": "Station discovery and status"},
            {"name": "weather_data_operations", "description": "Weather data retrieval and analysis"},
            {"name": "ai_weather_sampling", "description": "AI-driven sampling workflows"},
            {"name": "weather_prediction_engine", "description": "Weather forecasting and alerts"},
        ],
        "system": {"windows": True},
        "errors": [],
    }


@app.get("/api/config/credentials")
async def get_credentials_status():
    """Return whether credentials have been set via Settings (no secrets)."""
    return {"configured": _credentials_override is not None}


@app.post("/api/config/credentials")
async def set_credentials(body: CredentialsBody):
    """Store Netatmo credentials from Settings. Used for this session only (in-memory)."""
    global _credentials_override, _tools
    _credentials_override = NetatmoCredentials(
        client_id=body.client_id,
        client_secret=body.client_secret,
        refresh_token=body.refresh_token,
        scope=body.scope or "read_station",
    )
    _tools = None
    return {"success": True, "message": "Credentials saved for this session."}


@app.get("/api/stations")
async def list_stations():
    """List all Netatmo weather stations."""
    tools = get_tools()
    result = await tools.manage_stations("list")
    if not result.get("success"):
        raise HTTPException(status_code=502, detail=result.get("error", "Station list failed"))
    return result


@app.get("/api/stations/{station_id}")
async def get_station(station_id: str):
    """Get details for one station."""
    tools = get_tools()
    result = await tools.manage_stations("get_info", station_id=station_id)
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error", "Station not found"))
    return result


@app.get("/api/stations/{station_id}/status")
async def get_station_status(station_id: str):
    """Get reachability/status for one station."""
    tools = get_tools()
    result = await tools.manage_stations("get_status", station_id=station_id)
    if not result.get("success"):
        raise HTTPException(status_code=502, detail=result.get("error", "Status failed"))
    return result


@app.get("/api/weather/current")
async def get_current_weather(station_id: str):
    """Get current weather data for a station."""
    tools = get_tools()
    result = await tools.process_weather_data("current", station_id)
    if not result.get("success"):
        raise HTTPException(status_code=502, detail=result.get("error", "Weather data failed"))
    return result


@app.get("/api/weather/history")
async def get_weather_history(station_id: str, timeframe: str = "24h"):
    """Get historical weather data for a station."""
    tools = get_tools()
    result = await tools.process_weather_data("historical", station_id, timeframe)
    if not result.get("success"):
        raise HTTPException(status_code=502, detail=result.get("error", "History failed"))
    return result
