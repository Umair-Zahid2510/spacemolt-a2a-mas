"""Tier 4 forced restart recovery and workload tests (T4-01 .. T4-04) for SpaceMolt_MAS."""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

try:
    from tests.e2e._harness import (
        PRACTICE_PILOTS,
        MockHttpServer,
        MockSpaceMoltWorld,
        alloc_free_port,
        fake_groq_key,
        isolated_dirs,
        isolated_env,
        kill_proc,
        poll_a2a_task,
        send_a2a_data_task,
        spawn_isolated,
        wait_for_port,
    )
except ImportError:
    from _harness import (
        PRACTICE_PILOTS,
        MockHttpServer,
        MockSpaceMoltWorld,
        alloc_free_port,
        fake_groq_key,
        isolated_dirs,
        isolated_env,
        kill_proc,
        poll_a2a_task,
        send_a2a_data_task,
        spawn_isolated,
        wait_for_port,
    )


class TestTier4RestartAndWorkload(unittest.TestCase):
    def test_t4_01_forced_worker_kill_mid_mutation_and_reconcile(self) -> None:
        from a2a.types import TaskState
        from mas.store import Store

        world = MockSpaceMoltWorld()
        world.drop_after_mutate = True

        with tempfile.TemporaryDirectory() as tmp, MockHttpServer(world) as srv:
            dirs = isolated_dirs(Path(tmp))
            miner_port = alloc_free_port()
            miner = spawn_isolated(
                'mas.worker',
                ['--role', 'miner', '--port', str(miner_port), '--mode', 'practice'],
                dirs,
                mcp_url=srv.mcp_url,
                miner_port=miner_port,
            )
            restarted = None
            try:
                wait_for_port(miner_port, timeout=20.0, proc=miner)
                miner_url = f'http://127.0.0.1:{miner_port}'
                _, task = asyncio.run(send_a2a_data_task(miner_url, {
                    'skill': 'mine_batch',
                    'pilot': PRACTICE_PILOTS[0],
                    'args': {'poi': 'commerce_fields', 'max_ticks': 1},
                    'idem_key': 't401-mine-1',
                    'task_id': 't401-task-1',
                }))
                self.assertIsNotNone(task)

                self.assertTrue(
                    world.mutate_paused_event.wait(timeout=20.0),
                    'Worker did not reach mid-mutation pause point',
                )
                db_file = dirs['data'] / 'mas_practice.db'
                deadline = time.monotonic() + 5.0
                unresolved = []
                while time.monotonic() < deadline:
                    s = Store(db_file)
                    unresolved = s.unresolved_actions(pilot=PRACTICE_PILOTS[0])
                    s.db.close()
                    if unresolved:
                        break
                    time.sleep(0.05)
                self.assertTrue(unresolved, 'Expected unresolved intent row before worker kill')
                before_counts = dict(world.mutation_counts)
                self.assertTrue(before_counts, 'Expected at least one applied mutation on server')

                # Forced SIGKILL-equivalent termination mid-mutation
                kill_proc(miner)
                world.drop_after_mutate = False
                world.release_mutate_event.set()

                # Restart worker on same DB and same port
                restarted = spawn_isolated(
                    'mas.worker',
                    ['--role', 'miner', '--port', str(miner_port), '--mode', 'practice'],
                    dirs,
                    mcp_url=srv.mcp_url,
                    miner_port=miner_port,
                )
                wait_for_port(miner_port, timeout=20.0, proc=restarted)

                done = asyncio.run(poll_a2a_task(miner_url, task.id, timeout=30.0))
                self.assertEqual(done.status.state, TaskState.TASK_STATE_COMPLETED, str(done))

                s = Store(db_file)
                still_open = s.unresolved_actions(pilot=PRACTICE_PILOTS[0])
                integrity = s.q('PRAGMA integrity_check')[0][0]
                s.db.close()
                self.assertEqual(still_open, [], f'Unresolved actions remained after restart: {still_open}')
                self.assertEqual(integrity, 'ok')

                # First mutation (e.g. undock) must NOT be replayed a second time
                first_mut = next(iter(before_counts))
                self.assertEqual(
                    world.mutation_counts.get(first_mut, 0),
                    before_counts[first_mut],
                    f'Duplicate replay detected for {first_mut}: {world.mutation_counts}',
                )
                world.assert_no_graded_pilots()
            finally:
                world.release_mutate_event.set()
                kill_proc(miner)
                if restarted is not None:
                    kill_proc(restarted)

    def test_t4_02_forced_coordinator_kill_and_idem_resume(self) -> None:
        from mas.store import Store

        world = MockSpaceMoltWorld()
        with tempfile.TemporaryDirectory() as tmp, MockHttpServer(world) as srv:
            dirs = isolated_dirs(Path(tmp))
            miner_port = alloc_free_port()
            trader_port = alloc_free_port()
            budget_db = dirs['logs'] / 'budget_practice.sqlite3'

            miner = spawn_isolated(
                'mas.worker',
                ['--role', 'miner', '--port', str(miner_port), '--mode', 'practice'],
                dirs,
                mcp_url=srv.mcp_url,
                miner_port=miner_port,
                trader_port=trader_port,
            )
            trader = spawn_isolated(
                'mas.worker',
                ['--role', 'trader', '--port', str(trader_port), '--mode', 'practice'],
                dirs,
                mcp_url=srv.mcp_url,
                miner_port=miner_port,
                trader_port=trader_port,
            )
            coord1 = None
            try:
                wait_for_port(miner_port, timeout=20.0, proc=miner)
                wait_for_port(trader_port, timeout=20.0, proc=trader)

                coord1 = spawn_isolated(
                    'mas.coordinator',
                    ['--mode', 'practice', '--max-cycles', '4', '--budget-db', str(budget_db)],
                    dirs,
                    mcp_url=srv.mcp_url,
                    groq_base_url=srv.groq_base_url,
                    miner_port=miner_port,
                    trader_port=trader_port,
                )
                db_file = dirs['data'] / 'mas_practice.db'
                deadline = time.monotonic() + 25.0
                seeded = False
                while time.monotonic() < deadline:
                    if db_file.exists():
                        s = Store(db_file)
                        rows = s.q('SELECT task_id FROM tasks')
                        s.db.close()
                        if rows:
                            seeded = True
                            break
                    if coord1.poll() is not None:
                        break
                    time.sleep(0.1)
                self.assertTrue(seeded, 'Coordinator did not create tasks before kill')
                kill_proc(coord1)

                env = isolated_env(
                    dirs,
                    mcp_url=srv.mcp_url,
                    groq_base_url=srv.groq_base_url,
                    miner_port=miner_port,
                    trader_port=trader_port,
                )
                coord2 = subprocess.run(
                    [
                        sys.executable, '-m', 'mas.coordinator',
                        '--mode', 'practice', '--max-cycles', '2',
                        '--budget-db', str(budget_db),
                    ],
                    cwd=str(dirs['root']),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(coord2.returncode, 0, coord2.stdout + '\n' + coord2.stderr)

                s = Store(db_file)
                dup_idem = s.q('SELECT idem_key, COUNT(*) AS c FROM tasks GROUP BY idem_key HAVING c > 1')
                integrity = s.q('PRAGMA integrity_check')[0][0]
                s.db.close()
                self.assertEqual(dup_idem, [])
                self.assertEqual(integrity, 'ok')
                world.assert_no_graded_pilots()
            finally:
                if coord1 is not None:
                    kill_proc(coord1)
                kill_proc(miner)
                kill_proc(trader)

    def test_t4_03_completed_mission_dedup_across_restart(self) -> None:
        from a2a.types import TaskState
        from mas.store import Store

        world = MockSpaceMoltWorld()
        # Seed a completed 32-hex mission on trader pilot in world + Store
        mid = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'
        world.pilots[PRACTICE_PILOTS[1]].active_missions[mid] = {
            'mission_id': mid,
            'template_id': 'market_participation_selling',
            'title': 'Market Participation: Selling',
            'reward_credits': 1000,
            'progress': '10/10 sold',
            'completed': True,
            'count': 10,
        }

        with tempfile.TemporaryDirectory() as tmp, MockHttpServer(world) as srv:
            dirs = isolated_dirs(Path(tmp))
            trader_port = alloc_free_port()
            trader1 = spawn_isolated(
                'mas.worker',
                ['--role', 'trader', '--port', str(trader_port), '--mode', 'practice'],
                dirs,
                mcp_url=srv.mcp_url,
                trader_port=trader_port,
            )
            trader2 = None
            try:
                wait_for_port(trader_port, timeout=20.0, proc=trader1)
                t_url = f'http://127.0.0.1:{trader_port}'
                _, t1 = asyncio.run(send_a2a_data_task(t_url, {
                    'skill': 'complete_missions',
                    'pilot': PRACTICE_PILOTS[1],
                    'args': {},
                    'idem_key': 't403-complete-1',
                    'task_id': 't403-1',
                }))
                done1 = asyncio.run(poll_a2a_task(t_url, t1.id, timeout=30.0))
                self.assertEqual(done1.status.state, TaskState.TASK_STATE_COMPLETED, str(done1))
                kill_proc(trader1)

                # Restart trader on same DB and invoke complete_missions again
                trader2 = spawn_isolated(
                    'mas.worker',
                    ['--role', 'trader', '--port', str(trader_port), '--mode', 'practice'],
                    dirs,
                    mcp_url=srv.mcp_url,
                    trader_port=trader_port,
                )
                wait_for_port(trader_port, timeout=20.0, proc=trader2)
                _, t2 = asyncio.run(send_a2a_data_task(t_url, {
                    'skill': 'complete_missions',
                    'pilot': PRACTICE_PILOTS[1],
                    'args': {},
                    'idem_key': 't403-complete-2',
                    'task_id': 't403-2',
                }))
                done2 = asyncio.run(poll_a2a_task(t_url, t2.id, timeout=30.0))
                self.assertEqual(done2.status.state, TaskState.TASK_STATE_COMPLETED, str(done2))

                complete_calls = [c for c in world.calls if c['action'] == 'complete_mission']
                self.assertEqual(len(complete_calls), 1, f'Expected single complete_mission call, got {complete_calls}')
                s = Store(dirs['data'] / 'mas_practice.db')
                m_rows = s.missions(pilot=PRACTICE_PILOTS[1], status='completed')
                s.db.close()
                self.assertTrue(any(m['mission_id'] == mid for m in m_rows))
                world.assert_no_graded_pilots()
            finally:
                kill_proc(trader1)
                if trader2 is not None:
                    kill_proc(trader2)

    def test_t4_04_baseline_vs_mas_comparison_and_fault_workload(self) -> None:
        from mas.store import Store
        from scripts import budget

        # Baseline run
        base_world = MockSpaceMoltWorld()
        with tempfile.TemporaryDirectory() as tmp, MockHttpServer(base_world) as srv:
            dirs = isolated_dirs(Path(tmp))
            base_out = dirs['logs'] / 'baseline_metrics.json'
            env = isolated_env(dirs, mcp_url=srv.mcp_url)
            base_proc = subprocess.run(
                [
                    sys.executable, '-m', 'mas.baseline',
                    '--mode', 'practice', '--pilot', PRACTICE_PILOTS[0],
                    '--cycles', '2', '--out', str(base_out),
                ],
                cwd=str(dirs['root']),
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(base_proc.returncode, 0, base_proc.stdout + '\n' + base_proc.stderr)
            baseline_metrics = json.loads(base_out.read_text(encoding='utf-8'))
            self.assertIsInstance(baseline_metrics, dict)
            base_world.assert_no_graded_pilots()

        # Sustained multi-fault MAS workload
        mas_world = MockSpaceMoltWorld()
        mas_world.depleted_ticks = 2
        mas_world.expire_session_once = True
        mas_world.transient_errors.append(('mine', 'action_pending'))

        with tempfile.TemporaryDirectory() as tmp, MockHttpServer(mas_world) as srv:
            dirs = isolated_dirs(Path(tmp))
            miner_port = alloc_free_port()
            trader_port = alloc_free_port()
            budget_db = dirs['logs'] / 'budget_practice.sqlite3'

            miner = spawn_isolated(
                'mas.worker',
                ['--role', 'miner', '--port', str(miner_port), '--mode', 'practice'],
                dirs,
                mcp_url=srv.mcp_url,
                miner_port=miner_port,
                trader_port=trader_port,
            )
            trader = spawn_isolated(
                'mas.worker',
                ['--role', 'trader', '--port', str(trader_port), '--mode', 'practice'],
                dirs,
                mcp_url=srv.mcp_url,
                miner_port=miner_port,
                trader_port=trader_port,
            )
            try:
                wait_for_port(miner_port, timeout=20.0, proc=miner)
                wait_for_port(trader_port, timeout=20.0, proc=trader)

                env = isolated_env(
                    dirs,
                    mcp_url=srv.mcp_url,
                    groq_base_url=srv.groq_base_url,
                    miner_port=miner_port,
                    trader_port=trader_port,
                )
                coord = subprocess.run(
                    [
                        sys.executable, '-m', 'mas.coordinator',
                        '--mode', 'practice', '--max-cycles', '3',
                        '--budget-db', str(budget_db),
                    ],
                    cwd=str(dirs['root']),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                self.assertEqual(coord.returncode, 0, coord.stdout + '\n' + coord.stderr)

                conn = budget.connection(str(budget_db))
                try:
                    u = budget.usage(conn)
                finally:
                    conn.close()
                self.assertLessEqual(u['requests'], 300)
                self.assertLessEqual(u['tokens'], 250000)
                self.assertLessEqual(u['requests_last_60s'], 2)

                events_file = dirs['logs'] / 'practice' / 'events.jsonl'
                if events_file.exists():
                    ev_txt = events_file.read_text(encoding='utf-8')
                    self.assertNotIn(fake_groq_key(), ev_txt)
                    self.assertIsNone(re.search(r'\b[0-9a-f]{64}\b', ev_txt))

                s = Store(dirs['data'] / 'mas_practice.db')
                integrity = s.q('PRAGMA integrity_check')[0][0]
                s.db.close()
                self.assertEqual(integrity, 'ok')
                mas_world.assert_no_graded_pilots()
            finally:
                kill_proc(miner)
                kill_proc(trader)


if __name__ == '__main__':
    unittest.main()
