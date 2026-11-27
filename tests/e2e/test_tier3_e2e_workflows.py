"""Tier 3 cross-feature end-to-end workflow tests (T3-01 .. T3-04) for SpaceMolt_MAS."""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:
    from tests.e2e._harness import (
        PRACTICE_PILOTS,
        MockHttpServer,
        MockSpaceMoltWorld,
        alloc_free_port,
        fake_groq_key,
        fetch_agent_card,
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
        fetch_agent_card,
        isolated_dirs,
        isolated_env,
        kill_proc,
        poll_a2a_task,
        send_a2a_data_task,
        spawn_isolated,
        wait_for_port,
    )


class TestTier3E2EWorkflows(unittest.TestCase):
    def test_t3_01_multiprocess_a2a_workers_and_taskstore(self) -> None:
        from a2a.types import TaskState
        from mas.store import Store

        world = MockSpaceMoltWorld()
        with tempfile.TemporaryDirectory() as tmp, MockHttpServer(world) as srv:
            dirs = isolated_dirs(Path(tmp))
            Store(dirs['data'] / 'mas_practice.db').db.close()
            miner_port = alloc_free_port()
            trader_port = alloc_free_port()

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

                async def _exercise():
                    m_url = f'http://127.0.0.1:{miner_port}'
                    t_url = f'http://127.0.0.1:{trader_port}'
                    m_card = await fetch_agent_card(m_url)
                    t_card = await fetch_agent_card(t_url)
                    self.assertTrue(any(i.protocol_version == '1.0' for i in m_card.supported_interfaces))
                    self.assertTrue(any(i.protocol_version == '1.0' for i in t_card.supported_interfaces))

                    _, m_task = await send_a2a_data_task(m_url, {
                        'skill': 'mine_batch',
                        'pilot': PRACTICE_PILOTS[0],
                        'args': {'poi': 'commerce_fields', 'max_ticks': 1},
                        'idem_key': 't301-miner-1',
                        'task_id': 't301-m1',
                    })
                    _, t_task = await send_a2a_data_task(t_url, {
                        'skill': 'scan_market',
                        'pilot': PRACTICE_PILOTS[1],
                        'args': {'category': 'ore'},
                        'idem_key': 't301-trader-1',
                        'task_id': 't301-t1',
                    })
                    self.assertIsNotNone(m_task)
                    self.assertIsNotNone(t_task)
                    m_done = await poll_a2a_task(m_url, m_task.id, timeout=30.0)
                    t_done = await poll_a2a_task(t_url, t_task.id, timeout=30.0)
                    return m_done, t_done

                m_done, t_done = asyncio.run(_exercise())
                self.assertEqual(m_done.status.state, TaskState.TASK_STATE_COMPLETED, str(m_done))
                self.assertEqual(t_done.status.state, TaskState.TASK_STATE_COMPLETED, str(t_done))

                store = Store(dirs['data'] / 'mas_practice.db')
                a2a_rows = store.q('SELECT * FROM a2a_tasks')
                action_rows = store.q('SELECT * FROM actions')
                store.db.close()
                self.assertGreaterEqual(len(a2a_rows), 2)
                self.assertGreaterEqual(len(action_rows), 1)
                self.assertGreaterEqual(len(world.calls), 2)
                self.assertTrue(any(c['action'] == 'mine' for c in world.calls), f'Missing mine call: {world.calls}')
                self.assertTrue(any(c['action'] == 'view_market' for c in world.calls), f'Missing view_market call: {world.calls}')
                world.assert_no_graded_pilots()
            finally:
                kill_proc(miner)
                kill_proc(trader)

    def test_t3_02_full_coordinator_a2a_mcp_sqlite_e2e(self) -> None:
        from mas.store import Store
        from scripts import budget

        world = MockSpaceMoltWorld()
        with tempfile.TemporaryDirectory() as tmp, MockHttpServer(world) as srv:
            dirs = isolated_dirs(Path(tmp))
            Store(dirs['data'] / 'mas_practice.db').db.close()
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
                        '--mode', 'practice', '--max-cycles', '2',
                        '--budget-db', str(budget_db),
                    ],
                    cwd=str(dirs['root']),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(coord.returncode, 0, coord.stdout + '\n' + coord.stderr)

                store = Store(dirs['data'] / 'mas_practice.db')
                obs = store.q('SELECT * FROM observations')
                plans = store.q('SELECT * FROM plans')
                tasks = store.q('SELECT * FROM tasks')
                a2a_rows = store.q('SELECT * FROM a2a_tasks')
                actions = store.q('SELECT * FROM actions')
                store.db.close()

                self.assertGreaterEqual(len(obs), 2)
                self.assertGreaterEqual(len(plans), 1)
                self.assertGreaterEqual(len(tasks), 1)
                self.assertGreaterEqual(len(a2a_rows), 1)
                self.assertTrue(any(t['status'] == 'completed' for t in tasks), f'No completed tasks: {[dict(t) for t in tasks]}')
                self.assertTrue(
                    any(r['state'] == 'TASK_STATE_COMPLETED' for r in a2a_rows),
                    f'No TASK_STATE_COMPLETED in a2a_tasks: {[dict(r) for r in a2a_rows]}',
                )
                self.assertTrue(any(a['status'] == 'confirmed' for a in actions))

                conn = budget.connection(str(budget_db))
                try:
                    u = budget.usage(conn)
                finally:
                    conn.close()
                self.assertGreaterEqual(u['requests'], 1)
                self.assertLessEqual(u['requests'], 2)
                world.assert_no_graded_pilots()
            finally:
                kill_proc(miner)
                kill_proc(trader)

    def test_t3_03_baseline_runner_e2e(self) -> None:
        world = MockSpaceMoltWorld()
        with tempfile.TemporaryDirectory() as tmp, MockHttpServer(world) as srv:
            dirs = isolated_dirs(Path(tmp))
            out_file = dirs['logs'] / 'baseline_metrics.json'
            env = isolated_env(dirs, mcp_url=srv.mcp_url)
            proc = subprocess.run(
                [
                    sys.executable, '-m', 'mas.baseline',
                    '--mode', 'practice',
                    '--pilot', PRACTICE_PILOTS[0],
                    '--cycles', '2',
                    '--out', str(out_file),
                ],
                cwd=str(dirs['root']),
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + '\n' + proc.stderr)
            self.assertTrue(out_file.is_file(), f'Baseline metrics file missing: {out_file}')
            data = json.loads(out_file.read_text(encoding='utf-8'))
            self.assertIsInstance(data, dict)
            self.assertGreater(len(world.calls), 0)
            world.assert_no_graded_pilots()

    def test_t3_04_secret_redaction_across_generated_artifacts(self) -> None:
        from mas.store import Store

        world = MockSpaceMoltWorld()
        g_key = fake_groq_key()
        with tempfile.TemporaryDirectory() as tmp, MockHttpServer(world) as srv:
            dirs = isolated_dirs(Path(tmp))
            Store(dirs['data'] / 'mas_practice.db').db.close()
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
                        '--mode', 'practice', '--max-cycles', '1',
                        '--budget-db', str(budget_db),
                    ],
                    cwd=str(dirs['root']),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                self.assertEqual(coord.returncode, 0, coord.stdout + '\n' + coord.stderr)
            finally:
                m_out = ''
                t_out = ''
                if miner.poll() is None:
                    miner.kill()
                if trader.poll() is None:
                    trader.kill()
                try:
                    m_out, m_err = miner.communicate(timeout=5)
                    m_out += m_err
                except Exception:
                    pass
                try:
                    t_out, t_err = trader.communicate(timeout=5)
                    t_out += t_err
                except Exception:
                    pass

            surfaces = [coord.stdout, coord.stderr, m_out, t_out]
            events_file = dirs['logs'] / 'practice' / 'events.jsonl'
            if events_file.exists():
                surfaces.append(events_file.read_text(encoding='utf-8'))

            store = Store(dirs['data'] / 'mas_practice.db')
            for tbl in ('events', 'actions', 'plans'):
                surfaces.append(json.dumps([dict(r) for r in store.q(f'SELECT * FROM {tbl}')]))
            store.db.close()

            secrets_to_check = [g_key, 'e2e-pw-pa', 'e2e-pw-pb', *world.sessions.keys()]
            hex64_pat = re.compile(r'\b[0-9a-f]{64}\b')
            for text in surfaces:
                for sec in secrets_to_check:
                    self.assertNotIn(sec, text, f'Secret leaked in artifact surface')
                self.assertIsNone(hex64_pat.search(text), '64-hex secret leaked in artifact surface')


if __name__ == '__main__':
    unittest.main()
