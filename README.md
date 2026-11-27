# SpaceMolt Autonomous Multi-Agent System

Multi-process autonomous multi-agent system built on the official Agent-to-Agent (`a2a-sdk`) JSON-RPC protocol, MCP v2, Groq LLM planning, and durable SQLite task/action persistence.

![Architecture](docs/architecture.svg)

## Architecture

- **Coordinator / Planner (`mas.coordinator`):** Pulls fresh game observations via SpaceMolt MCP v2 (`get_status`, `get_player`, rejecting stale >90s observations), plans tasks via Groq (`openai/gpt-oss-20b`) under strict token/rate budgets, validates every proposal against deterministic safety limits in `config.json` (with a rule-based fallback), and dispatches tasks over A2A v1 (`SendMessageConfiguration(return_immediately=True)`).
- **Mining Worker (`mas.worker --role miner --port 9101`):** Standalone Starlette/Uvicorn A2A v1 server backed by `SqliteTaskStore` handling site surveying, travel, and ore mining with depletion recovery.
- **Trading Worker (`mas.worker --role trader --port 9102`):** Standalone Starlette/Uvicorn A2A v1 server backed by `SqliteTaskStore` handling market spread scanning, mission acceptance/completion, and item trading with idempotent SQLite mission tracking.
- **MCP v2 Gateway & Write-Ahead Journal (`mas.mcp_gateway`, `mas.store`):** Schema discovery, argument validation, `keyring`-backed auth with auto-relogin on `session_invalid`, and a write-ahead SQLite action journal (`intent` → `confirmed`/`failed`/`unknown`) for restart reconciliation.

## Setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate | Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Set `GROQ_API_KEY` in `.env` (or shell) and configure pilot credentials via `python -m scripts.import_credentials --mode practice`.

## Verification & Tests

```bash
python -m scripts.verify_local
python -m scripts.import_credentials --self-test
python -m pytest -q tests
```

## Running (Practice Mode)

```bash
# Terminal 1: Miner A2A worker
python -m mas.worker --role miner --port 9101 --mode practice

# Terminal 2: Trader A2A worker
python -m mas.worker --role trader --port 9102 --mode practice

# Terminal 3: Coordinator
python -m mas.coordinator --mode practice --max-cycles 2
```

## Credits
Built in collaboration with Issa Sultan.

## License
MIT — see [LICENSE](LICENSE).
