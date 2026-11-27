"""Durable shared memory (SQLite, WAL mode) used by every process.

Tables
  tasks        coordinator task records: who delegated what to whom, status, result
  actions      write-ahead journal of every MCP game action (intent -> confirmed/failed/unknown)
  missions     mission identifiers accepted/completed per pilot (never complete twice)
  observations latest fresh snapshots per pilot (with timestamps, used for staleness checks)
  plans        every planning decision (LLM or rule fallback) with token use and rationale
  a2a_tasks    durable A2A Task objects, so a restarted worker can resume its tasks
  kv           small key/value facts (objective, depleted sites, run ids ...)
  events       structured event log (mirrors logs/events.jsonl)
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  task_id TEXT PRIMARY KEY, plan_id TEXT, kind TEXT, role TEXT, pilot TEXT,
  params TEXT, status TEXT, a2a_task_id TEXT, idem_key TEXT UNIQUE, rationale TEXT,
  created_at REAL, updated_at REAL, attempts INTEGER DEFAULT 0, result TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS actions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, action_key TEXT UNIQUE, task_id TEXT, agent TEXT, pilot TEXT,
  tool TEXT, action TEXT, args TEXT, mutation INTEGER, status TEXT, error_code TEXT,
  result_text TEXT, started_at REAL, finished_at REAL, secs REAL);
CREATE TABLE IF NOT EXISTS missions(
  mission_id TEXT PRIMARY KEY, pilot TEXT, template_id TEXT, title TEXT, status TEXT,
  reward INTEGER, accepted_at REAL, completed_at REAL, task_id TEXT);
CREATE TABLE IF NOT EXISTS observations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, pilot TEXT, kind TEXT, data TEXT, observed_at REAL);
CREATE TABLE IF NOT EXISTS plans(
  plan_id TEXT PRIMARY KEY, created_at REAL, source TEXT, model TEXT, tokens_in INTEGER,
  tokens_out INTEGER, observation TEXT, plan TEXT, accepted INTEGER, notes TEXT);
CREATE TABLE IF NOT EXISTS a2a_tasks(
  task_id TEXT PRIMARY KEY, agent TEXT, context_id TEXT, state TEXT, body TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, agent TEXT, event TEXT, task_id TEXT,
  a2a_task_id TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS ix_obs ON observations(pilot, kind, observed_at);
CREATE INDEX IF NOT EXISTS ix_actions_task ON actions(task_id);
"""

TERMINAL = ('completed', 'failed', 'cancelled')


def _j(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def _u(s: str | None, default: Any = None) -> Any:
    if s is None:
        return default
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, timeout=30, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA busy_timeout=30000')
        self.db.executescript(SCHEMA)

    # ---------- generic ----------
    def q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.db.execute(sql, args).fetchall()

    def x(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            cur = self.db.execute(sql, args)
            return cur.lastrowid or cur.rowcount

    # ---------- kv ----------
    def kv_get(self, key: str, default: Any = None) -> Any:
        r = self.q('SELECT value FROM kv WHERE key=?', (key,))
        return _u(r[0]['value'], default) if r else default

    def kv_set(self, key: str, value: Any) -> None:
        self.x('INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at',
               (key, _j(value), time.time()))

    # ---------- a2a_tasks ----------
    def a2a_save(self, task_id: str, agent: str, context_id: str | None, state: str, body: dict | str) -> None:
        raw_body = body if isinstance(body, str) else _j(body)
        self.x(
            'INSERT INTO a2a_tasks(task_id,agent,context_id,state,body,updated_at) VALUES(?,?,?,?,?,?) '
            'ON CONFLICT(task_id) DO UPDATE SET agent=excluded.agent, context_id=excluded.context_id, '
            'state=excluded.state, body=excluded.body, updated_at=excluded.updated_at',
            (task_id, agent, context_id, state, raw_body, time.time()),
        )

    def a2a_get(self, task_id: str) -> dict | None:
        r = self.q('SELECT * FROM a2a_tasks WHERE task_id=?', (task_id,))
        return dict(r[0]) if r else None

    def a2a_list(self, agent: str | None = None, states: list[str] | tuple[str, ...] | None = None) -> list[dict]:
        if states is not None and len(states) == 0:
            return []
        sql, args = 'SELECT * FROM a2a_tasks WHERE 1=1', []
        if agent is not None:
            sql += ' AND agent=?'
            args.append(agent)
        if states:
            qs = ','.join('?' * len(states))
            sql += f' AND state IN ({qs})'
            args.extend(states)
        sql += ' ORDER BY updated_at DESC'
        return [dict(r) for r in self.q(sql, tuple(args))]

    def a2a_delete(self, task_id: str) -> None:
        self.x('DELETE FROM a2a_tasks WHERE task_id=?', (task_id,))

    # ---------- tasks ----------
    def task_create(self, task_id: str, *, plan_id: str, kind: str, role: str, pilot: str,
                    params: dict, idem_key: str, rationale: str) -> bool:
        """Returns False (and creates nothing) if an identical task (same idempotency key) already exists."""
        try:
            self.x('INSERT INTO tasks(task_id,plan_id,kind,role,pilot,params,status,idem_key,rationale,created_at,updated_at) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                   (task_id, plan_id, kind, role, pilot, _j(params), 'proposed', idem_key, rationale, time.time(), time.time()))
            return True
        except sqlite3.IntegrityError:
            return False

    def task_update(self, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        for k in ('result', 'params'):
            if k in fields and not isinstance(fields[k], str):
                fields[k] = _j(fields[k])
        fields['updated_at'] = time.time()
        cols = ', '.join(f'{k}=?' for k in fields)
        self.x(f'UPDATE tasks SET {cols} WHERE task_id=?', (*fields.values(), task_id))

    def task(self, task_id: str) -> dict | None:
        r = self.q('SELECT * FROM tasks WHERE task_id=?', (task_id,))
        return self._task_row(r[0]) if r else None

    def task_by_idem(self, idem_key: str) -> dict | None:
        r = self.q('SELECT * FROM tasks WHERE idem_key=?', (idem_key,))
        return self._task_row(r[0]) if r else None

    def open_tasks(self) -> list[dict]:
        return [self._task_row(r) for r in self.q(
            "SELECT * FROM tasks WHERE status NOT IN ('completed','failed','cancelled') ORDER BY created_at")]

    def recent_tasks(self, n: int = 12) -> list[dict]:
        return [self._task_row(r) for r in self.q('SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?', (n,))]

    @staticmethod
    def _task_row(r: sqlite3.Row) -> dict:
        d = dict(r)
        d['params'] = _u(d.get('params'), {})
        d['result'] = _u(d.get('result'), None)
        return d

    # ---------- action journal (idempotency for game mutations) ----------
    def action_lookup(self, action_key: str) -> dict | None:
        r = self.q('SELECT * FROM actions WHERE action_key=?', (action_key,))
        return dict(r[0]) if r else None

    def action_intent(self, *, action_key: str | None, task_id: str | None, agent: str, pilot: str,
                      tool: str, action: str, args: dict, mutation: bool) -> int:
        return self.x('INSERT INTO actions(action_key,task_id,agent,pilot,tool,action,args,mutation,status,started_at) '
                      'VALUES(?,?,?,?,?,?,?,?,?,?)',
                      (action_key, task_id, agent, pilot, tool, action, _j(args), int(mutation), 'intent', time.time()))

    def action_finish(self, row_id: int, *, status: str, result_text: str = '', error_code: str | None = None,
                      secs: float = 0.0) -> None:
        self.x('UPDATE actions SET status=?, result_text=?, error_code=?, finished_at=?, secs=? WHERE id=?',
               (status, result_text[:4000], error_code, time.time(), secs, row_id))

    def unresolved_actions(self, pilot: str | None = None) -> list[dict]:
        sql = "SELECT * FROM actions WHERE mutation=1 AND status IN ('intent','unknown')"
        args: tuple = ()
        if pilot:
            sql += ' AND pilot=?'
            args = (pilot,)
        return [dict(r) for r in self.q(sql, args)]

    # ---------- missions ----------
    def mission_upsert(self, mission_id: str, **f: Any) -> None:
        self.x('INSERT INTO missions(mission_id) VALUES(?) ON CONFLICT(mission_id) DO NOTHING', (mission_id,))
        if f:
            cols = ', '.join(f'{k}=?' for k in f)
            self.x(f'UPDATE missions SET {cols} WHERE mission_id=?', (*f.values(), mission_id))

    def missions(self, pilot: str | None = None, status: str | None = None) -> list[dict]:
        sql, args = 'SELECT * FROM missions WHERE 1=1', []
        if pilot:
            sql += ' AND pilot=?'; args.append(pilot)
        if status:
            sql += ' AND status=?'; args.append(status)
        return [dict(r) for r in self.q(sql, tuple(args))]

    # ---------- observations ----------
    def observe(self, pilot: str, kind: str, data: Any) -> None:
        self.x('INSERT INTO observations(pilot,kind,data,observed_at) VALUES(?,?,?,?)', (pilot, kind, _j(data), time.time()))

    def latest_obs(self, pilot: str, kind: str) -> tuple[Any, float] | None:
        r = self.q('SELECT data, observed_at FROM observations WHERE pilot=? AND kind=? ORDER BY id DESC LIMIT 1', (pilot, kind))
        return (_u(r[0]['data']), r[0]['observed_at']) if r else None

    # ---------- plans ----------
    def plan_save(self, plan_id: str, **f: Any) -> None:
        for k in ('observation', 'plan'):
            if k in f and not isinstance(f[k], str):
                f[k] = _j(f[k])
        cols = ','.join(['plan_id', *f.keys()])
        qs = ','.join('?' * (len(f) + 1))
        self.x(f'INSERT OR REPLACE INTO plans({cols}) VALUES({qs})', (plan_id, *f.values()))

    # ---------- events ----------
    def event(self, ts: str, agent: str, event: str, task_id: str | None, a2a_task_id: str | None, data: dict) -> None:
        self.x('INSERT INTO events(ts,agent,event,task_id,a2a_task_id,data) VALUES(?,?,?,?,?,?)',
               (ts, agent, event, task_id, a2a_task_id, _j(data)))
