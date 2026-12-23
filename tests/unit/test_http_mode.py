"""HTTP mode, tested by starting the real server process and connecting a real MCP client."""

import os
import socket
import subprocess
import sys
import time

import httpx
import pytest
from fastmcp import Client

from netatmo_weather_mcp.transport import create_argument_parser, resolve_config

STARTUP_SECONDS = 45
# Empty values keep the server from loading the real ones from a .env file in the repo.
NO_CREDENTIALS = dict.fromkeys(["NETATMO_CLIENT_ID", "NETATMO_CLIENT_SECRET", "NETATMO_REFRESH_TOKEN"], "")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def start_server(tmp_path):
    """Start `python -m netatmo_weather_mcp.server` and wait until /health answers."""
    processes = []

    def start(port: int, args: list[str], env: dict[str, str]) -> str:
        log = tmp_path / "server.log"
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("MCP_", "NETATMO_"))}
        with log.open("w") as output:
            process = subprocess.Popen(
                [sys.executable, "-m", "netatmo_weather_mcp.server", *args],
                env={**clean_env, **NO_CREDENTIALS, "ENABLE_METRICS": "false", **env},
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
            )
        processes.append(process)

        base_url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + STARTUP_SECONDS
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            try:
                assert httpx.get(f"{base_url}/health").json()["status"] == "ok"
                return base_url
            except httpx.TransportError:
                time.sleep(0.2)
        pytest.fail(f"Server did not start (exit code {process.poll()}):\n{log.read_text()[-2000:]}")

    yield start

    for process in processes:
        process.kill()
        process.wait(10)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["arguments", "environment"])
async def test_server_answers_over_http(start_server, how):
    port = free_port()
    if how == "arguments":
        url = start_server(port, ["--http", "--port", str(port)], {}) + "/mcp"
    else:
        env = {"MCP_TRANSPORT": "http", "MCP_PORT": str(port), "MCP_PATH": "/custom"}
        url = start_server(port, [], env) + "/custom"

    async with Client(url) as client:  # connecting does the initialize handshake
        assert client.initialize_result.serverInfo.name == "netatmo-weather-mcp"
        assert "weather_station_management" in {tool.name for tool in await client.list_tools()}
        result = await client.call_tool("weather_station_management", {"operation": "list"})

    # No credentials are configured here, so the tool itself must be the one to answer.
    assert result.structured_content["error_type"] == "ConfigurationError"


def test_defaults_are_stdio_loopback_and_the_registered_port(monkeypatch):
    for name in ("MCP_TRANSPORT", "MCP_HOST", "MCP_PORT", "MCP_PATH"):
        monkeypatch.delenv(name, raising=False)

    config = resolve_config(create_argument_parser("netatmo-weather-mcp").parse_args([]))

    assert config == {"transport": "stdio", "host": "127.0.0.1", "port": 10823, "path": "/mcp"}
