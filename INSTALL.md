# Installation

## 🚀 Quick Start (recommended)

```powershell
# Install just if you don't have it
winget install Casey.Just    # Windows
# scoop install just          # Windows (alternative)
# brew install just           # macOS
# sudo apt install just       # Debian/Ubuntu
# cargo install just          # Linux (Rust)

git clone https://github.com/sandraschi/netatmo-weather-mcp
cd netatmo-weather-mcp
just
```

The interactive recipe dashboard opens in your browser. From there:

```powershell
just bootstrap   # install all dependencies
just serve       # start the server
just web         # start the frontend (if applicable)
```

> **Why not `pip install`?** MCP servers bundle webapps, configs, project scaffolding, and tooling that a flat Python package can't deliver. PyPI offers no safety advantage — it doesn't audit packages either. `just` gives you the complete, ready-to-run stack.

---

## 🐌 Traditional Setup

If you prefer not to use `just`:

1. Install [Python 3.13+](https://python.org) and [uv](https://docs.astral.sh/uv/)
2. Clone and enter the repo:
   ```powershell
   git clone https://github.com/sandraschi/netatmo-weather-mcp
   cd netatmo-weather-mcp
   ```
3. Install dependencies:
   ```powershell
   uv sync --all-extras
   ```
4. Start the server:
   ```powershell
   # stdio mode (for MCP clients like Claude Desktop)
   uv run python -m netatmo_weather_mcp.server

   # HTTP mode (for MCP clients that connect to a URL): http://127.0.0.1:10823/mcp
   uv run python -m netatmo_weather_mcp.server --http

   # Backend of the web dashboard
   uv run uvicorn netatmo_weather_mcp.web_app:app --port 10823
   ```
   HTTP mode and the dashboard backend share port 10823. To run both, start HTTP mode with another `--port`.
5. For the dashboard, `.\start.ps1` starts backend and frontend; open `http://localhost:10822`.

---

## ❓ Troubleshooting

| Issue | Fix |
|---|---|
| `just` not found | Install via `winget install Casey.Just`, `scoop install just`, or `brew install just` |
| Port conflict | Run `just kill-all` to clear fleet ports (10700–11000) |
| Dependencies out of sync | `uv sync --all-extras` |
| Something else | [Open a GitHub issue](https://github.com/sandraschi/netatmo-weather-mcp/issues) |

---

*See the main [README](README.md) for feature overview and documentation.*
