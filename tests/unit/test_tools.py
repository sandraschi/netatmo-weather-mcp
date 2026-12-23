"""Call every tool operation the way an MCP client does, against the fake Netatmo API."""

import sys
import time
from datetime import datetime

import pytest
from fastmcp import Client

from netatmo_weather_mcp import server

STATION_ID = "70:ee:50:12:34:56"

SCALE_SECONDS = {"max": 300, "30min": 1800, "1hour": 3600}


@pytest.fixture
def warming(api, monkeypatch):
    """History that rises by 0.1 degrees per hour, at whatever resolution is asked for."""

    class Measures(dict):
        def __init__(self):
            super().__init__(body={})

        def fill(self, params):
            step = SCALE_SECONDS[params["scale"]]
            end = int(params["date_end"])
            self["body"] = {
                str(ts): [20 + (ts - end) / 3600 * 0.1, 60, 1013.0, 500, 35]
                for ts in range(int(params["date_begin"]), end + 1, step)
            }

    measures = Measures()
    api.measures = measures

    class Requests(list):
        def append(self, item):
            super().append(item)
            if item[0] == "/api/getmeasure":
                measures.fill(item[1])

    api.requests = Requests()
    return api


async def call(name: str, **arguments) -> dict:
    async with Client(server.create_server()) as client:
        return (await client.call_tool(name, arguments)).structured_content


@pytest.mark.asyncio
async def test_no_internal_parameters_are_exposed(monkeypatch):
    monkeypatch.setenv("ENABLE_METRICS", "false")
    async with Client(server.create_server()) as client:
        for tool in await client.list_tools():
            assert "ctx" not in tool.inputSchema.get("properties", {}), tool.name


@pytest.mark.asyncio
class TestStationManagement:
    async def test_list(self, api):
        result = await call("weather_station_management", operation="list")
        assert result["success"] is True
        assert result["stations"][0]["name"] == "Test Station"
        assert result["conversation_context"]["message"].startswith("Found 1 weather stations")

    async def test_get_info(self, api):
        result = await call("weather_station_management", operation="get_info", station_id=STATION_ID)
        assert "'Test Station' has 2 connected modules" in result["conversation_context"]["message"]

    async def test_get_status(self, api):
        result = await call("weather_station_management", operation="get_status", station_id=STATION_ID)
        assert result["status"]["reachable"] is True

    async def test_failure_is_not_dressed_up_as_a_result(self, api):
        api.refresh_token = "something-else"
        result = await call("weather_station_management", operation="list")
        assert result["success"] is False
        assert "NETATMO_REFRESH_TOKEN" in result["error"]
        assert "Found 0" not in str(result)

    async def test_latency_is_recorded(self, api):
        labels = {"method": "tool", "endpoint": "weather_station_management"}
        name = "netatmo_request_duration_seconds_count"
        registry = server.REQUEST_LATENCY.labels(**labels)
        before = next(s.value for s in registry.collect()[0].samples if s.name == name)
        await call("weather_station_management", operation="list")
        assert next(s.value for s in registry.collect()[0].samples if s.name == name) == before + 1


@pytest.mark.asyncio
class TestDataOperations:
    async def test_current(self, api):
        result = await call("weather_data_operations", operation="current", station_id=STATION_ID)
        assert result["data"]["temperature"] == 22.5
        assert result["data"]["rain"] == 0.3

    async def test_historical(self, warming):
        result = await call("weather_data_operations", operation="historical", station_id=STATION_ID, timeframe="24h")
        assert result["success"] is True
        assert result["record_count"] == 24 * 12 + 1

    async def test_sample(self, api):
        result = await call("weather_data_operations", operation="sample", station_id=STATION_ID)
        assert result["sample_count"] == 5

    async def test_analyze(self, warming):
        result = await call("weather_data_operations", operation="analyze", station_id=STATION_ID)
        assert result["analysis"]["temperature_range"]["max"] == pytest.approx(20)
        assert result["analysis"]["temperature_range"]["min"] == pytest.approx(17.6)


@pytest.mark.asyncio
class TestSampling:
    @pytest.mark.parametrize("mode", ["iterative", "predictive", "anomaly"])
    async def test_mode(self, warming, mode):
        result = await call("ai_weather_sampling", sampling_mode=mode, station_id=STATION_ID, iterations=2)
        assert result["success"] is True, result
        assert result["iterations_completed"] == 2
        assert not [it for it in result["iterations"] if "error" in it["data"]]
        assert result["ai_advanced_context"]["sampling_quality"] == result["final_quality_score"]

    async def test_forecast_continues_the_measured_line(self, warming):
        result = await call("ai_weather_sampling", sampling_mode="predictive", station_id=STATION_ID, iterations=1)
        predictions = result["iterations"][0]["data"]["predictions"]
        assert predictions[0]["temperature"] == pytest.approx(20.1, abs=0.02)
        assert predictions[23]["temperature"] == pytest.approx(22.4, abs=0.02)


@pytest.mark.asyncio
class TestPrediction:
    @pytest.mark.parametrize("kind", ["short_term", "trend_analysis", "anomaly_detection"])
    async def test_kind(self, warming, kind):
        result = await call("weather_prediction_engine", prediction_type=kind, station_id=STATION_ID)
        assert result["success"] is True, result

    async def test_short_term_uses_the_hourly_trend(self, warming):
        result = await call("weather_prediction_engine", prediction_type="short_term", station_id=STATION_ID)
        last = result["predictions"][23]
        assert last["temperature"] == pytest.approx(20.2)  # 24 h * 0.1 degrees/h, dampened to a tenth
        assert datetime.fromisoformat(last["timestamp"]).timestamp() == pytest.approx(time.time() + 24 * 3600, abs=60)

    async def test_trend_analysis_uses_the_hourly_trend(self, warming):
        result = await call("weather_prediction_engine", prediction_type="trend_analysis", station_id=STATION_ID)
        assert result["predictions"][9]["temperature"] == pytest.approx(21.0)


def test_main_returns_when_the_client_disconnects(monkeypatch):
    """main() used to end every session with a ValueError traceback."""

    async def disconnected(self):
        return None

    monkeypatch.setattr(sys, "argv", ["netatmo-weather-mcp"])
    monkeypatch.delenv("MCP_TRANSPORT", raising=False)
    monkeypatch.setattr(server.FastMCP, "run_stdio_async", disconnected)

    server.main()
