"""Configuration: config.json (no secrets) + .env (private, git-ignored) + environment."""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data'
LOGS = ROOT / 'logs'


def _load_env_file() -> None:
    env = ROOT / '.env'
    if not env.exists():
        return
    for line in env.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


@lru_cache(maxsize=1)
def config() -> dict:
    _load_env_file()
    cfg = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
    DATA.mkdir(exist_ok=True)
    LOGS.mkdir(exist_ok=True)
    return cfg


def pilots(mode: str) -> list[str]:
    """mode = 'practice' (development pilots) or 'graded' (the two assessed pilots)."""
    cfg = config()
    if mode == 'graded':
        return list(cfg['graded_pilots'])
    if mode == 'practice':
        return list(cfg['practice_pilots'])
    raise ValueError("mode must be 'practice' or 'graded'")


def db_path(mode: str) -> Path:
    """Practice and graded runs keep separate memories so practice never leaks into the assessed record."""
    config()
    return DATA / f'mas_{mode}.db'


def groq_key() -> str | None:
    config()
    return os.environ.get('GROQ_API_KEY') or None
