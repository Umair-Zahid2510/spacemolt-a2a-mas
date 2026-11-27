"""Tier 1 opaque-box contract tests (T1-01 .. T1-10) for SpaceMolt_MAS."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from tests.e2e._harness import (
        PRACTICE_PILOTS,
        REPO_ROOT,
        MockSpaceMoltWorld,
        fake_groq_key,
        fake_hex64,
        fake_session_id,
        isolated_dirs,
        isolated_env,
        memory_transport_factory,
        seed_practice_keyring,
        use_file_keyring,
    )
except ImportError:
    from _harness import (
        PRACTICE_PILOTS,
        REPO_ROOT,
        MockSpaceMoltWorld,
        fake_groq_key,
        fake_hex64,
        fake_session_id,
        isolated_dirs,
        isolated_env,
        memory_transport_factory,
        seed_practice_keyring,
        use_file_keyring,
    )


class TestTier1Contracts(unittest.TestCase):
    def test_t1_01_requirements_and_verify_local(self) -> None:
        req = (REPO_ROOT / 'requirements.txt').read_text(encoding='utf-8').splitlines()
        pins = [line.strip() for line in req if line.strip() and not line.strip().startswith('#')]
        self.assertIn('mcp==2.3.0', pins)
        self.assertIn('groq==1.7.0', pins)
        self.assertTrue(
            any(p.startswith('a2a-sdk==1.') or p.startswith('a2a-sdk>=1.0') for p in pins),
            f'Missing a2a-sdk 1.x pin in {pins}',
        )
        proc = subprocess.run(
            [sys.executable, '-m', 'scripts.verify_local'],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + '\n' + proc.stderr)
        self.assertIn('[PASS] Parsed', proc.stdout)
        self.assertIn('LOCAL SELF-TEST PASS', proc.stdout)
        self.assertIn('[PASS] Instructor-tested MCP/A2A API corrections present', proc.stdout)

    def test_t1_02_settings_pilot_isolation(self) -> None:
        from mas import settings

        self.assertEqual(settings.pilots('practice'), ['AI26-G2596-PA', 'AI26-G2596-PB'])
        self.assertEqual(settings.pilots('graded'), ['AI26-G2596-A', 'AI26-G2596-B'])
        p_db = settings.db_path('practice')
        g_db = settings.db_path('graded')
        self.assertNotEqual(p_db, g_db)
        self.assertEqual(p_db.name, 'mas_practice.db')
        self.assertEqual(g_db.name, 'mas_graded.db')
        with self.assertRaises(ValueError):
            settings.pilots('invalid_mode')

    def test_t1_03_platform_score_bands(self) -> None:
        from scripts.platform_score import calculate

        zero = calculate({})
        self.assertEqual(zero['competition_marks_out_of_25'], 0)
        self.assertFalse(zero['productive_activity_gate'])

        partial = calculate({
            'earned': 1000, 'spent': 0, 'ore': 10, 'trades': 1,
            'exchange_sales': 0, 'distance': 0, 'systems': 1,
        })
        self.assertTrue(partial['productive_activity_gate'])
        self.assertEqual(partial['component_marks']['Systems explored'], 1.5)
        self.assertEqual(partial['competition_marks_out_of_25'], 17.5)

        full_trade = calculate({
            'earned': 2000, 'spent': 900, 'ore': 30, 'trades': 1,
            'exchange_sales': 0, 'distance': 900, 'systems': 2,
        })
        self.assertEqual(full_trade['competition_marks_out_of_25'], 25)

        full_exch = calculate({
            'earned': 2000, 'spent': 900, 'ore': 30, 'trades': 0,
            'exchange_sales': 1, 'distance': 900, 'systems': 2,
        })
        self.assertTrue(full_exch['productive_activity_gate'])
        self.assertEqual(full_exch['competition_marks_out_of_25'], 25)

    def test_t1_04_budget_and_event_secret_scrubbing(self) -> None:
        from mas import events
        from mas.store import Store
        from scripts import budget

        g_key = fake_groq_key()
        h64 = fake_hex64('b')
        sid = fake_session_id('t104', 7)

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            b_db = str(tpath / 'budget.sqlite3')
            rid = budget.reserve('openai/gpt-oss-20b', db_path=b_db)
            budget.complete(rid, 9, 6, db_path=b_db)
            conn = budget.connection(b_db)
            try:
                u = budget.usage(conn)
            finally:
                conn.close()
            self.assertEqual(u['requests'], 1)
            self.assertEqual(u['tokens'], 15)
            self.assertEqual(u['requests_last_60s'], 1)

            events.register_secret(sid)
            store = Store(tpath / 'mas_t104.db')
            buf = io.StringIO()
            with mock.patch('mas.events.LOGS', tpath / 'logs'):
                log = events.EventLog('test_agent', 'e2e_t104', store=store)
                with contextlib.redirect_stdout(buf):
                    item = log.emit(
                        'secret.test',
                        task_id='t-104',
                        msg=f'key={g_key} sid={sid} hash={h64}',
                        password='super-secret-password',
                        session_id=sid,
                    )
            log_text = (tpath / 'logs' / 'e2e_t104' / 'events.jsonl').read_text(encoding='utf-8')
            stdout_text = buf.getvalue()
            sql_rows = store.q('SELECT * FROM events')
            store.db.close()

            for surface in (json.dumps(item), log_text, stdout_text, json.dumps([dict(r) for r in sql_rows])):
                self.assertNotIn(g_key, surface)
                self.assertNotIn(sid, surface)
                self.assertNotIn(h64, surface)
                self.assertNotIn('super-secret-password', surface)

    def test_t1_05_parsers_all_nine_formats(self) -> None:
        from mas import parsers
        from scripts.platform_score import calculate

        sid = fake_session_id('PA', 1)
        self.assertEqual(
            parsers.parse_login(f'Logged in as AI26-G2596-PA.\nSession ID: {sid}\nWelcome back to Haven!'),
            sid,
        )
        self.assertEqual(
            parsers.parse_error('Error: depleted: Resource deposit at this POI is exhausted.'),
            ('depleted', 'Resource deposit at this POI is exhausted.'),
        )
        status = parsers.parse_status(
            'Pilot: AI26-G2596-PA | Credits: 250\n'
            'Ship: Prospect (prospect) | Hull: 100/100 | Shield: 50/50\n'
            'Fuel: 130/130 | Cargo: 2/110 | Speed: 1\n'
            'Location: Haven (haven) -> Grand Exchange Station (grand_exchange) [DOCKED]\n'
            'In Transit: false'
        )
        self.assertEqual(status['credits'], 250)
        self.assertEqual(status['fuel'], 130)
        self.assertEqual(status['max_fuel'], 130)
        self.assertEqual(status['cargo_used'], 2)
        self.assertEqual(status['cargo_capacity'], 110)
        self.assertEqual(status['system'], 'haven')
        self.assertEqual(status['poi'], 'grand_exchange')
        self.assertTrue(status['docked'])
        self.assertFalse(status['in_transit'])

        cargo = parsers.parse_cargo(
            'Cargo Hold (2 / 110 used):\n'
            '- Iron Ore (iron_ore) x1 (1 vol each)\n'
            '- Carbon Ore (carbon_ore) x1 (1 vol each)'
        )
        self.assertEqual(len(cargo), 2)
        self.assertEqual(cargo[0]['item_id'], 'iron_ore')
        self.assertEqual(cargo[0]['quantity'], 1)

        poi = parsers.parse_poi(
            'POI: Commerce Fields (commerce_fields) | Type: asteroid_belt\n'
            'Resources:\n'
            '- Iron Ore (iron_ore): remaining 0, richness 1.0, supported_power 5\n'
            '- Copper Ore (copper_ore): remaining 3, richness 0.8, supported_power 5'
        )
        self.assertEqual(poi['id'], 'commerce_fields')
        self.assertEqual(poi['type'], 'asteroid_belt')
        self.assertEqual(len(poi['resources']), 2)
        self.assertEqual(poi['resources'][1]['resource_id'], 'copper_ore')
        self.assertEqual(poi['resources'][1]['remaining'], 3)

        missions = parsers.parse_missions(
            'Available Missions at Grand Exchange Station (max 5 active):\n'
            '- [market_participation_selling] Market Participation: Selling (reward: 1000 cr, type: trade) - Sell 10 units\n'
            '- [first_cargo] First Cargo (reward: 1000 cr, type: mining) - Mine 15 copper ore'
        )
        self.assertEqual(len(missions), 2)
        self.assertEqual(missions[0]['id'], 'market_participation_selling')
        self.assertEqual(missions[0]['reward_credits'], 1000)

        mid_1 = '7b3c9e104a2d8f519c6e0a1234567890'
        mid_2 = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'
        active = parsers.parse_active_missions(
            'Active Missions (2 / 5):\n'
            f'- {mid_1} | First Cargo (first_cargo) | Progress: 5/15 copper_ore | Completed: false\n'
            f'- {mid_2} | Market Participation: Selling (market_participation_selling) | Progress: 10/10 sold | Completed: true'
        )
        self.assertEqual(len(active), 2)
        self.assertEqual(active[0]['mission_id'], mid_1)
        self.assertFalse(active[0]['completed'])
        self.assertEqual(active[1]['mission_id'], mid_2)
        self.assertTrue(active[1]['completed'])

        market = parsers.parse_market(
            'Market at Grand Exchange Station (tick 48210):\n'
            'Item | ID | Ask | Ask Qty | Bid | Bid Qty | Spread\n'
            'Iron Ore | iron_ore | 18 | 120 | -- | 0 | --\n'
            'Trade Crystal | trade_crystal | 15 | 40 | 12 | 25 | 3'
        )
        by_id = {row['item_id']: row for row in market}
        self.assertEqual(by_id['trade_crystal']['ask'], 15)
        self.assertEqual(by_id['trade_crystal']['bid'], 12)
        self.assertEqual(by_id['trade_crystal']['spread'], 3)
        self.assertIsNone(by_id['iron_ore']['bid'])

        player = parsers.parse_player(
            'Player AI26-G2596-PA: credits=250',
            structured={
                'player': {
                    'username': 'AI26-G2596-PA',
                    'credits': 250,
                    'stats': {
                        'credits_earned': 1250,
                        'credits_spent': 400,
                        'ore_mined': 18,
                        'trades_completed': 1,
                        'exchange_items_sold': 10,
                        'distance_traveled': 2.0,
                        'systems_explored': 0,
                    },
                }
            },
        )
        stats = player.get('stats', player)
        scored = calculate(stats)
        self.assertTrue(scored['productive_activity_gate'])
        self.assertGreater(scored['competition_marks_out_of_25'], 0)

    def test_t1_08_import_credentials_help_and_check(self) -> None:
        help_proc = subprocess.run(
            [sys.executable, '-m', 'scripts.import_credentials', '--help'],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn('--check', help_proc.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            dirs = isolated_dirs(Path(tmp), seed_keyring=False)
            seed_practice_keyring(dirs['keyring'], {'AI26-G2596-PA': 'e2e-only-pa'})
            env = isolated_env(dirs)

            partial = subprocess.run(
                [sys.executable, '-m', 'scripts.import_credentials', '--mode', 'practice', '--check'],
                cwd=str(dirs['root']),
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(partial.returncode, 1)
            self.assertIn('AI26-G2596-PA: OK', partial.stdout)
            self.assertIn('AI26-G2596-PB: MISSING', partial.stdout)
            self.assertNotIn('e2e-only-pa', partial.stdout)

            seed_practice_keyring(dirs['keyring'])
            full = subprocess.run(
                [sys.executable, '-m', 'scripts.import_credentials', '--mode', 'practice', '--check'],
                cwd=str(dirs['root']),
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(full.returncode, 0, full.stdout + full.stderr)
            self.assertIn('AI26-G2596-PA: OK', full.stdout)
            self.assertIn('AI26-G2596-PB: OK', full.stdout)
            self.assertNotIn('e2e-pw-pa', full.stdout)
            self.assertNotIn('e2e-pw-pb', full.stdout)

    def test_t1_09_cli_contracts_worker_coordinator_baseline(self) -> None:
        from a2a.server.tasks import TaskStore
        from mas import worker as worker_mod

        self.assertTrue(issubclass(worker_mod.SqliteTaskStore, TaskStore))
        cfg = json.loads((REPO_ROOT / 'config.json').read_text(encoding='utf-8'))
        self.assertEqual(cfg['agents']['miner']['port'], 9101)
        self.assertEqual(cfg['agents']['trader']['port'], 9102)

        for mod, expected in (
            ('mas.worker', ['--role', '--port', '--mode']),
            ('mas.coordinator', ['--mode', '--max-cycles', '--budget-db']),
            ('mas.baseline', ['--mode', '--pilot', '--cycles', '--out']),
        ):
            proc = subprocess.run(
                [sys.executable, '-m', mod, '--help'],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, f'{mod} --help failed: {proc.stderr}')
            for flag in expected:
                self.assertIn(flag, proc.stdout, f'{flag} missing from {mod} --help')

    def test_t1_10_deliverables_presence(self) -> None:
        required = [
            REPO_ROOT / 'README.md',
            REPO_ROOT / 'docs' / 'architecture.svg',
            REPO_ROOT / 'docs' / 'architecture.png',
            REPO_ROOT / 'docs' / 'SpaceMolt_MAS_Report.docx',
            REPO_ROOT / 'docs' / 'viva_issa_sultan_23i-2596.md',
            REPO_ROOT / 'docs' / 'viva_umair_zahid_23i-2510.md',
            REPO_ROOT / 'scripts' / 'build_submission_zip.py',
        ]
        for path in required:
            self.assertTrue(path.is_file() and path.stat().st_size > 0, f'Missing deliverable: {path}')


class TestTier1McpAsyncContracts(unittest.IsolatedAsyncioTestCase):
    async def test_t1_06_mcp_gateway_session_and_keyring(self) -> None:
        from mas import events
        from mas.mcp_gateway import PilotSession
        from mas.store import Store

        world = MockSpaceMoltWorld()
        world.expected_passwords = {'AI26-G2596-PA': 'e2e-pw-pa', 'AI26-G2596-PB': 'e2e-pw-pb'}

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            kr_file = seed_practice_keyring(tpath / 'kr.json')
            store = Store(tpath / 't106.db')
            try:
                with use_file_keyring(kr_file), mock.patch('mas.events.LOGS', tpath / 'logs'):
                    ev = events.EventLog('miner', 'e2e_t106', store=store)
                    sess = PilotSession(
                        PRACTICE_PILOTS[0],
                        store,
                        ev,
                        transport_factory=memory_transport_factory(world),
                    )
                    tools = await sess.discover_tools()
                    self.assertIn('spacemolt_auth', tools)
                    self.assertIn('spacemolt', tools)
                    self.assertIn('spacemolt_market', tools)

                    validated = sess.validate_args(
                        'spacemolt_market',
                        {'action': 'view_market', 'session_id': 'placeholder', 'category': 'ore', 'since': 48200},
                    )
                    self.assertEqual(validated['category'], 'ore')

                    sid = await sess.login()
                    self.assertTrue(sid.startswith('sm_sess_'))
                    self.assertNotIn(sid, events.scrub(f'session is {sid}'))
                    login_calls = [c for c in world.calls if c['tool'] == 'spacemolt_auth']
                    self.assertTrue(login_calls)
                    self.assertNotIn('session_id', login_calls[-1]['args'])
                    world.assert_no_graded_pilots()
            finally:
                store.db.close()

    async def test_t1_07_write_ahead_journal_and_store_idempotency(self) -> None:
        from mas import events
        from mas.mcp_gateway import PilotSession
        from mas.store import Store

        world = MockSpaceMoltWorld()
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            kr_file = seed_practice_keyring(tpath / 'kr.json')
            store = Store(tpath / 't107.db')
            try:
                with use_file_keyring(kr_file), mock.patch('mas.events.LOGS', tpath / 'logs'):
                    ev = events.EventLog('miner', 'e2e_t107', store=store)
                    sess = PilotSession(
                        PRACTICE_PILOTS[0],
                        store,
                        ev,
                        transport_factory=memory_transport_factory(world),
                    )
                    await sess.login()
                    await sess.call(
                        'spacemolt',
                        {'action': 'undock'},
                        mutation=True,
                        action_key='act-undock-1',
                        task_id='task-1',
                    )
                    row = store.action_lookup('act-undock-1')
                    self.assertIsNotNone(row)
                    self.assertEqual(row['mutation'], 1)
                    self.assertEqual(row['status'], 'confirmed')

                    dup_res = await sess.call(
                        'spacemolt',
                        {'action': 'undock'},
                        mutation=True,
                        action_key='act-undock-1',
                        task_id='task-1',
                    )
                    self.assertTrue(dup_res.get('ok'))
                    self.assertEqual(world.mutation_counts.get('undock', 0), 1)
                    self.assertEqual(store.action_lookup('act-undock-1')['status'], 'confirmed')

                    self.assertTrue(
                        store.task_create(
                            't-1', plan_id='p-1', kind='mine', role='miner',
                            pilot=PRACTICE_PILOTS[0], params={'n': 1},
                            idem_key='idem-t107', rationale='initial',
                        )
                    )
                    self.assertFalse(
                        store.task_create(
                            't-2', plan_id='p-1', kind='mine', role='miner',
                            pilot=PRACTICE_PILOTS[0], params={'n': 1},
                            idem_key='idem-t107', rationale='duplicate',
                        )
                    )
                    self.assertEqual(store.task_by_idem('idem-t107')['task_id'], 't-1')
                    self.assertEqual(len(store.q('SELECT * FROM tasks WHERE idem_key=?', ('idem-t107',))), 1)
                    mid = '0123456789abcdef0123456789abcdef'
                    store.mission_upsert(mid, pilot=PRACTICE_PILOTS[0], template_id='first_cargo', status='completed')
                    self.assertEqual(len(store.missions(pilot=PRACTICE_PILOTS[0], status='completed')), 1)
                    world.assert_no_graded_pilots()
            finally:
                store.db.close()


if __name__ == '__main__':
    unittest.main()
