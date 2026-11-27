"""Subprocess isolation hook activated only when E2E_ISOLATE=1."""
from __future__ import annotations

import os
from pathlib import Path

if os.environ.get('E2E_ISOLATE') == '1':
    import mas.settings as _settings

    if 'E2E_DATA_DIR' in os.environ:
        _settings.DATA = Path(os.environ['E2E_DATA_DIR'])
        _settings.DATA.mkdir(parents=True, exist_ok=True)
    if 'E2E_LOGS_DIR' in os.environ:
        _settings.LOGS = Path(os.environ['E2E_LOGS_DIR'])
        _settings.LOGS.mkdir(parents=True, exist_ok=True)

    _settings.config.cache_clear()
    _cfg = _settings.config()
    if 'E2E_MCP_URL' in os.environ:
        _cfg['mcp_endpoint'] = os.environ['E2E_MCP_URL']
    if 'E2E_MINER_PORT' in os.environ:
        _cfg['agents']['miner']['port'] = int(os.environ['E2E_MINER_PORT'])
    if 'E2E_TRADER_PORT' in os.environ:
        _cfg['agents']['trader']['port'] = int(os.environ['E2E_TRADER_PORT'])
