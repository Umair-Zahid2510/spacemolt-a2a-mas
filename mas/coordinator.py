"""Autonomous fleet coordinator/planner for SpaceMolt MAS (A2A client + Groq planner + safety validator)."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from a2a.client import A2ACardResolver, ClientConfig, create_client
from a2a.helpers import get_data_parts, new_data_message
from a2a.types import GetTaskRequest, Role, SendMessageConfiguration, SendMessageRequest, TaskState
from groq import Groq

from scripts import budget
from scripts.platform_score import calculate as calculate_score

from .events import EventLog, scrub
from .mcp_gateway import PilotSession
from .parsers import parse_active_missions, parse_cargo, parse_market, parse_player, parse_status
from .settings import LOGS, config, db_path, groq_key, pilots
from .store import Store

ALLOWED_SKILLS = {
    'miner': frozenset({'survey_site', 'mine_batch'}),
    'trader': frozenset({'scan_market', 'accept_missions', 'buy_items', 'sell_items', 'complete_missions'}),
}
ALL_ALLOWED_SKILLS = ALLOWED_SKILLS['miner'] | ALLOWED_SKILLS['trader']


def _canonical_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode('utf-8')
    return hashlib.sha1(raw).hexdigest()[:10]


def validate_task_spec(
    spec: dict[str, Any],
    *,
    mode: str,
    cfg: dict[str, Any],
    current_spent: int = 0,
    current_distance: int = 0,
) -> tuple[bool, str]:
    """Deterministic safety validator enforcing all 9 safety_limits in config.json."""
    if not isinstance(spec, dict):
        return (False, 'Task specification must be a JSON object')

    role = str(spec.get('role') or '').strip().lower()
    skill = str(spec.get('skill') or spec.get('kind') or '').strip()
    pilot = str(spec.get('pilot') or '').strip()
    args = spec.get('args') if isinstance(spec.get('args'), dict) else (
        spec.get('params') if isinstance(spec.get('params'), dict) else {}
    )

    allowed_pilots = pilots(mode)
    if pilot not in allowed_pilots:
        return (False, f'Pilot {pilot!r} not in allowed {mode} pilots {allowed_pilots}')

    limits = cfg.get('safety_limits') or {}
    args_str_low = json.dumps(args, ensure_ascii=False, default=str).lower()

    if not limits.get('allow_combat', False):
        if skill in ('combat', 'attack', 'engage') or args.get('combat') or 'pirate' in args_str_low:
            return (False, 'Combat is forbidden by safety_limits.allow_combat=false')

    if not limits.get('allow_transfers_between_pilots', False):
        if skill in ('transfer', 'send_credits', 'give_items') or args.get('to_pilot') or 'transfer' in skill:
            return (False, 'Pilot transfers are forbidden by safety_limits.allow_transfers_between_pilots=false')

    if not limits.get('allow_smuggling_missions', False):
        if 'smuggl' in args_str_low or 'contraband' in args_str_low:
            return (False, 'Smuggling missions are forbidden by safety_limits.allow_smuggling_missions=false')

    if role not in ALLOWED_SKILLS or skill not in ALLOWED_SKILLS[role]:
        return (False, f'Invalid role/skill pair: {role}.{skill}')

    max_unit_price = int(limits.get('max_unit_buy_price', 40))
    max_single_cost = int(limits.get('max_single_purchase_credits', 300))
    max_spent_total = int(limits.get('max_credits_spent_total', 1200))
    max_dist_total = int(limits.get('max_distance_total_au', 1400))
    min_fuel_reserve = int(limits.get('min_fuel_reserve', 20))
    max_jumps = int(limits.get('max_jumps_per_pilot', 2))

    unit_price = int(args.get('unit_price', 0) or 0)
    qty = int(args.get('quantity', 0) or 0)
    total_cost = int(args.get('total_cost', 0) or (qty * unit_price))
    explicit_spent = int(args.get('credits_spent', 0) or 0)
    jumps = int(args.get('jumps', 0) or 0)
    dist_au = int(args.get('distance_au', 0) or 0)

    if unit_price > max_unit_price:
        return (False, f'unit_price {unit_price} exceeds max_unit_buy_price {max_unit_price}')
    if total_cost > max_single_cost or (qty * unit_price) > max_single_cost:
        return (False, f'purchase cost {max(total_cost, qty * unit_price)} exceeds max_single_purchase_credits {max_single_cost}')
    if explicit_spent > max_spent_total or (current_spent + total_cost) > max_spent_total:
        return (False, f'credits_spent exceeds max_credits_spent_total {max_spent_total}')
    if jumps > max_jumps:
        return (False, f'jumps {jumps} exceeds max_jumps_per_pilot {max_jumps}')
    if dist_au > max_dist_total or (current_distance + dist_au) > max_dist_total:
        return (False, f'distance_au exceeds max_distance_total_au {max_dist_total}')
    if 'fuel_reserve' in args and args['fuel_reserve'] is not None:
        if int(args['fuel_reserve']) < min_fuel_reserve:
            return (False, f'fuel_reserve {args["fuel_reserve"]} below min_fuel_reserve {min_fuel_reserve}')

    return (True, 'ok')


def build_rule_fallback_plan(mode: str, obs_summary: dict[str, Any], cfg: dict[str, Any], cycle: int = 0) -> dict[str, Any]:
    """Deterministic rule-based fallback plan when Groq is unavailable, fails, or exceeds budget."""
    p_list = pilots(mode)
    miner_pilot = p_list[0]
    trader_pilot = p_list[min(1, len(p_list) - 1)]
    home_belt = cfg['home']['belt_poi']

    tasks: list[dict[str, Any]] = [
        {
            'role': 'miner',
            'skill': 'mine_batch',
            'pilot': miner_pilot,
            'args': {'poi': home_belt, 'max_ticks': 2, 'cycle': cycle},
            'rationale': 'Rule fallback: mine ore at home asteroid belt with minimal travel',
        },
        {
            'role': 'trader',
            'skill': 'scan_market',
            'pilot': trader_pilot,
            'args': {'category': 'ore', 'cycle': cycle},
            'rationale': 'Rule fallback: inspect Grand Exchange order book within safety limits',
        },
    ]
    return {
        'rationale': f'Deterministic rule fallback plan for cycle {cycle} in {mode} mode',
        'tasks': tasks,
    }


class Coordinator:
    def __init__(self, mode: str, *, max_cycles: int = 1, budget_db: str | Path | None = None):
        self.mode = mode
        self.max_cycles = max(1, int(max_cycles))
        self.cfg = config()
        self.store = Store(db_path(mode))
        self.events = EventLog('coordinator', mode, store=self.store)
        self.budget_db = str(budget_db or (LOGS / mode / 'budget.sqlite3'))
        self._sessions: dict[str, PilotSession] = {}

    def _session(self, pilot: str) -> PilotSession:
        if pilot not in self._sessions:
            self._sessions[pilot] = PilotSession(
                pilot,
                self.store,
                self.events,
                agent='coordinator',
                retry_delay=0.25,
            )
        return self._sessions[pilot]

    async def collect_fresh_observations(self) -> dict[str, Any]:
        """Always ensure observations are fresh (< observation_max_age_seconds, default 90s)."""
        max_age = float(self.cfg.get('observation_max_age_seconds', 90))
        now = time.time()
        pilots_obs: dict[str, Any] = {}
        combined = {
            'earned': 0,
            'spent': 0,
            'ore': 0,
            'trades': 0,
            'exchange_sales': 0,
            'distance': 0,
            'systems': 0,
        }

        for p in pilots(self.mode):
            sess = self._session(p)
            await sess.reconcile_unresolved()

            st_obs = self.store.latest_obs(p, 'status')
            pl_obs = self.store.latest_obs(p, 'player')

            need_status = st_obs is None or (now - float(st_obs[1])) >= max_age or True
            need_player = pl_obs is None or (now - float(pl_obs[1])) >= max_age or True

            status_data: dict[str, Any] = st_obs[0] if (st_obs and isinstance(st_obs[0], dict)) else {}
            player_data: dict[str, Any] = pl_obs[0] if (pl_obs and isinstance(pl_obs[0], dict)) else {}

            if need_status:
                try:
                    st_res = await sess.call('spacemolt', {'action': 'get_status'}, mutation=False)
                    status_data = parse_status(st_res['raw'])
                    self.store.observe(p, 'status', status_data)
                except Exception as exc:
                    self.events.emit('coordinator.obs_warn', msg=f'Status query warning on {p}: {scrub(str(exc))}', pilot=p)

            if need_player:
                try:
                    pl_res = await sess.call('spacemolt', {'action': 'get_player'}, mutation=False)
                    player_data = parse_player(pl_res['raw'], structured=pl_res.get('structured'))
                    self.store.observe(p, 'player', player_data)
                except Exception as exc:
                    self.events.emit('coordinator.obs_warn', msg=f'Player query warning on {p}: {scrub(str(exc))}', pilot=p)

            stats = player_data.get('stats') if isinstance(player_data.get('stats'), dict) else player_data
            combined['earned'] += int(stats.get('earned', stats.get('credits_earned', 0)) or 0)
            combined['spent'] += int(stats.get('spent', stats.get('credits_spent', 0)) or 0)
            combined['ore'] += int(stats.get('ore', stats.get('ore_mined', 0)) or 0)
            combined['trades'] += int(stats.get('trades', stats.get('trades_completed', 0)) or 0)
            combined['exchange_sales'] += int(stats.get('exchange_sales', stats.get('exchange_items_sold', 0)) or 0)
            combined['distance'] += int(stats.get('distance', stats.get('distance_traveled', 0)) or 0)
            # Public profile systems explored = API systems_explored + 1 per pilot
            combined['systems'] += int(stats.get('systems', stats.get('systems_explored', 0)) or 0) + 1

            pilots_obs[p] = {'status': status_data, 'player': player_data}

        score = calculate_score(combined)
        summary = {'mode': self.mode, 'pilots': pilots_obs, 'combined_stats': combined, 'score': score}
        self.events.emit(
            'coordinator.observe',
            msg=f'Fresh observation score={score["competition_marks_out_of_25"]}/25 earned={combined["earned"]} ore={combined["ore"]}',
            combined_stats=combined,
            score=score['competition_marks_out_of_25'],
        )
        return summary

    def _plan_with_llm_or_fallback(self, obs_summary: dict[str, Any], cycle: int) -> tuple[str, dict[str, Any], str]:
        """Attempt Groq LLM planning with budget ledger; validate tasks; fall back to deterministic rules if needed."""
        model = str(self.cfg.get('llm_model') or 'openai/gpt-oss-20b')
        max_out_tokens = int((self.cfg.get('llm_budget') or {}).get('planner_max_completion_tokens', 900))
        api_key = groq_key()
        base_url = os.environ.get('GROQ_BASE_URL')

        combined = obs_summary.get('combined_stats') or {}
        cur_spent = int(combined.get('spent', 0) or 0)
        cur_dist = int(combined.get('distance', 0) or 0)

        if api_key:
            reservation_id: int | None = None
            try:
                reservation_id = budget.reserve(model, db_path=self.budget_db)
            except RuntimeError as b_exc:
                self.events.emit('planner.budget_blocked', msg=str(b_exc))
                reservation_id = None

            if reservation_id is not None:
                try:
                    client_kwargs: dict[str, Any] = {'api_key': api_key, 'max_retries': 0}
                    if base_url:
                        client_kwargs['base_url'] = base_url
                    client = Groq(**client_kwargs)
                    sys_prompt = (
                        'You are the SpaceMolt MAS fleet coordinator. Return ONLY compact JSON with keys '
                        '"rationale" (string) and "tasks" (array of objects with keys role, skill, pilot, args, rationale). '
                        f'Allowed pilots: {pilots(self.mode)}. Allowed miner skills: survey_site, mine_batch. '
                        'Allowed trader skills: scan_market, accept_missions, buy_items, sell_items, complete_missions. '
                        'Respect all safety limits: no combat, no pilot transfers, no smuggling, unit_price<=40, total_cost<=300.'
                    )
                    user_prompt = json.dumps(
                        {'cycle': cycle, 'targets': self.cfg.get('targets'), 'observation': obs_summary},
                        ensure_ascii=False,
                        default=str,
                    )
                    create_kwargs: dict[str, Any] = {
                        'model': model,
                        'temperature': 0.2,
                        'max_completion_tokens': max_out_tokens,
                        'messages': [
                            {'role': 'system', 'content': sys_prompt},
                            {'role': 'user', 'content': user_prompt},
                        ],
                    }
                    if 'gpt-oss' in model:
                        create_kwargs['reasoning_effort'] = 'low'
                    resp = client.chat.completions.create(**create_kwargs)
                    usage = getattr(resp, 'usage', None)
                    t_in = int(getattr(usage, 'prompt_tokens', 0) or 0)
                    t_out = int(getattr(usage, 'completion_tokens', 0) or 0)
                    budget.complete(reservation_id, t_in, t_out, ok=True, db_path=self.budget_db)

                    raw_content = (resp.choices[0].message.content or '').strip()
                    m_json = re.search(r'\{[\s\S]*\}', raw_content)
                    if m_json:
                        raw_content = m_json.group(0)
                    parsed_plan = json.loads(raw_content)
                    if not isinstance(parsed_plan, dict) or not isinstance(parsed_plan.get('tasks'), list):
                        raise ValueError('LLM response missing tasks array')

                    valid_tasks: list[dict[str, Any]] = []
                    rejected_notes: list[str] = []
                    for t_spec in parsed_plan['tasks']:
                        ok, reason = validate_task_spec(
                            t_spec,
                            mode=self.mode,
                            cfg=self.cfg,
                            current_spent=cur_spent,
                            current_distance=cur_dist,
                        )
                        if ok:
                            valid_tasks.append(t_spec)
                        else:
                            rejected_notes.append(reason)

                    llm_plan_id = f'plan-llm-{cycle}-{uuid.uuid4().hex[:8]}'
                    if rejected_notes or not valid_tasks:
                        self.store.plan_save(
                            llm_plan_id,
                            created_at=time.time(),
                            source='llm_groq',
                            model=model,
                            tokens_in=t_in,
                            tokens_out=t_out,
                            observation=obs_summary,
                            plan=parsed_plan,
                            accepted=0,
                            notes='; '.join(rejected_notes) or 'No valid tasks in LLM plan',
                        )
                        self.events.emit(
                            'planner.plan_rejected',
                            msg=f'Rejected unsafe/empty LLM plan ({len(rejected_notes)} violations)',
                            plan_id=llm_plan_id,
                            violations=rejected_notes,
                        )
                        if valid_tasks:
                            safe_plan = {'rationale': parsed_plan.get('rationale', ''), 'tasks': valid_tasks}
                            safe_id = f'plan-validated-{cycle}-{uuid.uuid4().hex[:8]}'
                            self.store.plan_save(
                                safe_id,
                                created_at=time.time(),
                                source='llm_validated',
                                model=model,
                                tokens_in=0,
                                tokens_out=0,
                                observation=obs_summary,
                                plan=safe_plan,
                                accepted=1,
                                notes='Filtered to validated safe tasks',
                            )
                            return (safe_id, safe_plan, 'llm_validated')
                    else:
                        self.store.plan_save(
                            llm_plan_id,
                            created_at=time.time(),
                            source='llm_groq',
                            model=model,
                            tokens_in=t_in,
                            tokens_out=t_out,
                            observation=obs_summary,
                            plan=parsed_plan,
                            accepted=1,
                            notes='All tasks passed deterministic safety validator',
                        )
                        self.events.emit(
                            'planner.llm_plan',
                            msg=f'Accepted LLM plan {llm_plan_id} ({len(valid_tasks)} tasks)',
                            plan_id=llm_plan_id,
                            tokens_in=t_in,
                            tokens_out=t_out,
                        )
                        return (llm_plan_id, parsed_plan, 'llm_groq')
                except Exception as exc:
                    budget.complete(reservation_id, 0, 0, ok=False, db_path=self.budget_db)
                    self.events.emit(
                        'planner.llm_error',
                        msg=f'Groq planner error, switching to rule fallback: {scrub(str(exc))}',
                    )

        fallback_plan = build_rule_fallback_plan(self.mode, obs_summary, self.cfg, cycle=cycle)
        fb_id = f'plan-fallback-{cycle}-{uuid.uuid4().hex[:8]}'
        self.store.plan_save(
            fb_id,
            created_at=time.time(),
            source='rule_fallback',
            model='deterministic_rules',
            tokens_in=0,
            tokens_out=0,
            observation=obs_summary,
            plan=fallback_plan,
            accepted=1,
            notes='Rule-based fallback plan',
        )
        self.events.emit('planner.fallback', msg=f'Created rule fallback plan {fb_id}', plan_id=fb_id)
        return (fb_id, fallback_plan, 'rule_fallback')

    async def _dispatch_task_to_worker(self, task_row: dict[str, Any]) -> None:
        task_id = str(task_row['task_id'])
        role = str(task_row['role'])
        skill = str(task_row['kind'])
        pilot = str(task_row['pilot'])
        params = dict(task_row.get('params') or {})
        idem_key = str(task_row['idem_key'])

        port = int(self.cfg['agents'][role]['port'])
        base_url = f'http://127.0.0.1:{port}'
        payload = {
            'skill': skill,
            'pilot': pilot,
            'args': params,
            'idem_key': idem_key,
            'task_id': task_id,
        }

        try:
            async with httpx.AsyncClient(timeout=10.0) as http:
                card = await A2ACardResolver(httpx_client=http, base_url=base_url).get_agent_card()
            client = await create_client(agent=card, client_config=ClientConfig(streaming=False))
            try:
                msg = new_data_message(payload, role=Role.ROLE_USER)
                req = SendMessageRequest(
                    message=msg,
                    configuration=SendMessageConfiguration(return_immediately=True),
                )
                a2a_task = None
                async for resp in client.send_message(req):
                    if resp.HasField('task'):
                        a2a_task = resp.task

                if a2a_task is None:
                    raise RuntimeError('Worker returned no A2A task object')

                self.store.task_update(
                    task_id,
                    status='dispatched',
                    a2a_task_id=a2a_task.id,
                    attempts=int(task_row.get('attempts', 0) or 0) + 1,
                )
                self.events.emit(
                    'a2a.dispatched',
                    task_id=task_id,
                    a2a_task_id=a2a_task.id,
                    msg=f'Delegated {role}.{skill} ({pilot}) to {base_url}',
                    role=role,
                    skill=skill,
                    pilot=pilot,
                )

                terminal = {
                    TaskState.TASK_STATE_COMPLETED,
                    TaskState.TASK_STATE_FAILED,
                    TaskState.TASK_STATE_CANCELED,
                    TaskState.TASK_STATE_REJECTED,
                }
                deadline = time.monotonic() + 30.0
                current = a2a_task
                while current.status.state not in terminal and time.monotonic() < deadline:
                    await asyncio.sleep(0.15)
                    current = await client.get_task(GetTaskRequest(id=a2a_task.id))

                if current.status.state == TaskState.TASK_STATE_COMPLETED:
                    res_data: Any = {'state': 'TASK_STATE_COMPLETED'}
                    for art in getattr(current, 'artifacts', ()):
                        dp = get_data_parts(getattr(art, 'parts', art))
                        if dp:
                            res_data = dp[0]
                            break
                    self.store.task_update(task_id, status='completed', result=res_data)
                    self.events.emit(
                        'a2a.completed',
                        task_id=task_id,
                        a2a_task_id=a2a_task.id,
                        msg=f'{role}.{skill} completed on {pilot}',
                        result=res_data,
                    )
                else:
                    state_str = TaskState.Name(current.status.state)
                    self.store.task_update(task_id, status='failed', error=f'A2A state {state_str}')
                    self.events.emit(
                        'a2a.failed',
                        task_id=task_id,
                        a2a_task_id=a2a_task.id,
                        msg=f'{role}.{skill} ended in {state_str}',
                    )
            finally:
                await client.close()
        except Exception as exc:
            err_msg = str(scrub(str(exc)))
            self.store.task_update(
                task_id,
                status='failed',
                error=f'worker_unreachable: {err_msg}',
                attempts=int(task_row.get('attempts', 0) or 0) + 1,
            )
            self.events.emit(
                'a2a.worker_unreachable',
                task_id=task_id,
                msg=f'Worker {role} at {base_url} unreachable ({err_msg}); recorded for recovery',
                role=role,
                url=base_url,
            )

    async def run(self) -> int:
        # 1. Resume any open tasks from a previous interrupted coordinator run
        open_before = self.store.open_tasks()
        if open_before:
            self.events.emit('coordinator.resume', msg=f'Resuming {len(open_before)} open tasks from SQLite')
            for t_row in open_before:
                await self._dispatch_task_to_worker(t_row)

        for cycle in range(self.max_cycles):
            obs_summary = await self.collect_fresh_observations()
            plan_id, plan, _source = self._plan_with_llm_or_fallback(obs_summary, cycle=cycle)

            combined = obs_summary.get('combined_stats') or {}
            cur_spent = int(combined.get('spent', 0) or 0)
            cur_dist = int(combined.get('distance', 0) or 0)

            created_rows: list[dict[str, Any]] = []
            for idx, spec in enumerate(plan.get('tasks') or ()):
                ok, reason = validate_task_spec(
                    spec,
                    mode=self.mode,
                    cfg=self.cfg,
                    current_spent=cur_spent,
                    current_distance=cur_dist,
                )
                if not ok:
                    self.events.emit('validator.reject', msg=f'Task rejected: {reason}', spec=spec)
                    continue

                role = str(spec['role']).strip().lower()
                skill = str(spec.get('skill') or spec.get('kind')).strip()
                pilot = str(spec['pilot']).strip()
                args = dict(spec.get('args') or spec.get('params') or {})
                rationale = str(spec.get('rationale') or plan.get('rationale') or '')
                idem_key = str(
                    spec.get('idem_key')
                    or f'{self.mode}:{pilot}:{role}:{skill}:{_canonical_hash(args)}:c{cycle}'
                )
                task_id = f'task-c{cycle}-{idx}-{_canonical_hash(idem_key)}'

                if self.store.task_create(
                    task_id,
                    plan_id=plan_id,
                    kind=skill,
                    role=role,
                    pilot=pilot,
                    params=args,
                    idem_key=idem_key,
                    rationale=rationale,
                ):
                    row = self.store.task(task_id)
                    if row:
                        created_rows.append(row)
                else:
                    existing = self.store.task_by_idem(idem_key)
                    self.events.emit(
                        'coordinator.idem_skip',
                        task_id=existing['task_id'] if existing else None,
                        msg=f'Skipped duplicate task with idem_key={idem_key}',
                    )

            for row in created_rows:
                await self._dispatch_task_to_worker(row)

        self.store.db.close()
        return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='SpaceMolt MAS autonomous coordinator and planner.')
    parser.add_argument('--mode', choices=('practice', 'graded'), default='practice', help='Execution mode')
    parser.add_argument('--max-cycles', type=int, default=1, help='Number of planning/execution cycles')
    parser.add_argument('--budget-db', default=None, help='Path to SQLite LLM budget ledger')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    coord = Coordinator(args.mode, max_cycles=args.max_cycles, budget_db=args.budget_db)
    return asyncio.run(coord.run())


if __name__ == '__main__':
    raise SystemExit(main())

