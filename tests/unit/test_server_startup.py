"""The real server object must get through its lifespan and answer a client."""

import pytest
from fastmcp import Client

from netatmo_weather_mcp.server import create_server


@pytest.mark.asyncio
async def test_real_server_starts_and_lists_tools(monkeypatch):
    monkeypatch.setenv("ENABLE_METRICS", "false")

    # Client runs the server's lifespan, then the initialize handshake.
    async with Client(create_server()) as client:
        tools = {tool.name for tool in await client.list_tools()}

    assert tools >= {
        "weather_station_management",
        "weather_data_operations",
        "ai_weather_sampling",
        "weather_prediction_engine",
    }
