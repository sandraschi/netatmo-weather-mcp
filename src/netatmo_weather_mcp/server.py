"""
FastMCP 3.4 server for Netatmo Weather MCP.

This module provides a FastMCP server implementation for Netatmo weather stations
with composition and sampling capabilities using FastMCP 3.4 patterns.

Features:
- Conversational tool returns for rich AI dialogue
- Sampling methods for AI workflow refinement
- Portmanteau tool patterns for consolidated functionality
- Prometheus metrics and structured logging
- Comprehensive error handling with context
"""

import logging
import os
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastmcp import FastMCP
from fastmcp.server.server import ToolResult
from prometheus_client import Counter, Gauge, Histogram, start_http_server
from pydantic import BaseModel, Field

from .tools.ai_sampling import AISamplingTools
from .tools.predictive_analytics import PredictiveAnalyticsTools
from .tools.weather_monitoring import WeatherMonitoringTools
from .transport import run_server

_READ_ONLY = {"readonly": True}

# Configure structured logging
logger = structlog.get_logger(__name__)

# Prometheus metrics
REQUEST_COUNT = Counter("netatmo_requests_total", "Total number of Netatmo API requests", ["method", "endpoint"])
REQUEST_LATENCY = Histogram("netatmo_request_duration_seconds", "Request latency in seconds", ["method", "endpoint"])
ACTIVE_CONNECTIONS = Gauge("netatmo_active_connections", "Number of active Netatmo connections")
WEATHER_SAMPLES = Counter(
    "netatmo_weather_samples_total", "Total number of weather samples processed", ["station_id", "data_type"]
)


class WeatherStationInfo(BaseModel):
    """Information about a Netatmo weather station."""

    station_id: str = Field(..., description="Unique identifier for the weather station")
    station_name: str = Field(..., description="Human-readable name of the station")
    home_id: str = Field(..., description="Home identifier the station belongs to")
    home_name: str = Field(..., description="Name of the home")
    modules: list[dict[str, Any]] = Field(default_factory=list, description="Connected modules")
    reachable: bool = Field(True, description="Whether the station is currently reachable")


class WeatherData(BaseModel):
    """Weather measurement data from Netatmo station."""

    timestamp: int = Field(..., description="Unix timestamp of the measurement")
    temperature: float | None = Field(None, description="Temperature in Celsius")
    humidity: int | None = Field(None, description="Humidity percentage")
    pressure: float | None = Field(None, description="Atmospheric pressure in mbar")
    co2: int | None = Field(None, description="CO2 level in ppm")
    noise: int | None = Field(None, description="Noise level in dB")
    rain: float | None = Field(None, description="Rainfall in mm")
    wind_strength: float | None = Field(None, description="Wind strength in kph")
    wind_angle: int | None = Field(None, description="Wind direction in degrees")
    gust_strength: float | None = Field(None, description="Wind gust strength in kph")
    gust_angle: int | None = Field(None, description="Wind gust direction in degrees")


@asynccontextmanager
async def lifespan(server: FastMCP):
    """Manage server lifespan with proper resource initialization and cleanup."""
    # Startup
    logger.info("Starting Netatmo Weather MCP Server")

    # Start Prometheus metrics server if configured
    metrics_port = os.getenv("METRICS_PORT", "9091")
    if os.getenv("ENABLE_METRICS", "true").lower() == "true":
        try:
            # prometheus_client binds 0.0.0.0 by default, which makes Windows Firewall prompt.
            start_http_server(int(metrics_port), addr=os.getenv("PROMETHEUS_HOST", "127.0.0.1"))
            logger.info(f"Prometheus metrics server started on port {metrics_port}")
        except Exception as e:
            logger.warning(f"Failed to start metrics server: {e}")

    ACTIVE_CONNECTIONS.set(1)
    logger.info("Netatmo Weather MCP Server startup complete")

    yield

    # Shutdown
    logger.info("Shutting down Netatmo Weather MCP Server")
    ACTIVE_CONNECTIONS.set(0)


def create_server() -> FastMCP:
    """Create and configure the FastMCP server instance."""

    server = FastMCP(name="netatmo-weather-mcp", version="1.0.0", lifespan=lifespan)

    # Initialize tool managers
    weather_tools = WeatherMonitoringTools()
    ai_sampling_tools = AISamplingTools()
    predictive_tools = PredictiveAnalyticsTools()

    # Register prompts
    @server.prompt()
    def weather_help(topic: str = "") -> str:
        """Get help for Netatmo weather tools."""
        if topic == "stations":
            return (
                "Use `weather_station_management` with operation='list' to discover stations, "
                "operation='get_info' for details, operation='get_status' for reachability."
            )
        if topic == "data":
            return (
                "Use `weather_data_operations` with operation='current' for live readings, "
                "operation='historical' for past data, operation='analyze' for statistics."
            )
        return (
            "Netatmo Weather MCP provides 4 portmanteau tools: "
            "weather_station_management, weather_data_operations, "
            "ai_weather_sampling, weather_prediction_engine."
        )

    @server.prompt()
    def weather_forecast_guide() -> str:
        """Guide to generating weather predictions."""
        return (
            "To generate predictions: first collect historical data with "
            "`weather_data_operations(operation='historical', timeframe='24h')`, "
            "then run `weather_prediction_engine` with the appropriate prediction_type. "
            "For short-term use 'short_term', for trends use 'trend_analysis'."
        )

    # Register resource
    @server.resource("netatmo://info")
    def netatmo_info() -> str:
        """Server info and config status."""
        return (
            "Netatmo Weather MCP v1.0.0. "
            "Provides weather monitoring, AI sampling, and predictive analytics "
            "for Netatmo weather stations."
        )

    # Register portmanteau weather monitoring tools
    @server.tool(annotations=_READ_ONLY)
    async def weather_station_management(
        operation: str = Field(..., description="Operation to perform: 'list', 'get_info', 'get_status'"),
        station_id: str | None = Field(None, description="Station ID for specific operations"),
    ) -> dict[str, Any]:
        """
        PORTMANTEAU PATTERN RATIONALE:
        Consolidates station discovery, status monitoring, and configuration into single interface.
        Prevents tool explosion while maintaining full weather station management capabilities.
        Follows FastMCP 3.4 best practices for conversational AI workflows.

        Comprehensive weather station management with conversational returns.

        Returns:
            Dict containing operation results with conversational context and next action suggestions
        """
        try:
            with REQUEST_LATENCY.labels(method="tool", endpoint="weather_station_management").time():
                REQUEST_COUNT.labels(method="tool", endpoint="weather_station_management").inc()

                result = await weather_tools.manage_stations(operation, station_id)
                if not result["success"]:
                    return result

                # Add conversational context
                if operation == "list":
                    result["conversation_context"] = {
                        "message": f"Found {len(result.get('stations', []))} weather stations. "
                        f"Use 'get_info' with a station_id to explore specific stations.",
                        "suggested_actions": ["get_info", "get_status"],
                        "data_quality": "high" if result.get("stations") else "none",
                    }
                elif operation == "get_info":
                    modules = result.get("station", {}).get("modules", [])
                    result["conversation_context"] = {
                        "message": f"Station '{result.get('station', {}).get('name', 'Unknown')}' "
                        f"has {len(modules)} connected modules. Ready for weather monitoring.",
                        "suggested_actions": ["get_status", "sample_weather_data"],
                        "data_quality": "high",
                    }
                elif operation == "get_status":
                    reachable = result.get("status", {}).get("reachable", False)
                    status_msg = "online and collecting data" if reachable else "currently unreachable"
                    result["conversation_context"] = {
                        "message": f"Weather station is {status_msg}. "
                        f"{'Data collection active.' if reachable else 'Check network connectivity.'}",
                        "suggested_actions": ["sample_weather_data"] if reachable else ["get_status"],
                        "data_quality": "high" if reachable else "offline",
                    }

                return result

        except Exception as e:
            logger.error("Weather station management failed", operation=operation, station_id=station_id, error=str(e))
            return {
                "success": False,
                "error": str(e),
                "conversation_context": {
                    "message": f"Operation '{operation}' failed. Please check your Netatmo connection and try again.",
                    "suggested_actions": ["get_status"],
                    "error_type": type(e).__name__,
                },
            }

    @server.tool(annotations=_READ_ONLY)
    async def weather_data_operations(
        operation: str = Field(..., description="Operation: 'current', 'historical', 'sample', 'analyze'"),
        station_id: str = Field(..., description="Weather station ID"),
        timeframe: str | None = Field("1h", description="Timeframe for historical data (e.g., '1h', '24h', '7d')"),
        data_types: list[str] | None = Field(None, description="Specific data types to retrieve"),
    ) -> dict[str, Any]:
        """
        PORTMANTEAU PATTERN RATIONALE:
        Consolidates current weather retrieval, historical data access, and sampling operations.
        Prevents tool explosion while enabling comprehensive weather data workflows.
        Optimized for AI sampling and predictive analytics patterns.

        Advanced weather data operations with AI sampling support.

        Returns:
            Dict with weather data and AI workflow suggestions
        """
        try:
            with REQUEST_LATENCY.labels(method="tool", endpoint="weather_data_operations").time():
                REQUEST_COUNT.labels(method="tool", endpoint="weather_data_operations").inc()

                result = await weather_tools.process_weather_data(operation, station_id, timeframe, data_types)
                if not result["success"]:
                    return result

                # Add AI workflow context
                if operation == "current":
                    data_points = len(result.get("data", {}))
                    result["ai_workflow_context"] = {
                        "message": f"Retrieved {data_points} current weather measurements. "
                        f"Ready for analysis or sampling workflows.",
                        "suggested_operations": ["analyze", "sample"],
                        "sampling_ready": data_points > 0,
                        "predictive_potential": "high" if data_points >= 3 else "low",
                    }
                elif operation == "historical":
                    records = len(result.get("historical_data", []))
                    result["ai_workflow_context"] = {
                        "message": f"Retrieved {records} historical records over {timeframe}. "
                        f"Excellent for pattern analysis and predictions.",
                        "suggested_operations": ["analyze", "predict_patterns"],
                        "analysis_ready": records > 10,
                        "trend_analysis": "available" if records > 24 else "insufficient_data",
                    }
                elif operation == "sample":
                    samples = len(result.get("samples", []))
                    result["ai_workflow_context"] = {
                        "message": f"Generated {samples} weather data samples. "
                        f"Ready for AI model training or pattern recognition.",
                        "suggested_operations": ["analyze_samples", "predict_trends"],
                        "model_training_ready": samples > 50,
                        "pattern_recognition": "enabled",
                    }

                # Track weather samples for metrics
                if operation == "sample":
                    WEATHER_SAMPLES.labels(station_id=station_id, data_type="sampled").inc(
                        len(result.get("samples", []))
                    )

                return result

        except Exception as e:
            logger.error("Weather data operation failed", operation=operation, station_id=station_id, error=str(e))
            return {
                "success": False,
                "error": str(e),
                "ai_workflow_context": {
                    "message": f"Weather data {operation} failed. Check station connectivity.",
                    "suggested_operations": ["get_status"],
                    "error_recovery": "retry_with_different_station",
                },
            }

    @server.tool(annotations=_READ_ONLY)
    async def ai_weather_sampling(
        sampling_mode: str = Field(..., description="Sampling mode: 'iterative', 'predictive', 'anomaly'"),
        station_id: str = Field(..., description="Weather station ID"),
        iterations: int = Field(5, description="Number of sampling iterations"),
        refinement_prompt: str = Field("", description="AI refinement instructions"),
    ) -> dict[str, Any]:
        """
        PORTMANTEAU PATTERN RATIONALE:
        Consolidates AI-driven weather sampling, iterative refinement, and predictive workflows.
        Enables true AI-weather station interaction with sampling-based learning.
        Implements FastMCP 3.4 sampling method support for creative AI applications.

        AI-powered weather sampling with iterative refinement and predictive analytics.

        Returns:
            Dict with sampling results and AI workflow continuation suggestions
        """
        try:
            with REQUEST_LATENCY.labels(method="tool", endpoint="ai_weather_sampling").time():
                REQUEST_COUNT.labels(method="tool", endpoint="ai_weather_sampling").inc()

                result = await ai_sampling_tools.perform_sampling(
                    sampling_mode, station_id, iterations, refinement_prompt
                )
                if not result["success"]:
                    return result

                # Add advanced AI workflow context
                completed_iterations = len(result.get("iterations", []))
                result["ai_advanced_context"] = {
                    "message": f"Completed {completed_iterations}/{iterations} AI sampling iterations. "
                    f"Sampling mode: {sampling_mode}",
                    "workflow_status": "completed" if completed_iterations >= iterations else "in_progress",
                    "suggested_next": ["predict_patterns", "analyze_anomalies", "generate_insights"],
                    "model_readiness": "high" if completed_iterations > 3 else "developing",
                    "sampling_quality": result["final_quality_score"],
                    "predictive_accuracy": result.get("predictive_accuracy", 0),
                }

                return result

        except Exception as e:
            logger.error("AI weather sampling failed", sampling_mode=sampling_mode, station_id=station_id, error=str(e))
            return {
                "success": False,
                "error": str(e),
                "ai_advanced_context": {
                    "message": f"AI sampling failed for mode '{sampling_mode}'. "
                    f"Try different parameters or check data availability.",
                    "recovery_suggestions": ["reduce_iterations", "simplify_mode", "check_data_quality"],
                    "error_type": type(e).__name__,
                },
            }

    @server.tool(annotations=_READ_ONLY)
    async def weather_prediction_engine(
        prediction_type: str = Field(..., description="Type: 'short_term', 'trend_analysis', 'anomaly_detection'"),
        station_id: str = Field(..., description="Weather station ID"),
        forecast_hours: int = Field(24, description="Hours to forecast"),
        confidence_threshold: float = Field(0.8, description="Prediction confidence threshold"),
    ) -> dict[str, Any]:
        """
        PORTMANTEAU PATTERN RATIONALE:
        Consolidates weather prediction, trend analysis, and anomaly detection.
        Provides comprehensive predictive analytics for weather patterns and automation.
        Enables AI-driven weather forecasting with confidence scoring.

        Advanced weather prediction engine with trend analysis and anomaly detection.

        Returns:
            Dict with predictions, confidence scores, and automation suggestions
        """
        try:
            with REQUEST_LATENCY.labels(method="tool", endpoint="weather_prediction_engine").time():
                REQUEST_COUNT.labels(method="tool", endpoint="weather_prediction_engine").inc()

                result = await predictive_tools.generate_predictions(
                    prediction_type, station_id, forecast_hours, confidence_threshold
                )
                if not result["success"]:
                    return result

                # Add predictive AI context
                predictions = len(result.get("predictions", []))
                avg_confidence = result.get("average_confidence", 0)

                result["predictive_context"] = {
                    "message": f"Generated {predictions} predictions with {avg_confidence:.1%} average confidence. "
                    f"Forecast type: {prediction_type}",
                    "automation_opportunities": result.get("automation_suggestions", []),
                    "alert_recommendations": result.get("alert_conditions", []),
                    "model_performance": (
                        "excellent" if avg_confidence > 0.9 else "good" if avg_confidence > 0.7 else "developing"
                    ),
                    "next_best_action": (
                        "deploy_automation" if avg_confidence > confidence_threshold else "gather_more_data"
                    ),
                }

                return result

        except Exception as e:
            logger.error(
                "Weather prediction failed", prediction_type=prediction_type, station_id=station_id, error=str(e)
            )
            return {
                "success": False,
                "error": str(e),
                "predictive_context": {
                    "message": f"Prediction generation failed for type '{prediction_type}'. "
                    f"Insufficient historical data or model training required.",
                    "recovery_actions": ["collect_more_data", "reduce_forecast_hours", "simplify_prediction_type"],
                    "error_type": type(e).__name__,
                },
            }

    @server.tool(app=True)
    async def show_help_overview() -> ToolResult:
        """Show an overview of available weather tools and features.

        ## Return Format
        Rich Prefab card with tool descriptions and quick actions.
        """
        try:
            from prefab_ui import PrefabApp
            from prefab_ui.components import Heading, Row

            with PrefabApp(title="Netatmo Weather MCP") as app:
                Heading("Available Tools")
                Row(label="weather_station_management", value="Discover and monitor stations")
                Row(label="weather_data_operations", value="Current and historical data")
                Row(label="ai_weather_sampling", value="AI-driven sampling")
                Row(label="weather_prediction_engine", value="Forecasts and alerts")
            return ToolResult(content="Use weather tools to monitor Netatmo stations.", structured_content=app)
        except ImportError:
            return ToolResult(content="Prefab UI not available. Use weather_station_management to list stations.")

    return server


def main():
    """Main entry point for the Netatmo Weather MCP server."""
    import argparse

    parser = argparse.ArgumentParser(description="Netatmo Weather MCP Server")
    parser.add_argument("--host", default="localhost", help="Host to bind to")
    parser.add_argument("--port", type=int, default=3000, help="Port to bind to")
    parser.add_argument("--log-level", default="INFO", help="Logging level")

    args = parser.parse_args()

    # Configure logging
    logging.basicConfig(level=getattr(logging, args.log_level.upper()))
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            structlog.stdlib.add_logger_name,
            structlog.stdlib.add_log_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.UnicodeDecoder(),
            structlog.processors.JSONRenderer(),
        ],
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    server = create_server()

    # Run the server using FastMCP 3.4 stdio mode
    run_server(server, server_name="netatmo-weather-mcp")


if __name__ == "__main__":
    main()
