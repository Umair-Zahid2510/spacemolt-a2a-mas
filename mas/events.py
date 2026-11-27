"""Observability: one structured event per decision / A2A hop / MCP call / error / recovery.

Every event goes to the console (short, human readable), to logs/<mode>/events.jsonl and to the
SQLite `events` table. Secrets are scrubbed by key name and by value pattern before writing.
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .settings import LOGS

SENSITIVE_KEYS = ('password', 'api_key', 'apikey', 'token', 'registration_code', 'session_id', 'sessionid',
                  'authorization', 'secret', 'cookie')
SECRET_PATTERNS = [
    (re.compile(r'gsk_[A-Za-z0-9_-]{15,}'), '[REDACTED_GROQ_KEY]'),
    (re.compile(r'(?i)(session[ _]?id[":=\s]+)([0-9a-f]{24,})'), r'\1[REDACTED]'),
    (re.compile(r'\b[0-9a-f]{64}\b'), '[REDACTED_64HEX]'),
]
_SESSION_VALUES: set[str] = set()


def register_secret(value: str | None) -> None:
    """Remember a live secret value (e.g. a session id) so it is scrubbed wherever it appears."""
    if value and len(value) >= 8:
        _SESSION_VALUES.add(value)


def scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ('[REDACTED]' if any(s in str(k).lower() for s in SENSITIVE_KEYS) else scrub(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    if isinstance(value, str):
        for s in _SESSION_VALUES:
            if s in value:
                value = value.replace(s, '[REDACTED]')
        for pat, rep in SECRET_PATTERNS:
            value = pat.sub(rep, value)
        return value
    return value


class EventLog:
    def __init__(self, agent: str, mode: str, store=None):
        self.agent = agent
        self.mode = mode
        self.store = store
        self.path = LOGS / mode / 'events.jsonl'
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event: str, *, task_id: str | None = None, a2a_task_id: str | None = None,
             msg: str = '', **data: Any) -> dict:
        ts = datetime.now(timezone.utc).isoformat(timespec='seconds')
        clean = scrub(data)
        item = {'time_utc': ts, 'agent': self.agent, 'event': event, 'task_id': task_id,
                'a2a_task_id': a2a_task_id, 'msg': scrub(msg), 'data': clean}
        with self.path.open('a', encoding='utf-8') as f:
            f.write(json.dumps(item, ensure_ascii=False, default=str) + '\n')
        if self.store is not None:
            try:
                self.store.event(ts, self.agent, event, task_id, a2a_task_id, {'msg': item['msg'], **clean})
            except Exception:
                pass
        tid = f' task={task_id}' if task_id else ''
        a2a = f' a2a={a2a_task_id[:8]}' if a2a_task_id else ''
        line = f'{ts[11:19]} [{self.agent:<11}] {event:<22}{tid}{a2a} {item["msg"]}'
        try:
            print(line, flush=True)
        except UnicodeEncodeError:
            print(line.encode('ascii', 'replace').decode(), flush=True)
        return item


def now() -> float:
    return time.time()
