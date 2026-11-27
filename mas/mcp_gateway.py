"""Authenticated MCP v2 gateway for SpaceMolt with schema validation, auto-relogin, and write-ahead journal."""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import StreamableHTTPError, streamable_http_client
from mcp.shared.exceptions import MCPError

from .events import EventLog, register_secret, scrub
from .parsers import (
    extract_result,
    parse_active_missions,
    parse_cargo,
    parse_error,
    parse_login,
    parse_player,
    parse_status,
)
from .settings import config
from .store import Store

AUTH_ERROR_CODES = frozenset({
    'session_invalid',
    'session_required',
    'invalid_session',
    'unauthorized',
    'not_authenticated',
})
TRANSIENT_ERROR_CODES = frozenset({
    'action_pending',
    'in_transit',
    'rate_limited',
    'rate_limit',
    'busy',
    'timeout',
    'temporarily_unavailable',
    'server_busy',
})
LONG_TIMEOUT_ACTIONS = frozenset({'travel', 'jump'})
SECRET_ARG_KEYS = frozenset({'password', 'session_id', 'registration_code', 'token', 'api_key'})
_HEX32_RE = re.compile(r'^[0-9a-fA-F]{32}$')
TRANSPORT_EXCEPTIONS = (
    TimeoutError,
    ConnectionError,
    OSError,
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
    anyio.EndOfStream,
    httpx2.HTTPError,
    MCPError,
    StreamableHTTPError,
)
CATCHABLE_TRANSPORT_EXCEPTIONS = (*TRANSPORT_EXCEPTIONS, BaseExceptionGroup)


def _match_transport_exc(exc: BaseException) -> BaseException | None:
    if isinstance(exc, TRANSPORT_EXCEPTIONS):
        return exc
    if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        matched: BaseException | None = None
        for sub in exc.exceptions:
            found = _match_transport_exc(sub)
            if found is None:
                return None
            if matched is None:
                matched = found
        return matched
    return None


def _obs_stat(obs: dict[str, Any], short_k: str, raw_k: str) -> int:
    stats = obs.get('stats') if isinstance(obs.get('stats'), dict) else obs
    val = stats.get(short_k)
    if val is None:
        val = stats.get(raw_k)
    return int(val or 0)


class McpError(RuntimeError):
    def __init__(self, code: str, message: str, *, transient: bool = False):
        self.code = code
        self.message = message
        self.transient = transient
        super().__init__(f'{code}: {message}')


def _check_json_type(val: Any, expected: str | list[str]) -> bool:
    types = expected if isinstance(expected, list) else [expected]
    for t in types:
        if t == 'string' and isinstance(val, str):
            return True
        if t == 'integer' and isinstance(val, int) and not isinstance(val, bool):
            return True
        if t == 'number' and isinstance(val, (int, float)) and not isinstance(val, bool):
            return True
        if t == 'boolean' and isinstance(val, bool):
            return True
        if t == 'array' and isinstance(val, list):
            return True
        if t == 'object' and isinstance(val, dict):
            return True
        if t == 'null' and val is None:
            return True
    return False


class PilotSession:
    def __init__(
        self,
        pilot: str,
        store: Store,
        events: EventLog,
        *,
        agent: str = 'gateway',
        vault: str | None = None,
        mcp_url: str | None = None,
        transport_factory=None,
        keyring_mod=None,
        retry_delay: float = 1.0,
        max_retries: int = 3,
    ):
        self.pilot = pilot
        self.store = store
        self.events = events
        self.agent = agent
        self._vault = vault
        self._mcp_url = mcp_url
        self._transport_factory = transport_factory
        self._keyring = keyring_mod
        self.retry_delay = float(retry_delay)
        self.max_retries = int(max_retries)
        self.tools: dict[str, dict[str, Any]] = {}
        self.session_id: str | None = None
        # ponytail: per-session lock serializes concurrent calls on one PilotSession; per-action_key locks if parallel queries matter
        self._lock = asyncio.Lock()

    @property
    def vault(self) -> str:
        return self._vault or config()['keyring_vault']

    @property
    def mcp_url(self) -> str:
        return self._mcp_url or config()['mcp_endpoint']

    @asynccontextmanager
    async def _open_session(self):
        if self._transport_factory is not None:
            async with self._transport_factory(self.mcp_url) as t:
                if isinstance(t, tuple) and len(t) == 2:
                    read, write = t
                    async with ClientSession(read, write, read_timeout_seconds=60.0) as session:
                        await session.initialize()
                        yield session
                else:
                    if hasattr(t, 'initialize'):
                        res = t.initialize()
                        if inspect.isawaitable(res):
                            await res
                    yield t
        else:
            async with httpx2.AsyncClient(timeout=httpx2.Timeout(30.0, read=620.0)) as http_client:
                async with streamable_http_client(self.mcp_url, http_client=http_client) as (read, write):
                    async with ClientSession(read, write, read_timeout_seconds=60.0) as session:
                        await session.initialize()
                        yield session

    async def _discover_tools_unlocked(self) -> dict[str, dict[str, Any]]:
        try:
            async with self._open_session() as session:
                res = await session.list_tools()
        except CATCHABLE_TRANSPORT_EXCEPTIONS as raw_exc:
            t_exc = _match_transport_exc(raw_exc)
            if t_exc is None:
                raise
            raise McpError('transport_error', str(scrub(str(t_exc))), transient=True) from raw_exc
        tools: dict[str, dict[str, Any]] = {}
        for t in getattr(res, 'tools', ()) or ():
            schema = getattr(t, 'input_schema', None)
            if schema is None:
                schema = getattr(t, 'inputSchema', None)
            tools[t.name] = dict(schema or {})
        self.tools = tools
        self.events.emit('mcp.discover', msg=f'Discovered {len(tools)} tools', pilot=self.pilot, count=len(tools))
        return self.tools

    async def discover_tools(self) -> dict[str, dict[str, Any]]:
        async with self._lock:
            return await self._discover_tools_unlocked()

    def validate_args(self, tool_name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        if tool_name not in self.tools:
            raise McpError('unknown_tool', f'Unknown tool: {tool_name}')
        schema = self.tools[tool_name] or {}
        props = schema.get('properties') or {}
        required = schema.get('required') or []
        out = dict(args or {})

        for k in required:
            if k not in out or out[k] is None:
                raise McpError('invalid_argument', f'{tool_name}: missing required argument {k!r}')

        if schema.get('additionalProperties') is False:
            for k in out:
                if k not in props:
                    raise McpError('invalid_argument', f'{tool_name}: unexpected argument {k!r}')

        for k, val in out.items():
            if val is None or k not in props:
                continue
            prop = props[k]
            if not isinstance(prop, dict):
                continue
            if 'type' in prop and not _check_json_type(val, prop['type']):
                raise McpError('invalid_argument', f'{tool_name}.{k}: expected {prop["type"]}, got {type(val).__name__}')
            if 'enum' in prop and val not in prop['enum']:
                raise McpError('invalid_argument', f'{tool_name}.{k}: value {val!r} not in {prop["enum"]}')
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                if 'minimum' in prop and val < prop['minimum']:
                    raise McpError('invalid_argument', f'{tool_name}.{k}: {val} < minimum {prop["minimum"]}')
                if 'maximum' in prop and val > prop['maximum']:
                    raise McpError('invalid_argument', f'{tool_name}.{k}: {val} > maximum {prop["maximum"]}')

        if tool_name == 'spacemolt' and out.get('action') == 'complete_mission':
            mid = out.get('mission_id') if out.get('mission_id') is not None else out.get('id')
            if not isinstance(mid, str) or not _HEX32_RE.fullmatch(mid):
                raise McpError('invalid_argument', 'complete_mission requires a 32-hex mission_id')

        return out

    async def _login_unlocked(self) -> str:
        kr = self._keyring
        if kr is None:
            import keyring as kr
        pw = kr.get_password(self.vault, self.pilot)
        if not pw:
            raise McpError('missing_credentials', f'No password in vault {self.vault!r} for pilot {self.pilot}')
        register_secret(pw)

        if not self.tools:
            await self._discover_tools_unlocked()

        login_args = {'action': 'login', 'username': self.pilot, 'password': pw}
        if 'spacemolt_auth' in self.tools:
            login_args = self.validate_args('spacemolt_auth', login_args)

        try:
            async with self._open_session() as session:
                res = await session.call_tool('spacemolt_auth', login_args, read_timeout_seconds=60.0)
        except CATCHABLE_TRANSPORT_EXCEPTIONS as raw_exc:
            t_exc = _match_transport_exc(raw_exc)
            if t_exc is None:
                raise
            raise McpError('transport_error', str(scrub(str(t_exc))), transient=True) from raw_exc

        err = parse_error(res)
        if err is not None:
            raise McpError(err[0], str(scrub(err[1])), transient=err[0] in TRANSIENT_ERROR_CODES)
        try:
            sid = parse_login(res)
        except ValueError as exc:
            raise McpError('login_failed', str(scrub(str(exc)))) from exc

        register_secret(sid)
        self.session_id = sid
        self.events.emit('mcp.login', msg=f'Authenticated pilot {self.pilot}', pilot=self.pilot)
        return sid

    async def login(self) -> str:
        async with self._lock:
            return await self._login_unlocked()

    async def call(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
        *,
        mutation: bool = False,
        action_key: str | None = None,
        task_id: str | int | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        async with self._lock:
            return await self._call_unlocked(
                tool_name,
                args,
                mutation=mutation,
                action_key=action_key,
                task_id=task_id,
                timeout=timeout,
            )

    async def _call_unlocked(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
        *,
        mutation: bool = False,
        action_key: str | None = None,
        task_id: str | int | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        task_id_str = str(task_id) if task_id is not None else None
        if not self.tools:
            await self._discover_tools_unlocked()
        if tool_name != 'spacemolt_auth' and not self.session_id:
            await self._login_unlocked()

        call_args = dict(args or {})
        if tool_name != 'spacemolt_auth':
            schema = self.tools.get(tool_name) or {}
            props = schema.get('properties') or {}
            req = schema.get('required') or []
            if 'session_id' in props or 'session_id' in req:
                call_args['session_id'] = self.session_id

        call_args = self.validate_args(tool_name, call_args)
        action = str(call_args.get('action', tool_name))
        eff_timeout = max(float(timeout), 600.0) if action in LONG_TIMEOUT_ACTIONS else float(timeout)
        safe_args = scrub({k: v for k, v in call_args.items() if k not in SECRET_ARG_KEYS})

        row_id: int | None = None
        if mutation:
            if action_key:
                prev = self.store.action_lookup(action_key)
                if prev:
                    if prev['status'] in ('intent', 'unknown'):
                        await self._reconcile_unresolved_unlocked()
                        prev = self.store.action_lookup(action_key) or prev
                    if prev['status'] == 'confirmed':
                        self.events.emit(
                            'mcp.idempotent_hit',
                            task_id=task_id_str,
                            msg=f'{tool_name}.{action} already confirmed ({action_key})',
                            pilot=self.pilot,
                            action=action,
                            action_key=action_key,
                        )
                        return {
                            'ok': True,
                            'idempotent_hit': True,
                            'text': prev.get('result_text') or '',
                            'structured': None,
                            'raw': None,
                            'action_key': action_key,
                        }
                    if prev['status'] in ('intent', 'unknown'):
                        raise McpError(
                            'action_unresolved',
                            f'Action {action_key} is unresolved ({prev["status"]})',
                            transient=True,
                        )
                    # Previous attempt failed cleanly; reuse row without violating UNIQUE(action_key).
                    row_id = prev['id']
                    self.store.x(
                        'UPDATE actions SET task_id=?, agent=?, pilot=?, tool=?, action=?, args=?, '
                        "status='intent', error_code=NULL, result_text='', started_at=?, finished_at=NULL, secs=0.0 "
                        'WHERE id=?',
                        (
                            task_id_str,
                            self.agent,
                            self.pilot,
                            tool_name,
                            action,
                            json.dumps(safe_args, ensure_ascii=False, default=str),
                            time.time(),
                            row_id,
                        ),
                    )
                else:
                    row_id = self.store.action_intent(
                        action_key=action_key,
                        task_id=task_id_str,
                        agent=self.agent,
                        pilot=self.pilot,
                        tool=tool_name,
                        action=action,
                        args=safe_args,
                        mutation=True,
                    )
            else:
                row_id = self.store.action_intent(
                    action_key=None,
                    task_id=task_id_str,
                    agent=self.agent,
                    pilot=self.pilot,
                    tool=tool_name,
                    action=action,
                    args=safe_args,
                    mutation=True,
                )

        relogins = 0
        transient_attempts = 0
        t0 = time.monotonic()

        while True:
            try:
                async with self._open_session() as session:
                    res = await session.call_tool(tool_name, call_args, read_timeout_seconds=eff_timeout)
            except CATCHABLE_TRANSPORT_EXCEPTIONS as raw_exc:
                t_exc = _match_transport_exc(raw_exc)
                if t_exc is None:
                    raise
                elapsed = time.monotonic() - t0
                msg = str(scrub(str(t_exc)))
                if mutation and row_id is not None:
                    self.store.action_finish(
                        row_id,
                        status='unknown',
                        result_text=msg,
                        error_code=type(t_exc).__name__,
                        secs=elapsed,
                    )
                    self.events.emit(
                        'mcp.transport_unknown',
                        task_id=task_id_str,
                        msg=f'{tool_name}.{action} transport drop: {type(t_exc).__name__}',
                        pilot=self.pilot,
                        action_key=action_key,
                    )
                    raise McpError('transport_unknown', msg, transient=True) from raw_exc

                transient_attempts += 1
                if transient_attempts <= self.max_retries:
                    await asyncio.sleep(self.retry_delay * transient_attempts)
                    continue
                raise McpError('transport_error', msg, transient=True) from raw_exc

            text, structured, is_err = extract_result(res)
            err = parse_error(res)
            if err is not None or is_err:
                code, msg = err if err is not None else ('unknown_error', text or 'Tool error')
                elapsed = time.monotonic() - t0
                clean_msg = str(scrub(text or msg))

                if code in AUTH_ERROR_CODES and tool_name != 'spacemolt_auth':
                    relogins += 1
                    if relogins > 2:
                        if mutation and row_id is not None:
                            self.store.action_finish(
                                row_id, status='failed', result_text=clean_msg, error_code=code, secs=elapsed
                            )
                        raise McpError(code, str(scrub(msg)), transient=False)
                    try:
                        await self._login_unlocked()
                    except Exception as login_exc:
                        if mutation and row_id is not None:
                            l_code = login_exc.code if isinstance(login_exc, McpError) else type(login_exc).__name__
                            self.store.action_finish(
                                row_id,
                                status='failed',
                                result_text=str(scrub(str(login_exc))),
                                error_code=l_code,
                                secs=time.monotonic() - t0,
                            )
                        raise
                    call_args['session_id'] = self.session_id
                    continue

                if code in TRANSIENT_ERROR_CODES:
                    transient_attempts += 1
                    if transient_attempts <= self.max_retries:
                        self.events.emit(
                            'mcp.retry',
                            task_id=task_id_str,
                            msg=f'{tool_name}.{action} transient {code}, retry {transient_attempts}',
                            pilot=self.pilot,
                            code=code,
                        )
                        await asyncio.sleep(self.retry_delay * transient_attempts)
                        continue
                    if mutation and row_id is not None:
                        self.store.action_finish(
                            row_id, status='failed', result_text=clean_msg, error_code=code, secs=elapsed
                        )
                    raise McpError(code, str(scrub(msg)), transient=True)

                if mutation and row_id is not None:
                    self.store.action_finish(
                        row_id, status='failed', result_text=clean_msg, error_code=code, secs=elapsed
                    )
                self.events.emit(
                    'mcp.error',
                    task_id=task_id_str,
                    msg=f'{tool_name}.{action} failed: {code}',
                    pilot=self.pilot,
                    code=code,
                )
                raise McpError(code, str(scrub(msg)), transient=False)

            elapsed = time.monotonic() - t0
            clean_text = str(scrub(text))
            if mutation and row_id is not None:
                self.store.action_finish(row_id, status='confirmed', result_text=clean_text, secs=elapsed)
            self.events.emit(
                'mcp.call',
                task_id=task_id_str,
                msg=f'{tool_name}.{action} ok ({elapsed:.2f}s)',
                pilot=self.pilot,
                tool=tool_name,
                action=action,
                mutation=mutation,
            )
            return {
                'ok': True,
                'idempotent_hit': False,
                'text': text,
                'structured': structured,
                'raw': res,
                'action_key': action_key,
            }

    async def _safe_query(self, action: str, parser) -> Any:
        try:
            res = await self._call_unlocked('spacemolt', {'action': action}, mutation=False)
            return parser(res['raw'])
        except Exception:
            return None

    async def reconcile_unresolved(self) -> list[dict[str, Any]]:
        async with self._lock:
            return await self._reconcile_unresolved_unlocked()

    async def _reconcile_unresolved_unlocked(self) -> list[dict[str, Any]]:
        pending = self.store.unresolved_actions(pilot=self.pilot)
        if not pending:
            return []

        status = await self._safe_query('get_status', parse_status)
        cargo = await self._safe_query('get_cargo', parse_cargo)
        active_missions = await self._safe_query('get_active_missions', parse_active_missions)
        player = await self._safe_query('get_player', parse_player)

        results: list[dict[str, Any]] = []
        for row in pending:
            act = row['action']
            raw_args = row.get('args')
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args)
                except ValueError:
                    args = {}
            else:
                args = dict(raw_args or {})

            new_status = 'failed'
            err_code: str | None = None
            note = ''

            if act == 'undock':
                if status is None:
                    new_status, err_code, note = 'unknown', 'reconciled_unverified', 'reconciled: missing status'
                elif not status['docked']:
                    new_status, note = 'confirmed', 'reconciled: ship is undocked'
                else:
                    new_status, err_code, note = 'failed', 'reconciled_failed', 'reconciled: ship still docked'
            elif act == 'dock':
                if status is None:
                    new_status, err_code, note = 'unknown', 'reconciled_unverified', 'reconciled: missing status'
                elif status['docked']:
                    new_status, note = 'confirmed', 'reconciled: ship is docked'
                else:
                    new_status, err_code, note = 'failed', 'reconciled_failed', 'reconciled: ship not docked'
            elif act == 'travel':
                target = args.get('poi') or args.get('target_poi') or args.get('id')
                if status is None:
                    new_status, err_code, note = 'unknown', 'reconciled_unverified', 'reconciled: missing status'
                elif status['in_transit']:
                    results.append({'id': row['id'], 'action_key': row['action_key'], 'action': act, 'status': 'unknown', 'note': 'still in transit'})
                    continue
                elif (target and status['poi'] == target) or (not target and not status['docked']):
                    new_status, note = 'confirmed', f'reconciled: arrived at {status["poi"]}'
                else:
                    new_status, err_code, note = 'failed', 'reconciled_failed', f'reconciled: at {status["poi"]}, not {target}'
            elif act == 'jump':
                target = args.get('system') or args.get('id')
                if status is None:
                    new_status, err_code, note = 'unknown', 'reconciled_unverified', 'reconciled: missing status'
                elif status['in_transit']:
                    results.append({'id': row['id'], 'action_key': row['action_key'], 'action': act, 'status': 'unknown', 'note': 'still in transit'})
                    continue
                elif target and status['system'] == target:
                    new_status, note = 'confirmed', f'reconciled: jumped to {status["system"]}'
                else:
                    new_status, err_code, note = 'failed', 'reconciled_failed', f'reconciled: in {status["system"]}, not {target}'
            elif act == 'accept_mission':
                tid = args.get('template_id') or args.get('id') or args.get('mission_id')
                if active_missions is None:
                    new_status, err_code, note = 'unknown', 'reconciled_unverified', 'reconciled: missing active_missions'
                elif tid and any(
                    m.get('template_id') == tid or m.get('mission_id') == tid for m in active_missions
                ):
                    new_status, note = 'confirmed', f'reconciled: mission {tid} active'
                else:
                    new_status, err_code, note = 'failed', 'reconciled_failed', f'reconciled: mission {tid} not active'
            elif act == 'complete_mission':
                mid = args.get('mission_id') or args.get('id')
                mid_low = mid.lower() if isinstance(mid, str) else ''
                if active_missions is None:
                    new_status, err_code, note = 'unknown', 'reconciled_unverified', 'reconciled: missing active_missions'
                elif mid_low and all((m.get('mission_id') or '').lower() != mid_low for m in active_missions):
                    new_status, note = 'confirmed', f'reconciled: mission {mid} completed'
                else:
                    new_status, err_code, note = 'failed', 'reconciled_failed', f'reconciled: mission {mid} still active'
            elif act == 'mine':
                prev_p = self.store.latest_obs(self.pilot, 'player')
                prev_c = self.store.latest_obs(self.pilot, 'cargo')
                if player and prev_p and isinstance(prev_p[0], dict):
                    old_ore = _obs_stat(prev_p[0], 'ore', 'ore_mined')
                    if player['stats']['ore'] > old_ore:
                        new_status, note = 'confirmed', 'reconciled: ore_mined increased'
                    else:
                        new_status, err_code, note = 'failed', 'reconciled_failed', 'reconciled: ore_mined unchanged'
                elif cargo is not None and prev_c and isinstance(prev_c[0], list):
                    old_qty = sum(int(i.get('quantity', 0)) for i in prev_c[0] if isinstance(i, dict))
                    cur_qty = sum(int(i.get('quantity', 0)) for i in cargo)
                    if cur_qty > old_qty:
                        new_status, note = 'confirmed', 'reconciled: cargo increased'
                    else:
                        new_status, err_code, note = 'failed', 'reconciled_failed', 'reconciled: cargo unchanged'
                elif (player is None and cargo is None) or (player is None and prev_p) or (cargo is None and prev_c):
                    new_status, err_code, note = 'unknown', 'reconciled_unverified', 'reconciled: missing player/cargo'
                else:
                    new_status, err_code, note = 'failed', 'reconciled_unverified', 'reconciled: no prior snapshot'
            elif act == 'buy':
                prev_p = self.store.latest_obs(self.pilot, 'player')
                prev_c = self.store.latest_obs(self.pilot, 'cargo')
                item_id = args.get('item_id') or args.get('id')
                if player and prev_p and isinstance(prev_p[0], dict):
                    old_spent = _obs_stat(prev_p[0], 'spent', 'credits_spent')
                    if player['stats']['spent'] > old_spent:
                        new_status, note = 'confirmed', 'reconciled: credits_spent increased'
                    else:
                        new_status, err_code, note = 'failed', 'reconciled_failed', 'reconciled: credits_spent unchanged'
                elif cargo is not None and prev_c and isinstance(prev_c[0], list) and item_id:
                    old_q = sum(int(i.get('quantity', 0)) for i in prev_c[0] if isinstance(i, dict) and i.get('item_id') == item_id)
                    cur_q = sum(int(i.get('quantity', 0)) for i in cargo if i.get('item_id') == item_id)
                    if cur_q > old_q:
                        new_status, note = 'confirmed', f'reconciled: {item_id} increased'
                    else:
                        new_status, err_code, note = 'failed', 'reconciled_failed', f'reconciled: {item_id} unchanged'
                elif (player is None and cargo is None) or (player is None and prev_p) or (cargo is None and prev_c):
                    new_status, err_code, note = 'unknown', 'reconciled_unverified', 'reconciled: missing player/cargo'
                else:
                    new_status, err_code, note = 'failed', 'reconciled_unverified', 'reconciled: no prior snapshot'
            elif act == 'sell':
                prev_p = self.store.latest_obs(self.pilot, 'player')
                prev_c = self.store.latest_obs(self.pilot, 'cargo')
                item_id = args.get('item_id') or args.get('id')
                if player and prev_p and isinstance(prev_p[0], dict):
                    old_earned = _obs_stat(prev_p[0], 'earned', 'credits_earned')
                    if player['stats']['earned'] > old_earned:
                        new_status, note = 'confirmed', 'reconciled: credits_earned increased'
                    else:
                        new_status, err_code, note = 'failed', 'reconciled_failed', 'reconciled: credits_earned unchanged'
                elif cargo is not None and prev_c and isinstance(prev_c[0], list) and item_id:
                    old_q = sum(int(i.get('quantity', 0)) for i in prev_c[0] if isinstance(i, dict) and i.get('item_id') == item_id)
                    cur_q = sum(int(i.get('quantity', 0)) for i in cargo if i.get('item_id') == item_id)
                    if cur_q < old_q:
                        new_status, note = 'confirmed', f'reconciled: {item_id} decreased'
                    else:
                        new_status, err_code, note = 'failed', 'reconciled_failed', f'reconciled: {item_id} unchanged'
                elif (player is None and cargo is None) or (player is None and prev_p) or (cargo is None and prev_c):
                    new_status, err_code, note = 'unknown', 'reconciled_unverified', 'reconciled: missing player/cargo'
                else:
                    new_status, err_code, note = 'failed', 'reconciled_unverified', 'reconciled: no prior snapshot'
            elif act == 'refuel':
                prev_s = self.store.latest_obs(self.pilot, 'status')
                if status is None:
                    new_status, err_code, note = 'unknown', 'reconciled_unverified', 'reconciled: missing status'
                elif prev_s and isinstance(prev_s[0], dict):
                    if status['fuel'] > int(prev_s[0].get('fuel', 0)):
                        new_status, note = 'confirmed', 'reconciled: fuel increased'
                    else:
                        new_status, err_code, note = 'failed', 'reconciled_failed', 'reconciled: fuel unchanged'
                elif status['max_fuel'] > 0 and status['fuel'] == status['max_fuel']:
                    new_status, note = 'confirmed', 'reconciled: fuel full'
                else:
                    new_status, err_code, note = 'failed', 'reconciled_unverified', 'reconciled: no prior snapshot'
            else:
                new_status, err_code, note = 'failed', 'reconciled_unverified', f'reconciled: unsupported action {act}'

            self.store.action_finish(row['id'], status=new_status, result_text=note, error_code=err_code)
            self.events.emit(
                'mcp.reconcile',
                task_id=row.get('task_id'),
                msg=f'{act} ({row["action_key"]}) -> {new_status}',
                pilot=self.pilot,
                action_key=row.get('action_key'),
                status=new_status,
            )
            results.append({'id': row['id'], 'action_key': row.get('action_key'), 'action': act, 'status': new_status, 'note': note})
        return results


if __name__ == '__main__':
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from unittest import mock

    async def _self_check() -> None:
        from mcp.types import CallToolResult, TextContent, Tool

        calls: list[tuple[str, dict, float | None]] = []
        state = {'docked': True, 'expired_once': True}

        class _FakeSession:
            async def initialize(self):
                return None

            async def list_tools(self):
                return SimpleNamespace(tools=[
                    Tool(
                        name='spacemolt_auth',
                        input_schema={'type': 'object', 'properties': {'action': {'type': 'string'}, 'username': {'type': 'string'}, 'password': {'type': 'string'}}, 'required': ['action']},
                    ),
                    Tool(
                        name='spacemolt',
                        input_schema={'type': 'object', 'properties': {'action': {'type': 'string'}, 'session_id': {'type': 'string'}, 'poi': {'type': 'string'}}, 'required': ['action', 'session_id']},
                    ),
                    Tool(
                        name='spacemolt_market',
                        input_schema={'type': 'object', 'properties': {'action': {'type': 'string'}, 'session_id': {'type': 'string'}}, 'required': ['action', 'session_id']},
                    ),
                ])

            async def call_tool(self, name, arguments=None, read_timeout_seconds=None):
                args = dict(arguments or {})
                calls.append((name, args, read_timeout_seconds))
                if name == 'spacemolt_auth':
                    return CallToolResult(content=[TextContent(type='text', text='Session ID: sm_sess_offline_check_1')])
                act = args.get('action')
                if act == 'get_status':
                    if state['expired_once']:
                        state['expired_once'] = False
                        return CallToolResult(content=[TextContent(type='text', text='Error: session_invalid: expired')], is_error=True)
                    d_str = 'DOCKED' if state['docked'] else 'UNDOCKED'
                    return CallToolResult(content=[TextContent(type='text', text=f'Pilot: P | Credits: 250\nFuel: 100/100 | Cargo: 0/100\nLocation: Haven (haven) -> GE (grand_exchange) [{d_str}]\nIn Transit: false')])
                if act == 'travel':
                    state['docked'] = False
                    return CallToolResult(content=[TextContent(type='text', text='Arrived at commerce_fields.')])
                return CallToolResult(content=[TextContent(type='text', text='ok')])

        @asynccontextmanager
        async def _fake_transport(_url: str):
            yield _FakeSession()

        class _FakeKeyring:
            def get_password(self, _vault: str, _user: str) -> str:
                return 'offline-secret-pw'

        with TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            with mock.patch('mas.events.LOGS', tpath / 'logs'):
                st = Store(tpath / 'gw.db')
                ev = EventLog('gw', 'self_check', store=st)
                gw = PilotSession('TEST-PILOT', st, ev, transport_factory=_fake_transport, keyring_mod=_FakeKeyring(), retry_delay=0.01)
                await gw.discover_tools()
                gw.validate_args('spacemolt_market', {'action': 'view_market', 'session_id': 's', 'category': 'ore', 'since': 1})
                await gw.login()
                await gw.call('spacemolt', {'action': 'get_status'})
                await gw.call('spacemolt', {'action': 'travel', 'poi': 'commerce_fields'}, mutation=True, action_key='k1', timeout=5.0)
                await gw.call('spacemolt', {'action': 'travel', 'poi': 'commerce_fields'}, mutation=True, action_key='k1', timeout=5.0)
                assert any(c[0] == 'spacemolt' and c[1].get('action') == 'travel' and c[2] >= 600.0 for c in calls)
                assert sum(1 for c in calls if c[1].get('action') == 'travel') == 1
                row = st.action_lookup('k1')
                assert row and row['status'] == 'confirmed'
                assert 'offline-secret-pw' not in (row['args'] or '') and 'sm_sess_offline_check_1' not in (row['args'] or '')
                st.db.close()

    asyncio.run(_self_check())
    print('MCP GATEWAY SELF-TEST PASS')
