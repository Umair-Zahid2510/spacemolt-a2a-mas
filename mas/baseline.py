"""Single-process deterministic baseline runner for SpaceMolt MAS comparison (0 LLM tokens)."""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any

from .events import EventLog, scrub
from .mcp_gateway import McpError, PilotSession
from .parsers import parse_cargo, parse_player, parse_status
from .settings import LOGS, config, db_path, pilots
from .store import Store


async def run_baseline(mode: str, pilot: str, cycles: int, out_path: Path) -> dict[str, Any]:
    allowed = pilots(mode)
    if pilot not in allowed:
        raise ValueError(f'Pilot {pilot!r} not in allowed {mode} pilots {allowed}')

    cfg = config()
    home_belt = cfg['home']['belt_poi']
    store = Store(db_path(mode))
    events = EventLog('baseline', mode, store=store)
    sess = PilotSession(pilot, store, events, agent='baseline', retry_delay=0.25)

    t0 = time.monotonic()
    mcp_calls = 0
    mcp_errors = 0
    mined_units = 0

    try:
        await sess.reconcile_unresolved()
        pl0_res = await sess.call('spacemolt', {'action': 'get_player'}, mutation=False)
        mcp_calls += 1
        p0 = parse_player(pl0_res['raw'], structured=pl0_res.get('structured'))
        s0 = p0.get('stats') if isinstance(p0.get('stats'), dict) else p0

        for c in range(max(1, int(cycles))):
            st_res = await sess.call('spacemolt', {'action': 'get_status'}, mutation=False)
            mcp_calls += 1
            st = parse_status(st_res['raw'])
            store.observe(pilot, 'status', st)

            if st['docked']:
                await sess.call(
                    'spacemolt',
                    {'action': 'undock'},
                    mutation=True,
                    action_key=f'baseline:{pilot}:c{c}:undock',
                )
                mcp_calls += 1
                st['docked'] = False

            if st['poi'] != home_belt:
                await sess.call(
                    'spacemolt',
                    {'action': 'travel', 'poi': home_belt},
                    mutation=True,
                    action_key=f'baseline:{pilot}:c{c}:travel:{home_belt}',
                )
                mcp_calls += 1
                st['poi'] = home_belt

            try:
                m_res = await sess.call(
                    'spacemolt',
                    {'action': 'mine'},
                    mutation=True,
                    action_key=f'baseline:{pilot}:c{c}:mine',
                )
                mcp_calls += 1
                if 'Mined' in (m_res.get('text') or '') or m_res.get('ok'):
                    mined_units += 1
            except McpError as exc:
                mcp_calls += 1
                mcp_errors += 1
                if exc.code not in ('depleted', 'cargo_full'):
                    raise

        cg_res = await sess.call('spacemolt', {'action': 'get_cargo'}, mutation=False)
        mcp_calls += 1
        cargo = parse_cargo(cg_res['raw'])
        store.observe(pilot, 'cargo', cargo)

        pl1_res = await sess.call('spacemolt', {'action': 'get_player'}, mutation=False)
        mcp_calls += 1
        p1 = parse_player(pl1_res['raw'], structured=pl1_res.get('structured'))
        store.observe(pilot, 'player', p1)
        s1 = p1.get('stats') if isinstance(p1.get('stats'), dict) else p1

        elapsed = max(0.001, time.monotonic() - t0)
        earned_delta = int(s1.get('earned', 0)) - int(s0.get('earned', 0))
        spent_delta = int(s1.get('spent', 0)) - int(s0.get('spent', 0))
        ore_delta = max(mined_units, int(s1.get('ore', 0)) - int(s0.get('ore', 0)))
        dist_delta = int(s1.get('distance', 0)) - int(s0.get('distance', 0))

        metrics = {
            'runner': 'single_agent_deterministic_baseline',
            'mode': mode,
            'pilot': pilot,
            'cycles': int(cycles),
            'elapsed_seconds': round(elapsed, 3),
            'credits_earned': earned_delta,
            'credits_earned_per_hour': round((earned_delta * 3600.0) / elapsed, 2),
            'credits_spent': spent_delta,
            'ore_mined': ore_delta,
            'distance_traveled_au': dist_delta,
            'mcp_calls': mcp_calls,
            'mcp_errors': mcp_errors,
            'llm_requests': 0,
            'llm_tokens': 0,
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(scrub(metrics), indent=2, ensure_ascii=False), encoding='utf-8')
        events.emit('baseline.done', msg=f'Baseline completed {cycles} cycles on {pilot}', metrics=metrics)
        return metrics
    finally:
        store.db.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Single-process deterministic baseline for SpaceMolt MAS.')
    parser.add_argument('--mode', choices=('practice', 'graded'), default='practice', help='Pilot mode')
    parser.add_argument('--pilot', default=None, help='Single pilot username to run')
    parser.add_argument('--cycles', type=int, default=2, help='Number of deterministic mine cycles')
    parser.add_argument('--out', default=None, help='Output JSON file path for baseline metrics')
    args = parser.parse_args(argv)
    if args.pilot is None:
        args.pilot = pilots(args.mode)[0]
    if args.out is None:
        args.out = str(LOGS / args.mode / 'baseline_metrics.json')
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    asyncio.run(run_baseline(args.mode, args.pilot, args.cycles, Path(args.out)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

