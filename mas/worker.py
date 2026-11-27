"""Independent A2A v1 worker server for SpaceMolt MAS (miner on 9101, trader on 9102)."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from a2a.helpers import (
    get_data_parts,
    get_message_text,
    new_data_part,
    new_task_from_user_message,
    new_text_message,
    new_text_part,
)
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    ListTasksRequest,
    ListTasksResponse,
    Task,
    TaskState,
)
from google.protobuf import json_format
from starlette.applications import Starlette

from .events import EventLog, scrub
from .mcp_gateway import McpError, PilotSession
from .parsers import (
    parse_active_missions,
    parse_cargo,
    parse_market,
    parse_missions,
    parse_player,
    parse_poi,
    parse_status,
)
from .settings import config, db_path, pilots
from .store import Store

_HEX32_RE = re.compile(r'\b([0-9a-fA-F]{32})\b')


def _coerce_ints(val: Any) -> Any:
    """Recursively convert integer-valued floats from A2A protobuf Struct/DataPart back to int."""
    if isinstance(val, bool) or val is None:
        return val
    if isinstance(val, float):
        return int(val) if val.is_integer() else val
    if isinstance(val, dict):
        return {k: _coerce_ints(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_coerce_ints(x) for x in val]
    return val


class SqliteTaskStore(TaskStore):
    """Durable SQLite-backed A2A TaskStore persisted in Store.a2a_tasks."""

    def __init__(self, store: Store, agent: str = 'worker'):
        self.store = store
        self.agent = agent

    async def save(self, task: Task, context: Any = None) -> None:
        state_name = TaskState.Name(task.status.state)
        body_json = json_format.MessageToJson(task)
        self.store.a2a_save(task.id, self.agent, task.context_id or None, state_name, body_json)

    async def get(self, task_id: str, context: Any = None) -> Task | None:
        row = self.store.a2a_get(task_id)
        if not row or not row.get('body'):
            return None
        return json_format.Parse(row['body'], Task(), ignore_unknown_fields=True)

    async def list(self, params: ListTasksRequest | None = None, context: Any = None) -> ListTasksResponse:
        rows = self.store.a2a_list(agent=self.agent)
        tasks = [json_format.Parse(r['body'], Task(), ignore_unknown_fields=True) for r in rows if r.get('body')]
        return ListTasksResponse(tasks=tasks)

    async def delete(self, task_id: str, context: Any = None) -> None:
        self.store.a2a_delete(task_id)


class SpaceMoltWorker(AgentExecutor):
    def __init__(self, role: str, mode: str, store: Store, task_store: SqliteTaskStore):
        self.role = role
        self.mode = mode
        self.store = store
        self.task_store = task_store
        self.events = EventLog(role, mode, store=store)
        self._sessions: dict[str, PilotSession] = {}
        self._pilot_locks: dict[str, asyncio.Lock] = {}

    def _get_session(self, pilot: str) -> PilotSession:
        allowed = pilots(self.mode)
        if pilot not in allowed:
            raise ValueError(f'Pilot {pilot!r} not permitted in mode {self.mode!r} (allowed: {allowed})')
        if pilot not in self._sessions:
            self._sessions[pilot] = PilotSession(
                pilot,
                self.store,
                self.events,
                agent=self.role,
                retry_delay=0.25,
            )
        return self._sessions[pilot]

    def _get_lock(self, pilot: str) -> asyncio.Lock:
        if pilot not in self._pilot_locks:
            self._pilot_locks[pilot] = asyncio.Lock()
        return self._pilot_locks[pilot]

    @staticmethod
    def _extract_payload(message: Any) -> dict[str, Any]:
        if message is not None:
            parts = getattr(message, 'parts', message)
            data_parts = get_data_parts(parts)
            if data_parts:
                first = data_parts[0]
                if isinstance(first, dict):
                    return _coerce_ints(first)
            txt = (get_message_text(message) or '').strip()
            if txt.startswith('{'):
                try:
                    return _coerce_ints(json.loads(txt))
                except ValueError:
                    pass
            if txt:
                return {'skill': 'status', 'raw_text': txt}
        return {}

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task or new_task_from_user_message(context.message)
        if context.current_task is None:
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue=event_queue, task_id=task.id, context_id=task.context_id)

        payload = self._extract_payload(context.message)
        self.store.kv_set(f'a2a_payload:{task.id}', payload)
        await updater.update_status(
            state=TaskState.TASK_STATE_WORKING,
            message=new_text_message(f'{self.role} executing {payload.get("skill") or payload.get("kind") or "task"}'),
        )

        try:
            result = await self._dispatch_payload(payload, a2a_task_id=task.id)
            clean_res = scrub(result)
            await updater.add_artifact(
                parts=[
                    new_data_part(clean_res if isinstance(clean_res, dict) else {'result': clean_res}),
                    new_text_part(text=json.dumps(clean_res, ensure_ascii=False, default=str)),
                ]
            )
            await updater.update_status(
                state=TaskState.TASK_STATE_COMPLETED,
                message=new_text_message(f'{self.role} completed task'),
            )
        except Exception as exc:
            err_msg = str(scrub(str(exc)))
            self.events.emit(
                'worker.task_failed',
                task_id=str(payload.get('task_id') or task.id),
                a2a_task_id=task.id,
                msg=f'{self.role} task failed: {err_msg}',
                error=err_msg,
            )
            await updater.update_status(
                state=TaskState.TASK_STATE_FAILED,
                message=new_text_message(f'Task failed: {err_msg}'),
            )

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.current_task is not None:
            updater = TaskUpdater(
                event_queue=event_queue,
                task_id=context.current_task.id,
                context_id=context.current_task.context_id,
            )
            await updater.update_status(
                state=TaskState.TASK_STATE_CANCELED,
                message=new_text_message('Task canceled'),
            )

    async def resume_incomplete_tasks(self) -> None:
        """On worker startup, reconcile unresolved actions and finish interrupted A2A tasks."""
        open_rows = self.store.a2a_list(
            agent=self.role,
            states=('TASK_STATE_SUBMITTED', 'TASK_STATE_WORKING'),
        )
        for row in open_rows:
            a2a_id = row['task_id']
            task_obj = await self.task_store.get(a2a_id, None)
            if task_obj is None:
                continue
            payload = self.store.kv_get(f'a2a_payload:{a2a_id}')
            if not isinstance(payload, dict) or not payload:
                for msg in getattr(task_obj, 'history', ()):
                    payload = self._extract_payload(msg)
                    if payload:
                        break
            payload = _coerce_ints(payload or {})
            self.events.emit(
                'worker.resume_task',
                task_id=str(payload.get('task_id') or a2a_id),
                a2a_task_id=a2a_id,
                msg=f'Resuming interrupted A2A task {a2a_id}',
            )
            try:
                result = await self._dispatch_payload(payload, a2a_task_id=a2a_id)
                clean_res = scrub(result)
                task_obj.status.state = TaskState.TASK_STATE_COMPLETED
                task_obj.status.message.CopyFrom(new_text_message(f'{self.role} resumed and completed task'))
                await self.task_store.save(task_obj, None)
                self.events.emit(
                    'worker.resumed_ok',
                    task_id=str(payload.get('task_id') or a2a_id),
                    a2a_task_id=a2a_id,
                    msg=f'Completed resumed task {a2a_id}',
                    result=clean_res,
                )
            except Exception as exc:
                err_msg = str(scrub(str(exc)))
                task_obj.status.state = TaskState.TASK_STATE_FAILED
                task_obj.status.message.CopyFrom(new_text_message(f'Resume failed: {err_msg}'))
                await self.task_store.save(task_obj, None)

    async def _dispatch_payload(self, payload: dict[str, Any], *, a2a_task_id: str) -> dict[str, Any]:
        payload = _coerce_ints(payload)
        skill = str(payload.get('skill') or payload.get('kind') or 'survey_site').strip()
        default_pilot = pilots(self.mode)[0 if self.role == 'miner' else min(1, len(pilots(self.mode)) - 1)]
        pilot = str(payload.get('pilot') or default_pilot)
        args = _coerce_ints(dict(payload.get('args') or payload.get('params') or {}))
        task_id = str(payload.get('task_id') or a2a_task_id)
        idem_key = str(payload.get('idem_key') or f'{self.role}:{skill}:{pilot}:{task_id}')

        self.events.emit(
            'worker.skill_start',
            task_id=task_id,
            a2a_task_id=a2a_id if (a2a_id := a2a_task_id) else None,
            msg=f'{self.role}.{skill} on {pilot}',
            pilot=pilot,
            skill=skill,
            args=args,
            idem_key=idem_key,
        )

        async with self._get_lock(pilot):
            sess = self._get_session(pilot)
            await sess.reconcile_unresolved()

            if skill == 'survey_site':
                res = await self._skill_survey_site(sess, pilot, args, idem_key, task_id)
            elif skill == 'mine_batch':
                res = await self._skill_mine_batch(sess, pilot, args, idem_key, task_id)
            elif skill == 'scan_market':
                res = await self._skill_scan_market(sess, pilot, args, idem_key, task_id)
            elif skill == 'accept_missions':
                res = await self._skill_accept_missions(sess, pilot, args, idem_key, task_id)
            elif skill == 'buy_items':
                res = await self._skill_buy_items(sess, pilot, args, idem_key, task_id)
            elif skill == 'sell_items':
                res = await self._skill_sell_items(sess, pilot, args, idem_key, task_id)
            elif skill == 'complete_missions':
                res = await self._skill_complete_missions(sess, pilot, args, idem_key, task_id)
            else:
                # Default safe status inspection
                st_res = await sess.call('spacemolt', {'action': 'get_status'}, mutation=False, task_id=task_id)
                st = parse_status(st_res['raw'])
                self.store.observe(pilot, 'status', st)
                res = {'ok': True, 'skill': skill, 'pilot': pilot, 'status': st}

        self.events.emit(
            'worker.skill_done',
            task_id=task_id,
            a2a_task_id=a2a_task_id,
            msg=f'{self.role}.{skill} finished on {pilot}',
            pilot=pilot,
            skill=skill,
            result=res,
        )
        return res

    async def _refresh_pilot_state(self, sess: PilotSession, pilot: str, task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        st_res = await sess.call('spacemolt', {'action': 'get_status'}, mutation=False, task_id=task_id)
        status = parse_status(st_res['raw'])
        self.store.observe(pilot, 'status', status)

        pl_res = await sess.call('spacemolt', {'action': 'get_player'}, mutation=False, task_id=task_id)
        player = parse_player(pl_res['raw'], structured=pl_res.get('structured'))
        self.store.observe(pilot, 'player', player)
        return status, player

    async def _ensure_at_poi(
        self,
        sess: PilotSession,
        pilot: str,
        target_poi: str,
        *,
        want_docked: bool,
        idem_key: str,
        task_id: str,
    ) -> dict[str, Any]:
        status, _ = await self._refresh_pilot_state(sess, pilot, task_id)
        if status['poi'] != target_poi:
            if status['docked']:
                await sess.call(
                    'spacemolt',
                    {'action': 'undock'},
                    mutation=True,
                    action_key=f'{idem_key}:undock',
                    task_id=task_id,
                )
            await sess.call(
                'spacemolt',
                {'action': 'travel', 'poi': target_poi},
                mutation=True,
                action_key=f'{idem_key}:travel:{target_poi}',
                task_id=task_id,
            )
            status, _ = await self._refresh_pilot_state(sess, pilot, task_id)

        if want_docked and not status['docked']:
            await sess.call(
                'spacemolt',
                {'action': 'dock'},
                mutation=True,
                action_key=f'{idem_key}:dock:{target_poi}',
                task_id=task_id,
            )
            status, _ = await self._refresh_pilot_state(sess, pilot, task_id)
        elif not want_docked and status['docked']:
            await sess.call(
                'spacemolt',
                {'action': 'undock'},
                mutation=True,
                action_key=f'{idem_key}:undock',
                task_id=task_id,
            )
            status, _ = await self._refresh_pilot_state(sess, pilot, task_id)
        return status

    async def _skill_survey_site(
        self, sess: PilotSession, pilot: str, args: dict[str, Any], idem_key: str, task_id: str
    ) -> dict[str, Any]:
        target_poi = str(args.get('poi') or config()['home']['belt_poi'])
        if args.get('travel', False):
            await self._ensure_at_poi(sess, pilot, target_poi, want_docked=False, idem_key=idem_key, task_id=task_id)
        else:
            await self._refresh_pilot_state(sess, pilot, task_id)
        poi_res = await sess.call('spacemolt', {'action': 'get_poi'}, mutation=False, task_id=task_id)
        poi_data = parse_poi(poi_res['raw'])
        self.store.observe(pilot, 'poi', poi_data)
        return {'ok': True, 'skill': 'survey_site', 'pilot': pilot, 'poi': poi_data}

    async def _skill_mine_batch(
        self, sess: PilotSession, pilot: str, args: dict[str, Any], idem_key: str, task_id: str
    ) -> dict[str, Any]:
        target_poi = str(args.get('poi') or config()['home']['belt_poi'])
        max_ticks = max(1, int(args.get('max_ticks', 2) or 2))
        target_ore = max(1, int(args.get('target_ore', max_ticks) or max_ticks))

        await self._ensure_at_poi(sess, pilot, target_poi, want_docked=False, idem_key=idem_key, task_id=task_id)
        cg_before = await sess.call('spacemolt', {'action': 'get_cargo'}, mutation=False, task_id=task_id)
        self.store.observe(pilot, 'cargo', parse_cargo(cg_before['raw']))

        mined = 0
        depleted_count = 0
        for tick_idx in range(max_ticks):
            if mined >= target_ore:
                break
            try:
                res = await sess.call(
                    'spacemolt',
                    {'action': 'mine'},
                    mutation=True,
                    action_key=f'{idem_key}:mine:{tick_idx}',
                    task_id=task_id,
                )
                if 'Mined' in (res.get('text') or '') or res.get('ok'):
                    mined += 1
            except McpError as exc:
                if exc.code == 'depleted':
                    depleted_count += 1
                    continue
                if exc.code == 'cargo_full':
                    break
                raise

        cg_after = await sess.call('spacemolt', {'action': 'get_cargo'}, mutation=False, task_id=task_id)
        cargo = parse_cargo(cg_after['raw'])
        self.store.observe(pilot, 'cargo', cargo)
        await self._refresh_pilot_state(sess, pilot, task_id)
        return {
            'ok': True,
            'skill': 'mine_batch',
            'pilot': pilot,
            'poi': target_poi,
            'mined': mined,
            'depleted_ticks': depleted_count,
            'cargo': cargo,
        }

    async def _skill_scan_market(
        self, sess: PilotSession, pilot: str, args: dict[str, Any], idem_key: str, task_id: str
    ) -> dict[str, Any]:
        await self._refresh_pilot_state(sess, pilot, task_id)
        if not sess.tools:
            await sess.discover_tools()
        tool = 'spacemolt_market' if 'spacemolt_market' in sess.tools else 'spacemolt'
        m_args: dict[str, Any] = {'action': 'view_market'}
        if args.get('category'):
            m_args['category'] = str(args['category'])
        if args.get('item_id'):
            m_args['item_id'] = str(args['item_id'])
        res = await sess.call(tool, m_args, mutation=False, task_id=task_id)
        rows = parse_market(res['raw'])
        self.store.observe(pilot, 'market', rows)
        candidates = [
            r for r in rows
            if r.get('ask') is not None and r.get('bid') is not None and int(r.get('ask_qty', 0)) > 0 and int(r.get('bid_qty', 0)) > 0
        ]
        candidates.sort(key=lambda r: (int(r['ask']) - int(r['bid']), int(r['ask'])))
        return {
            'ok': True,
            'skill': 'scan_market',
            'pilot': pilot,
            'items': rows,
            'best_candidate': candidates[0] if candidates else None,
        }

    async def _skill_accept_missions(
        self, sess: PilotSession, pilot: str, args: dict[str, Any], idem_key: str, task_id: str
    ) -> dict[str, Any]:
        station_poi = config()['home']['station_poi']
        await self._ensure_at_poi(sess, pilot, station_poi, want_docked=True, idem_key=idem_key, task_id=task_id)

        avail_res = await sess.call('spacemolt', {'action': 'get_missions'}, mutation=False, task_id=task_id)
        avail = parse_missions(avail_res['raw'])
        self.store.observe(pilot, 'missions', avail)

        act_res = await sess.call('spacemolt', {'action': 'get_active_missions'}, mutation=False, task_id=task_id)
        active = parse_active_missions(act_res['raw'])
        self.store.observe(pilot, 'active_missions', active)
        active_templates = {m.get('template_id') for m in active}
        completed_templates = {m.get('template_id') for m in self.store.missions(pilot=pilot, status='completed')}

        if args.get('template_ids'):
            wanted = [str(x) for x in args['template_ids']]
        elif args.get('template_id'):
            wanted = [str(args['template_id'])]
        else:
            wanted = ['market_participation_buying', 'market_participation_selling']

        accepted: list[dict[str, Any]] = []
        for tid in wanted:
            if 'smuggl' in tid.lower() or 'contraband' in tid.lower():
                raise ValueError(f'Refusing smuggling mission template: {tid}')
            if tid in active_templates or tid in completed_templates:
                continue
            res = await sess.call(
                'spacemolt',
                {'action': 'accept_mission', 'template_id': tid},
                mutation=True,
                action_key=f'{idem_key}:accept:{tid}',
                task_id=task_id,
            )
            m = _HEX32_RE.search(res.get('text') or '')
            mid = m.group(1).lower() if m else uuid.uuid5(uuid.NAMESPACE_DNS, f'{pilot}:{tid}').hex
            self.store.mission_upsert(
                mid,
                pilot=pilot,
                template_id=tid,
                title=tid,
                status='active',
                accepted_at=time.time(),
                task_id=task_id,
            )
            accepted.append({'mission_id': mid, 'template_id': tid})
        return {'ok': True, 'skill': 'accept_missions', 'pilot': pilot, 'accepted': accepted}

    async def _skill_buy_items(
        self, sess: PilotSession, pilot: str, args: dict[str, Any], idem_key: str, task_id: str
    ) -> dict[str, Any]:
        station_poi = config()['home']['station_poi']
        await self._ensure_at_poi(sess, pilot, station_poi, want_docked=True, idem_key=idem_key, task_id=task_id)
        item_id = str(args.get('item_id') or 'trade_crystal')
        qty = max(1, int(args.get('quantity') or 10))
        res = await sess.call(
            'spacemolt',
            {'action': 'buy', 'item_id': item_id, 'quantity': qty},
            mutation=True,
            action_key=f'{idem_key}:buy:{item_id}:{qty}',
            task_id=task_id,
        )
        await self._refresh_pilot_state(sess, pilot, task_id)
        return {'ok': True, 'skill': 'buy_items', 'pilot': pilot, 'item_id': item_id, 'quantity': qty, 'text': res.get('text')}

    async def _skill_sell_items(
        self, sess: PilotSession, pilot: str, args: dict[str, Any], idem_key: str, task_id: str
    ) -> dict[str, Any]:
        station_poi = config()['home']['station_poi']
        await self._ensure_at_poi(sess, pilot, station_poi, want_docked=True, idem_key=idem_key, task_id=task_id)
        item_id = str(args.get('item_id') or 'trade_crystal')
        qty = max(1, int(args.get('quantity') or 10))
        res = await sess.call(
            'spacemolt',
            {'action': 'sell', 'item_id': item_id, 'quantity': qty},
            mutation=True,
            action_key=f'{idem_key}:sell:{item_id}:{qty}',
            task_id=task_id,
        )
        await self._refresh_pilot_state(sess, pilot, task_id)
        return {'ok': True, 'skill': 'sell_items', 'pilot': pilot, 'item_id': item_id, 'quantity': qty, 'text': res.get('text')}

    async def _skill_complete_missions(
        self, sess: PilotSession, pilot: str, args: dict[str, Any], idem_key: str, task_id: str
    ) -> dict[str, Any]:
        station_poi = config()['home']['station_poi']
        await self._ensure_at_poi(sess, pilot, station_poi, want_docked=True, idem_key=idem_key, task_id=task_id)

        already_done = {
            str(m['mission_id']).lower()
            for m in self.store.missions(pilot=pilot, status='completed')
            if m.get('mission_id')
        }
        act_res = await sess.call('spacemolt', {'action': 'get_active_missions'}, mutation=False, task_id=task_id)
        active = parse_active_missions(act_res['raw'])
        self.store.observe(pilot, 'active_missions', active)

        target_mid = str(args['mission_id']).lower() if args.get('mission_id') else None
        completed_ids: list[str] = []

        for m in active:
            mid = str(m.get('mission_id') or '').lower()
            if not mid or not _HEX32_RE.fullmatch(mid):
                continue
            if target_mid and mid != target_mid:
                continue
            if mid in already_done:
                continue
            if not m.get('completed', False) and not target_mid:
                continue
            try:
                await sess.call(
                    'spacemolt',
                    {'action': 'complete_mission', 'mission_id': mid, 'id': mid},
                    mutation=True,
                    action_key=f'complete_mission:{pilot}:{mid}',
                    task_id=task_id,
                )
                self.store.mission_upsert(
                    mid,
                    pilot=pilot,
                    template_id=m.get('template_id') or '',
                    title=m.get('title') or '',
                    status='completed',
                    completed_at=time.time(),
                    task_id=task_id,
                )
                already_done.add(mid)
                completed_ids.append(mid)
            except McpError as exc:
                if exc.code in ('already_completed', 'mission_not_found'):
                    self.store.mission_upsert(
                        mid,
                        pilot=pilot,
                        template_id=m.get('template_id') or '',
                        title=m.get('title') or '',
                        status='completed',
                        completed_at=time.time(),
                        task_id=task_id,
                    )
                    already_done.add(mid)
                elif exc.code == 'mission_incomplete':
                    continue
                else:
                    raise

        await self._refresh_pilot_state(sess, pilot, task_id)
        return {'ok': True, 'skill': 'complete_missions', 'pilot': pilot, 'completed': completed_ids}


def build_agent_card(role: str, port: int) -> AgentCard:
    if role == 'miner':
        skills = [
            AgentSkill(
                id='survey_site',
                name='Survey Resource Site',
                description='Inspect asteroid belt POI resources via SpaceMolt MCP v2',
                input_modes=['application/json', 'text/plain'],
                output_modes=['application/json', 'text/plain'],
                tags=['mas', 'miner', 'survey'],
                examples=['{"skill": "survey_site", "pilot": "AI26-G2596-PA"}'],
            ),
            AgentSkill(
                id='mine_batch',
                name='Mine Ore Batch',
                description='Undock, travel to home belt, and mine ore batch with depletion recovery',
                input_modes=['application/json', 'text/plain'],
                output_modes=['application/json', 'text/plain'],
                tags=['mas', 'miner', 'mining'],
                examples=['{"skill": "mine_batch", "pilot": "AI26-G2596-PA", "args": {"max_ticks": 2}}'],
            ),
        ]
    else:
        skills = [
            AgentSkill(
                id='scan_market',
                name='Scan Station Market',
                description='Query Grand Exchange order book and rank spread candidates',
                input_modes=['application/json', 'text/plain'],
                output_modes=['application/json', 'text/plain'],
                tags=['mas', 'trader', 'market'],
                examples=['{"skill": "scan_market", "pilot": "AI26-G2596-PB"}'],
            ),
            AgentSkill(
                id='accept_missions',
                name='Accept Station Missions',
                description='Accept non-smuggling trade and mining missions at Grand Exchange',
                input_modes=['application/json', 'text/plain'],
                output_modes=['application/json', 'text/plain'],
                tags=['mas', 'trader', 'missions'],
                examples=['{"skill": "accept_missions", "pilot": "AI26-G2596-PB"}'],
            ),
            AgentSkill(
                id='buy_items',
                name='Buy Exchange Items',
                description='Buy items on Grand Exchange within safety limits',
                input_modes=['application/json', 'text/plain'],
                output_modes=['application/json', 'text/plain'],
                tags=['mas', 'trader', 'buy'],
                examples=['{"skill": "buy_items", "pilot": "AI26-G2596-PB", "args": {"item_id": "trade_crystal", "quantity": 10}}'],
            ),
            AgentSkill(
                id='sell_items',
                name='Sell Exchange Items',
                description='Sell items on Grand Exchange to record verified exchange sale',
                input_modes=['application/json', 'text/plain'],
                output_modes=['application/json', 'text/plain'],
                tags=['mas', 'trader', 'sell'],
                examples=['{"skill": "sell_items", "pilot": "AI26-G2596-PB", "args": {"item_id": "trade_crystal", "quantity": 10}}'],
            ),
            AgentSkill(
                id='complete_missions',
                name='Complete Active Missions',
                description='Turn in completed missions by 32-hex mission_id with deduplication',
                input_modes=['application/json', 'text/plain'],
                output_modes=['application/json', 'text/plain'],
                tags=['mas', 'trader', 'missions'],
                examples=['{"skill": "complete_missions", "pilot": "AI26-G2596-PB"}'],
            ),
        ]

    return AgentCard(
        name=f'SpaceMolt {role.title()} Agent (AI26-G2596)',
        description=f'Autonomous SpaceMolt {role} A2A v1 service backed by SQLite WAL memory and MCP v2',
        version='1.0.0',
        default_input_modes=['application/json', 'text/plain'],
        default_output_modes=['application/json', 'text/plain'],
        capabilities=AgentCapabilities(streaming=False),
        supported_interfaces=[
            AgentInterface(
                protocol_binding='JSONRPC',
                url=f'http://127.0.0.1:{port}',
                protocol_version='1.0',
            )
        ],
        skills=skills,
    )


def create_worker_app(role: str, port: int, mode: str) -> Starlette:
    store = Store(db_path(mode))
    task_store = SqliteTaskStore(store, agent=role)
    executor = SpaceMoltWorker(role=role, mode=mode, store=store, task_store=task_store)
    card = build_agent_card(role, port)
    handler = DefaultRequestHandler(agent_executor=executor, task_store=task_store, agent_card=card)
    routes = [*create_agent_card_routes(card), *create_jsonrpc_routes(handler, '/')]

    @asynccontextmanager
    async def _lifespan(_app: Starlette):
        task = asyncio.create_task(executor.resume_incomplete_tasks())
        try:
            yield
        finally:
            if not task.done():
                task.cancel()

    return Starlette(routes=routes, lifespan=_lifespan)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    cfg = config()
    parser = argparse.ArgumentParser(description='SpaceMolt MAS A2A v1 worker service (miner or trader).')
    parser.add_argument('--role', choices=('miner', 'trader', 'mining', 'trading'), default='miner', help='Worker role')
    parser.add_argument('--port', type=int, default=None, help='Listening TCP port (default: 9101 miner, 9102 trader)')
    parser.add_argument('--mode', choices=('practice', 'graded'), default='practice', help='Pilot/DB mode')
    args = parser.parse_args(argv)
    if args.role == 'mining':
        args.role = 'miner'
    elif args.role == 'trading':
        args.role = 'trader'
    if args.port is None:
        args.port = int(cfg['agents'][args.role]['port'])
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    app = create_worker_app(args.role, args.port, args.mode)
    print(f'A2A {args.role} ({args.mode}) listening at http://127.0.0.1:{args.port}/.well-known/agent-card.json', flush=True)
    uvicorn.run(app, host='127.0.0.1', port=args.port, log_level='warning')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
