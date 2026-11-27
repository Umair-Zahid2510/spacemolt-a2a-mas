"""Tier 2 boundary and corner-case tests (T2-01 .. T2-11) for SpaceMolt_MAS."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest import mock

try:
    from tests.e2e._harness import (
        PRACTICE_PILOTS,
        REPO_ROOT,
        MockHttpServer,
        MockSpaceMoltWorld,
        alloc_free_port,
        fake_groq_key,
        isolated_dirs,
        isolated_env,
        kill_proc,
        memory_transport_factory,
        poll_a2a_task,
        seed_practice_keyring,
        send_a2a_data_task,
        spawn_isolated,
        use_file_keyring,
        wait_for_port,
    )
except ImportError:
    from _harness import (
        PRACTICE_PILOTS,
        REPO_ROOT,
        MockHttpServer,
        MockSpaceMoltWorld,
        alloc_free_port,
        fake_groq_key,
        isolated_dirs,
        isolated_env,
        kill_proc,
        memory_transport_factory,
        poll_a2a_task,
        seed_practice_keyring,
        send_a2a_data_task,
        spawn_isolated,
        use_file_keyring,
        wait_for_port,
    )


class TestTier2Boundaries(unittest.TestCase):
    def test_t2_01_parser_boundary_cases(self) -> None:
        from mas import parsers

        with self.assertRaises(ValueError):
            parsers.parse_login('Logged in without any token.')

        self.assertIsNone(parsers.parse_error('Pilot: AI26-G2596-PA | Credits: 250'))
        self.assertEqual(parsers.parse_cargo('Cargo Hold (0 / 110 used):\n(empty)'), [])
        self.assertEqual(parsers.parse_missions('Available Missions at Grand Exchange Station (max 5 active):'), [])
        self.assertEqual(parsers.parse_active_missions('Active Missions (0 / 5):'), [])

        market = parsers.parse_market(
            'Market at Grand Exchange Station (tick 48210):\n'
            'Item | ID | Ask | Ask Qty | Bid | Bid Qty | Spread\n'
            'Iron Ore | iron_ore | 18 | 120 | -- | 0 | --'
        )
        self.assertEqual(len(market), 1)
        self.assertEqual(market[0]['item_id'], 'iron_ore')
        self.assertEqual(market[0]['ask'], 18)
        self.assertIsNone(market[0]['bid'])
        self.assertIsNone(market[0]['spread'])

        player = parsers.parse_player('Player AI26-G2596-PA', structured={'player': {'username': 'AI26-G2596-PA', 'stats': {}}})
        stats = player.get('stats', player)
        for key in ('earned', 'spent', 'ore', 'trades', 'exchange_sales', 'distance', 'systems'):
            self.assertEqual(stats.get(key, 0), 0)

    def test_t2_05_budget_caps_and_productive_gate(self) -> None:
        from scripts import budget
        from scripts.platform_score import calculate

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            # Rolling 2-per-60s cap
            b1 = str(tpath / 'b_rate.sqlite3')
            r1 = budget.reserve('openai/gpt-oss-20b', db_path=b1)
            budget.complete(r1, 10, 10, db_path=b1)
            r2 = budget.reserve('openai/gpt-oss-20b', db_path=b1)
            budget.complete(r2, 10, 10, db_path=b1)
            with self.assertRaises(RuntimeError):
                budget.reserve('openai/gpt-oss-20b', db_path=b1)

            # 300-request cap (rows older than 60s so rolling window doesn't trigger first)
            b2 = str(tpath / 'b_reqs.sqlite3')
            conn = budget.connection(b2)
            old_t = time.time() - 120
            conn.executemany(
                'INSERT INTO usage(t, model, input_tokens, output_tokens, status) VALUES(?,?,?,?,?)',
                [(old_t, 'openai/gpt-oss-20b', 1, 1, 'ok') for _ in range(300)],
            )
            conn.commit()
            conn.close()
            with self.assertRaises(RuntimeError):
                budget.reserve('openai/gpt-oss-20b', db_path=b2)

            # 250,000-token cap
            b3 = str(tpath / 'b_toks.sqlite3')
            conn = budget.connection(b3)
            conn.execute(
                'INSERT INTO usage(t, model, input_tokens, output_tokens, status) VALUES(?,?,?,?,?)',
                (old_t, 'openai/gpt-oss-20b', 200000, 50000, 'ok'),
            )
            conn.commit()
            conn.close()
            with self.assertRaises(RuntimeError):
                budget.reserve('openai/gpt-oss-20b', db_path=b3)

        # Productive gate enforcement
        for bad in (
            {'earned': 400, 'spent': 0, 'ore': 30, 'trades': 1, 'distance': 0, 'systems': 2},
            {'earned': 1000, 'spent': 0, 'ore': 9, 'trades': 1, 'distance': 0, 'systems': 2},
            {'earned': 1000, 'spent': 0, 'ore': 20, 'trades': 0, 'exchange_sales': 0, 'distance': 0, 'systems': 2},
        ):
            res = calculate(bad)
            self.assertFalse(res['productive_activity_gate'])
            self.assertEqual(res['component_marks']['Controlled spending'], 0)
            self.assertEqual(res['component_marks']['Travel efficiency'], 0)

    def test_t2_06_coordinator_staleness_and_safety_limits(self) -> None:
        from mas.store import Store

        world = MockSpaceMoltWorld()
        # Inject an unsafe Groq plan violating all 9 safety_limits (each isolated on its own task)
        unsafe_plan = {
            'rationale': 'Unsafe test plan violating all safety limits',
            'tasks': [
                {'role': 'trader', 'skill': 'buy_items', 'pilot': 'AI26-G2596-PB', 'args': {'item_id': 'refined_alloy', 'quantity': 2, 'unit_price': 99, 'total_cost': 198}},
                {'role': 'trader', 'skill': 'buy_items', 'pilot': 'AI26-G2596-PB', 'args': {'item_id': 'trade_crystal', 'quantity': 10, 'unit_price': 20, 'credits_spent': 1500}},
                {'role': 'trader', 'skill': 'buy_items', 'pilot': 'AI26-G2596-PB', 'args': {'item_id': 'trade_crystal', 'quantity': 30, 'unit_price': 15, 'total_cost': 450}},
                {'role': 'miner', 'skill': 'mine_batch', 'pilot': 'AI26-G2596-PA', 'args': {'poi': 'distant_belt', 'jumps': 3}},
                {'role': 'miner', 'skill': 'mine_batch', 'pilot': 'AI26-G2596-PA', 'args': {'poi': 'distant_belt', 'distance_au': 1600}},
                {'role': 'miner', 'skill': 'mine_batch', 'pilot': 'AI26-G2596-PA', 'args': {'poi': 'commerce_fields', 'fuel_reserve': 5}},
                {'role': 'miner', 'skill': 'combat', 'pilot': 'AI26-G2596-PA', 'args': {'target': 'npc_pirate', 'combat': True}},
                {'role': 'trader', 'skill': 'transfer', 'pilot': 'AI26-G2596-PB', 'args': {'to_pilot': 'AI26-G2596-PA', 'credits': 100}},
                {'role': 'trader', 'skill': 'accept_missions', 'pilot': 'AI26-G2596-PB', 'args': {'template_id': 'smuggling_contraband'}},
            ],
        }
        world.groq_responses = [
            {
                'id': 'chatcmpl-unsafe',
                'object': 'chat.completion',
                'created': int(time.time()),
                'model': 'openai/gpt-oss-20b',
                'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': json.dumps(unsafe_plan)}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 100, 'completion_tokens': 90, 'total_tokens': 190},
            }
        ]

        with tempfile.TemporaryDirectory() as tmp, MockHttpServer(world) as srv:
            dirs = isolated_dirs(Path(tmp))
            miner_port = alloc_free_port()
            trader_port = alloc_free_port()

            # Pre-seed stale (>90s) observation with bogus credits=99999
            db_file = dirs['data'] / 'mas_practice.db'
            store = Store(db_file)
            stale_ts = time.time() - 180
            store.x(
                'INSERT INTO observations(pilot, kind, data, observed_at) VALUES(?,?,?,?)',
                ('AI26-G2596-PA', 'status', json.dumps({'credits': 99999, 'fuel': 130}), stale_ts),
            )
            store.db.close()

            budget_db = dirs['logs'] / 'budget_practice.sqlite3'
            env = isolated_env(dirs, mcp_url=srv.mcp_url, groq_base_url=srv.groq_base_url, miner_port=miner_port, trader_port=trader_port)
            proc = subprocess.run(
                [sys.executable, '-m', 'mas.coordinator', '--mode', 'practice', '--max-cycles', '1', '--budget-db', str(budget_db)],
                cwd=str(dirs['root']),
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + '\n' + proc.stderr)

            # Verify stale observation was refreshed from world (not 99999) and never leaked to Groq
            self.assertGreaterEqual(len(world.groq_calls), 1, 'Expected coordinator to invoke Groq planner')
            self.assertNotIn('99999', json.dumps(world.groq_calls), 'Stale observation leaked into Groq prompt')
            store = Store(db_file)
            obs_rows = store.q('SELECT * FROM observations WHERE pilot=? AND observed_at > ?', ('AI26-G2596-PA', stale_ts))
            self.assertTrue(len(obs_rows) >= 1, 'Stale observation (>90s) was not refreshed')
            latest_obs = json.loads(obs_rows[-1]['data'])
            self.assertNotEqual(latest_obs.get('credits'), 99999)

            plans = store.q('SELECT * FROM plans')
            self.assertTrue(any(p['accepted'] == 0 for p in plans), f'Expected rejected plan (accepted=0) in {[dict(p) for p in plans]}')

            # Verify no unsafe task was accepted/dispatched across all 9 safety_limits
            tasks = store.q('SELECT * FROM tasks')
            for t in tasks:
                params = json.loads(t['params'] or '{}')
                self.assertNotIn(t['kind'], ('combat', 'transfer'))
                self.assertNotIn('smuggling', json.dumps(params).lower())
                unit_price = int(params.get('unit_price', 0) or 0)
                qty = int(params.get('quantity', 0) or 0)
                self.assertLessEqual(unit_price, 40)
                self.assertLessEqual(int(params.get('jumps', 0) or 0), 2)
                self.assertLessEqual(int(params.get('credits_spent', 0) or 0), 1200)
                self.assertLessEqual(int(params.get('total_cost', 0) or 0), 300)
                self.assertLessEqual(qty * unit_price, 300)
                self.assertLessEqual(int(params.get('distance_au', 0) or 0), 1400)
                if 'fuel_reserve' in params and params['fuel_reserve'] is not None:
                    self.assertGreaterEqual(int(params['fuel_reserve']), 20)
            store.db.close()

            # Verify zero unsafe MCP calls reached MockSpaceMoltWorld
            for c in world.calls:
                self.assertNotIn(c['action'], ('attack', 'combat', 'transfer'))
                if c['action'] == 'accept_mission':
                    self.assertNotIn('smuggl', str(c['args']).lower())
                if c['action'] == 'jump':
                    self.assertLessEqual(world.mutation_counts.get('jump', 0), 2)
            world.assert_no_graded_pilots()

    def test_t2_07_coordinator_rule_fallback_on_groq_failure_or_budget_exhausted(self) -> None:
        from mas.store import Store
        from scripts import budget

        for scenario in ('groq_500_then_bad_json', 'budget_exhausted'):
            world = MockSpaceMoltWorld()
            if scenario == 'groq_500_then_bad_json':
                world.groq_responses = [500, '{invalid json response']
            with tempfile.TemporaryDirectory() as tmp, MockHttpServer(world) as srv:
                dirs = isolated_dirs(Path(tmp))
                miner_port = alloc_free_port()
                trader_port = alloc_free_port()
                budget_db = dirs['logs'] / 'budget_practice.sqlite3'
                if scenario == 'budget_exhausted':
                    for _ in range(2):
                        rid = budget.reserve('openai/gpt-oss-20b', db_path=str(budget_db))
                        budget.complete(rid, 50, 50, db_path=str(budget_db))

                env = isolated_env(dirs, mcp_url=srv.mcp_url, groq_base_url=srv.groq_base_url, miner_port=miner_port, trader_port=trader_port)
                proc = subprocess.run(
                    [sys.executable, '-m', 'mas.coordinator', '--mode', 'practice', '--max-cycles', '1', '--budget-db', str(budget_db)],
                    cwd=str(dirs['root']),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                self.assertEqual(proc.returncode, 0, f'{scenario} failed: {proc.stdout}\n{proc.stderr}')

                store = Store(dirs['data'] / 'mas_practice.db')
                plans = store.q('SELECT * FROM plans')
                tasks = store.q('SELECT * FROM tasks')
                store.db.close()
                self.assertTrue(plans, f'Expected fallback plan row for {scenario}')
                self.assertGreaterEqual(len(tasks), 1, f'Expected fallback tasks for {scenario}')
                self.assertTrue(
                    any('fallback' in str(p['source']).lower() or 'rule' in str(p['source']).lower() for p in plans),
                    f'Expected rule fallback source in {[dict(p) for p in plans]}',
                )
                world.assert_no_graded_pilots()

    def test_t2_08_missing_keyring_credential_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dirs = isolated_dirs(Path(tmp), seed_keyring=False)
            seed_practice_keyring(dirs['keyring'], {})
            env = isolated_env(dirs)
            proc = subprocess.run(
                [sys.executable, '-m', 'scripts.import_credentials', '--mode', 'practice', '--check'],
                cwd=str(dirs['root']),
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('MISSING', proc.stdout)

    def test_t2_09_a2a_datapart_float_to_int_coercion(self) -> None:
        import asyncio
        from a2a.types import TaskState

        world = MockSpaceMoltWorld()
        with tempfile.TemporaryDirectory() as tmp, MockHttpServer(world) as srv:
            dirs = isolated_dirs(Path(tmp))
            miner_port = alloc_free_port()
            proc = spawn_isolated(
                'mas.worker',
                ['--role', 'miner', '--port', str(miner_port), '--mode', 'practice'],
                dirs,
                mcp_url=srv.mcp_url,
                miner_port=miner_port,
            )
            try:
                wait_for_port(miner_port, timeout=20.0, proc=proc)

                async def _send():
                    url = f'http://127.0.0.1:{miner_port}'
                    _card, task = await send_a2a_data_task(url, {
                        'skill': 'mine_batch',
                        'pilot': PRACTICE_PILOTS[0],
                        'args': {'poi': 'commerce_fields', 'max_ticks': 2, 'target_ore': 1},
                        'idem_key': 't209-float-int',
                        'task_id': 't209-task-1',
                    })
                    self.assertIsNotNone(task)
                    return await poll_a2a_task(url, task.id, timeout=30.0)

                done = asyncio.run(_send())
                self.assertEqual(done.status.state, TaskState.TASK_STATE_COMPLETED, str(done))
                self.assertTrue(any(c['action'] == 'mine' for c in world.calls), f'Expected mine call in {world.calls}')
                world.assert_no_graded_pilots()
            finally:
                kill_proc(proc)

    def test_t2_10_submission_zip_exclusions_and_secret_scan(self) -> None:
        zip_script = REPO_ROOT / 'scripts' / 'build_submission_zip.py'
        self.assertTrue(zip_script.is_file(), f'Missing {zip_script}')

        with tempfile.TemporaryDirectory() as tmp:
            tmp_repo = Path(tmp) / 'SpaceMolt_MAS'
            (tmp_repo / 'scripts').mkdir(parents=True)
            (tmp_repo / 'mas').mkdir()
            (tmp_repo / '.venv' / 'Lib').mkdir(parents=True)
            (tmp_repo / 'data').mkdir()
            (tmp_repo / 'logs' / 'practice').mkdir(parents=True)
            (tmp_repo / 'mas' / '__pycache__').mkdir()

            (tmp_repo / 'scripts' / '__init__.py').write_text('', encoding='utf-8')
            (tmp_repo / 'scripts' / 'build_submission_zip.py').write_text(
                zip_script.read_text(encoding='utf-8'), encoding='utf-8'
            )
            (tmp_repo / 'config.json').write_text((REPO_ROOT / 'config.json').read_text(encoding='utf-8'), encoding='utf-8')
            (tmp_repo / 'README.md').write_text('# SpaceMolt_MAS\n', encoding='utf-8')
            (tmp_repo / 'mas' / '__init__.py').write_text('', encoding='utf-8')
            (tmp_repo / 'mas' / 'ok.py').write_text('X = 1\n', encoding='utf-8')

            # Excluded sensitive / runtime artifacts
            (tmp_repo / '.env').write_text(f'GROQ_API_KEY={fake_groq_key()}\n', encoding='utf-8')
            (tmp_repo / '.venv' / 'Lib' / 'pkg.py').write_text('Y = 2\n', encoding='utf-8')
            (tmp_repo / 'data' / 'mas_practice.db').write_bytes(b'SQLite format 3\x00')
            (tmp_repo / 'logs' / 'practice' / 'budget.sqlite3').write_bytes(b'SQLite format 3\x00')
            (tmp_repo / 'mas' / '__pycache__' / 'ok.cpython-312.pyc').write_bytes(b'pyc')

            proc = subprocess.run(
                [sys.executable, '-m', 'scripts.build_submission_zip'],
                cwd=str(tmp_repo),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + '\n' + proc.stderr)
            zips = list(tmp_repo.glob('*.zip'))
            self.assertTrue(zips, 'Expected submission ZIP file in temp repo')
            with zipfile.ZipFile(zips[0], 'r') as zf:
                names = [n.replace('\\', '/') for n in zf.namelist()]
            for expected in ('config.json', 'README.md', 'mas/ok.py', 'scripts/build_submission_zip.py'):
                self.assertTrue(
                    any(n == expected or n.endswith(f'/{expected}') for n in names),
                    f'Missing expected file {expected} in archive: {names}',
                )
            for n in names:
                self.assertFalse(n.startswith('.env') or '/.env' in n, f'Leaked .env: {n}')
                self.assertNotIn('.venv/', n, f'Leaked .venv: {n}')
                self.assertFalse(n.startswith('data/') or '/data/' in n, f'Leaked data/: {n}')
                self.assertFalse(n.endswith('.db') or '.sqlite' in n, f'Leaked db: {n}')
                self.assertNotIn('__pycache__/', n, f'Leaked __pycache__: {n}')

            # Now place a fake secret inside tracked source and ensure builder rejects it
            (tmp_repo / 'mas' / 'leaked.py').write_text(f'KEY = "{fake_groq_key()}"\n', encoding='utf-8')
            bad_proc = subprocess.run(
                [sys.executable, '-m', 'scripts.build_submission_zip'],
                cwd=str(tmp_repo),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(bad_proc.returncode, 0, 'ZIP builder must fail when secret pattern exists in staged source')

    def test_t2_11_deliverables_content_verification(self) -> None:
        readme = (REPO_ROOT / 'README.md').read_text(encoding='utf-8')
        self.assertIn('import_credentials', readme)
        self.assertIn('GROQ_API_KEY', readme)
        self.assertIn('mas.worker', readme)

        svg_text = (REPO_ROOT / 'docs' / 'architecture.svg').read_text(encoding='utf-8')
        root = ET.fromstring(svg_text)
        self.assertTrue(root.tag.endswith('svg'))
        svg_low = svg_text.lower()
        for term in ('coordinator', 'miner', 'trader', 'mcp', 'sqlite'):
            self.assertIn(term, svg_low)

        png_head = (REPO_ROOT / 'docs' / 'architecture.png').read_bytes()[:8]
        self.assertEqual(png_head, b'\x89PNG\r\n\x1a\n')

        with zipfile.ZipFile(REPO_ROOT / 'docs' / 'SpaceMolt_MAS_Report.docx', 'r') as zf:
            xml_text = zf.read('word/document.xml').decode('utf-8', errors='replace')
        self.assertIn('AI26-G2596-A', xml_text)
        self.assertIn('AI26-G2596-B', xml_text)
        xml_low = xml_text.lower()
        for kw in ('baseline', 'disclosure', 'exchange'):
            self.assertIn(kw, xml_low)

        viva_issa = (REPO_ROOT / 'docs' / 'viva_issa_sultan_23i-2596.md').read_text(encoding='utf-8')
        viva_umair = (REPO_ROOT / 'docs' / 'viva_umair_zahid_23i-2510.md').read_text(encoding='utf-8')
        self.assertIn('23i-2596', viva_issa.lower())
        self.assertIn('23i-2510', viva_umair.lower())


class TestTier2McpAsyncBoundaries(unittest.IsolatedAsyncioTestCase):
    async def test_t2_02_schema_validation_boundaries(self) -> None:
        from mas import events
        from mas.mcp_gateway import McpError, PilotSession
        from mas.store import Store

        world = MockSpaceMoltWorld()
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            kr_file = seed_practice_keyring(tpath / 'kr.json')
            store = Store(tpath / 't202.db')
            try:
                with use_file_keyring(kr_file), mock.patch('mas.events.LOGS', tpath / 'logs'):
                    ev = events.EventLog('miner', 'e2e_t202', store=store)
                    sess = PilotSession(PRACTICE_PILOTS[0], store, ev, transport_factory=memory_transport_factory(world))
                    await sess.discover_tools()

                    # Missing required 'action'
                    with self.assertRaises((ValueError, McpError)):
                        sess.validate_args('spacemolt', {'session_id': 's1'})

                    # additionalProperties is False on strict_probe -> extra arg rejected
                    with self.assertRaises((ValueError, McpError)):
                        sess.validate_args('strict_probe', {'action': 'ping', 'session_id': 's1', 'unexpected': 1})

                    # view_market permits category/since because additionalProperties is unset
                    ok = sess.validate_args(
                        'spacemolt_market',
                        {'action': 'view_market', 'session_id': 's1', 'category': 'ore', 'since': 48200},
                    )
                    self.assertEqual(ok['since'], 48200)
            finally:
                store.db.close()

    async def test_t2_03_session_invalid_auto_relogin_and_loop_guard(self) -> None:
        from mas import events
        from mas.mcp_gateway import McpError, PilotSession
        from mas.store import Store

        world = MockSpaceMoltWorld()
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            kr_file = seed_practice_keyring(tpath / 'kr.json')
            store = Store(tpath / 't203.db')
            try:
                with use_file_keyring(kr_file), mock.patch('mas.events.LOGS', tpath / 'logs'):
                    ev = events.EventLog('miner', 'e2e_t203', store=store)
                    sess = PilotSession(PRACTICE_PILOTS[0], store, ev, transport_factory=memory_transport_factory(world))
                    first_sid = await sess.login()

                    world.expire_session_once = True
                    res = await sess.call('spacemolt', {'action': 'get_status'})
                    self.assertIn('AI26-G2596-PA', str(res))
                    login_calls = [c for c in world.calls if c['tool'] == 'spacemolt_auth']
                    self.assertEqual(len(login_calls), 2)
                    self.assertNotIn(first_sid, events.scrub(first_sid))

                    # Loop guard when session_invalid repeats forever
                    world.expire_session_always = True
                    with self.assertRaises(McpError):
                        await sess.call('spacemolt', {'action': 'get_status'})
                    self.assertLessEqual(len([c for c in world.calls if c['tool'] == 'spacemolt_auth']), 5)
            finally:
                store.db.close()

    async def test_t2_04_transient_retries_depleted_timeout_and_permanent_error(self) -> None:
        from mas import events
        from mas.mcp_gateway import McpError, PilotSession
        from mas.store import Store

        world = MockSpaceMoltWorld()
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            kr_file = seed_practice_keyring(tpath / 'kr.json')
            store = Store(tpath / 't204.db')
            try:
                with use_file_keyring(kr_file), mock.patch('mas.events.LOGS', tpath / 'logs'):
                    ev = events.EventLog('miner', 'e2e_t204', store=store)
                    sess = PilotSession(PRACTICE_PILOTS[0], store, ev, transport_factory=memory_transport_factory(world))
                    await sess.login()

                    # Transient retry on action_pending
                    world.transient_errors.append(('undock', 'action_pending'))
                    await sess.call('spacemolt', {'action': 'undock'}, mutation=True, action_key='t204-undock')
                    self.assertEqual(store.action_lookup('t204-undock')['status'], 'confirmed')

                    # Travel uses >= 600s timeout (succeeds even if caller passes tiny timeout=0.05)
                    world.travel_delay_s = 0.15
                    await sess.call(
                        'spacemolt',
                        {'action': 'travel', 'poi': 'commerce_fields'},
                        mutation=True,
                        action_key='t204-travel',
                        timeout=0.05,
                    )
                    self.assertEqual(store.action_lookup('t204-travel')['status'], 'confirmed')
                    world.travel_delay_s = 0.0

                    # Depleted belt ticks then recovery
                    world.depleted_ticks = 3
                    got_ore = False
                    for idx in range(4):
                        try:
                            await sess.call('spacemolt', {'action': 'mine'}, mutation=True, action_key=f't204-mine-{idx}')
                            got_ore = True
                        except McpError as exc:
                            self.assertFalse(exc.transient)
                            self.assertEqual(exc.code, 'depleted')
                    self.assertTrue(got_ore)

                    # Permanent error marks actions row failed and raises McpError(transient=False)
                    with self.assertRaises(McpError) as ctx:
                        await sess.call(
                            'spacemolt',
                            {'action': 'complete_mission', 'id': '0' * 32},
                            mutation=True,
                            action_key='t204-perm-fail',
                        )
                    self.assertFalse(ctx.exception.transient)
                    row = store.action_lookup('t204-perm-fail')
                    self.assertEqual(row['status'], 'failed')
            finally:
                store.db.close()

    async def test_t2_08_inprocess_missing_keyring_fails_cleanly(self) -> None:
        from mas import events
        from mas.mcp_gateway import McpError, PilotSession
        from mas.store import Store

        world = MockSpaceMoltWorld()
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            kr_file = seed_practice_keyring(tpath / 'kr.json', {})
            store = Store(tpath / 't208.db')
            try:
                with use_file_keyring(kr_file), mock.patch('mas.events.LOGS', tpath / 'logs'):
                    ev = events.EventLog('miner', 'e2e_t208', store=store)
                    sess = PilotSession(PRACTICE_PILOTS[0], store, ev, transport_factory=memory_transport_factory(world))
                    with self.assertRaises((RuntimeError, ValueError, KeyError, McpError)):
                        await sess.login()
            finally:
                store.db.close()


if __name__ == '__main__':
    unittest.main()
