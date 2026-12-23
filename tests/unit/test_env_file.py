"""The MCP server and the dashboard backend read credentials from the repo's .env file."""

import os
import sys

import pytest

from netatmo_weather_mcp import server, web_app


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("NETATMO_CLIENT_ID=from_file\nNETATMO_REFRESH_TOKEN=from_file\n", encoding="utf-8")
    monkeypatch.setattr("netatmo_weather_mcp.core.netatmo_client.ENV_FILE", path)
    # Set first, so that monkeypatch restores both variables after the test.
    monkeypatch.setenv("NETATMO_REFRESH_TOKEN", "x")
    monkeypatch.delenv("NETATMO_REFRESH_TOKEN")
    monkeypatch.setenv("NETATMO_CLIENT_ID", "from_environment")


def assert_loaded():
    assert os.environ["NETATMO_REFRESH_TOKEN"] == "from_file"
    assert os.environ["NETATMO_CLIENT_ID"] == "from_environment"  # real variables win


def test_mcp_server_reads_env_file(env_file, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["netatmo-weather-mcp"])
    monkeypatch.setattr(server, "run_server", lambda *args, **kwargs: assert_loaded())
    server.main()
    assert_loaded()


@pytest.mark.asyncio
async def test_dashboard_reads_env_file(env_file):
    async with web_app.app.router.lifespan_context(web_app.app):
        assert_loaded()
