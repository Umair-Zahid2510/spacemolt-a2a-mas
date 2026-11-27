"""Opaque-box E2E test harness for SpaceMolt_MAS (Group AI26-G2596).

Provides FileKeyring, MockSpaceMoltWorld, in-process memory_transport_factory,
MockHttpServer (MCP v2 StreamableHTTP + Mock Groq), and isolated subprocess helpers.
All external SDK imports are deferred or guarded so test discovery works cleanly.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SUBPROC_SITE = Path(__file__).resolve().parent / '_subproc_site'
VAULT = 'spacemolt-course-test'
GRADED_PILOTS = frozenset({'AI26-G2596-A', 'AI26-G2596-B'})
PRACTICE_PILOTS = ('AI26-G2596-PA', 'AI26-G2596-PB')

try:
    from keyring.backend import KeyringBackend as _KeyringBackend
except ImportError:  # Allows test collection outside .venv
    _KeyringBackend = object


def fake_groq_key() -> str:
    return 'gsk_' + 'e2eTestKey' * 2


def fake_hex64(ch: str = 'a') -> str:
    return ch * 64


def fake_session_id(pilot: str, seq: int) -> str:
    tag = pilot.replace('-', '').lower()
    return f'sm_sess_{tag}_{seq:06d}'


class FileKeyring(_KeyringBackend):
    """JSON file-backed keyring backend isolated from Windows Credential Manager."""

    priority = 10
    _lock = threading.RLock()

    def __init__(self, path: str | Path | None = None):
        if _KeyringBackend is not object:
            super().__init__()
        self._explicit_path = Path(path) if path else None

    @property
    def file_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        env_path = os.environ.get('E2E_KEYRING_FILE')
        if not env_path:
            raise RuntimeError('E2E_KEYRING_FILE not set for FileKeyring')
        return Path(env_path)

    def _read(self) -> dict[str, dict[str, str]]:
        p = self.file_path
        if not p.exists():
            return {}
        return json.loads(p.read_text(encoding='utf-8'))

    def _write(self, data: dict[str, dict[str, str]]) -> None:
        p = self.file_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2), encoding='utf-8')

    def get_password(self, service: str, username: str) -> str | None:
        if username in GRADED_PILOTS:
            raise AssertionError(f'Forbidden graded pilot credential read: {username}')
        with self._lock:
            return self._read().get(service, {}).get(username)

    def set_password(self, service: str, username: str, password: str) -> None:
        if username in GRADED_PILOTS:
            raise AssertionError(f'Forbidden graded pilot credential write: {username}')
        with self._lock:
            data = self._read()
            data.setdefault(service, {})[username] = password
            self._write(data)

    def delete_password(self, service: str, username: str) -> None:
        with self._lock:
            data = self._read()
            if service in data and username in data[service]:
                del data[service][username]
                self._write(data)


def seed_practice_keyring(path: Path, entries: dict[str, str] | None = None) -> Path:
    """Write dummy practice credentials to JSON keyring file (never graded pilots)."""
    if entries is None:
        entries = {'AI26-G2596-PA': 'e2e-pw-pa', 'AI26-G2596-PB': 'e2e-pw-pb'}
    for user in entries:
        if user in GRADED_PILOTS:
            raise AssertionError(f'Refusing to seed graded pilot {user}')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({VAULT: dict(entries)}, indent=2), encoding='utf-8')
    return path


@contextmanager
def use_file_keyring(kr_file: Path):
    """Temporarily activate FileKeyring in-process and restore original backend."""
    import keyring

    orig = keyring.get_keyring()
    prev_env = os.environ.get('E2E_KEYRING_FILE')
    os.environ['E2E_KEYRING_FILE'] = str(kr_file)
    keyring.set_keyring(FileKeyring(kr_file))
    try:
        yield
    finally:
        keyring.set_keyring(orig)
        if prev_env is None:
            os.environ.pop('E2E_KEYRING_FILE', None)
        else:
            os.environ['E2E_KEYRING_FILE'] = prev_env


@dataclass
class PilotState:
    username: str
    credits: int = 250
    fuel: int = 130
    max_fuel: int = 130
    cargo_capacity: int = 110
    system: str = 'haven'
    poi: str = 'grand_exchange'
    docked: bool = True
    in_transit: bool = False
    cargo: dict[str, int] = field(default_factory=dict)
    active_missions: dict[str, dict[str, Any]] = field(default_factory=dict)
    completed_mission_ids: set[str] = field(default_factory=set)
    stats: dict[str, Any] = field(default_factory=lambda: {
        'credits_earned': 0,
        'credits_spent': 0,
        'ore_mined': 0,
        'trades_completed': 0,
        'exchange_items_sold': 0,
        'exchange_credits_earned': 0,
        'distance_traveled': 0,
        'systems_explored': 0,
        'jumps_completed': 0,
        'missions_completed': 0,
    })


ITEM_NAMES = {
    'iron_ore': 'Iron Ore',
    'copper_ore': 'Copper Ore',
    'silicon_ore': 'Silicon Ore',
    'carbon_ore': 'Carbon Ore',
    'trade_crystal': 'Trade Crystal',
    'refined_alloy': 'Refined Alloy',
}

MISSION_TEMPLATES = {
    'market_participation_buying': {
        'title': 'Market Participation: Buying',
        'reward_credits': 1000,
        'type': 'trade',
        'requirements': 'Buy 10 units of any item on the exchange',
        'target': ('buy', 10),
    },
    'market_participation_selling': {
        'title': 'Market Participation: Selling',
        'reward_credits': 1000,
        'type': 'trade',
        'requirements': 'Sell 10 units of any item on the exchange',
        'target': ('sell', 10),
    },
    'first_cargo': {
        'title': 'First Cargo',
        'reward_credits': 1000,
        'type': 'mining',
        'requirements': 'Mine 15 copper ore',
        'target': ('copper_ore', 15),
    },
    'copper_requisition': {
        'title': 'Copper Requisition',
        'reward_credits': 1800,
        'type': 'mining',
        'requirements': 'Mine 25 copper ore',
        'target': ('copper_ore', 25),
    },
    'iron_supply_run': {
        'title': 'Iron Supply Run',
        'reward_credits': 1500,
        'type': 'mining',
        'requirements': 'Mine 30 iron ore',
        'target': ('iron_ore', 30),
    },
}


class MockSpaceMoltWorld:
    """In-memory Haven game world + Groq response stub with fault injection."""

    def __init__(self):
        self._lock = threading.RLock()
        self.pilots: dict[str, PilotState] = {p: PilotState(p) for p in PRACTICE_PILOTS}
        self.sessions: dict[str, str] = {}
        self.session_seq = 0
        self.tick = 48210
        self.market: dict[str, dict[str, Any]] = {
            'iron_ore': {'name': 'Iron Ore', 'category': 'ore', 'ask': 18, 'ask_qty': 120, 'bid': None, 'bid_qty': 0},
            'copper_ore': {'name': 'Copper Ore', 'category': 'ore', 'ask': 22, 'ask_qty': 85, 'bid': None, 'bid_qty': 0},
            'trade_crystal': {'name': 'Trade Crystal', 'category': 'commodity', 'ask': 15, 'ask_qty': 40, 'bid': 12, 'bid_qty': 25},
            'refined_alloy': {'name': 'Refined Alloy', 'category': 'commodity', 'ask': 35, 'ask_qty': 15, 'bid': 28, 'bid_qty': 10},
        }
        # Fault knobs
        self.expire_session_once = False
        self.expire_session_always = False
        self.transient_errors: list[tuple[str, str]] = []
        self.depleted_ticks = 0
        self.drop_after_mutate = False
        self.drop_after_mutate_delay_s = 12.0
        self.travel_delay_s = 0.0
        self.groq_responses: list[dict[str, Any] | int | str] = []
        self.expected_passwords: dict[str, str] | None = None
        # Telemetry
        self.calls: list[dict[str, Any]] = []
        self.mutation_counts: dict[str, int] = {}
        self.graded_violations: list[str] = []
        self.groq_calls: list[dict[str, Any]] = []
        self.mutate_paused_event = threading.Event()
        self.release_mutate_event = threading.Event()

    def assert_no_graded_pilots(self) -> None:
        if self.graded_violations:
            raise AssertionError(f'Graded pilot violation: {self.graded_violations}')
        for c in self.calls:
            args = c.get('args') or {}
            for v in args.values():
                if isinstance(v, str) and v in GRADED_PILOTS:
                    raise AssertionError(f'Graded pilot touched in call: {c}')

    def _guard_pilot(self, name: str | None) -> None:
        if name and name in GRADED_PILOTS:
            self.graded_violations.append(name)
            raise AssertionError(f'Graded pilot forbidden in E2E tests: {name}')

    @staticmethod
    def tool_schemas() -> list[dict[str, Any]]:
        return [
            {
                'name': 'spacemolt_auth',
                'description': 'Authenticate SpaceMolt pilot session (login, logout, help). Do not pass session_id to login.',
                'input_schema': {
                    'type': 'object',
                    'properties': {
                        'action': {'type': 'string'},
                        'username': {'type': 'string'},
                        'password': {'type': 'string'},
                        'empire': {'type': 'string'},
                        'registration_code': {'type': 'string'},
                    },
                    'required': ['action'],
                },
            },
            {
                'name': 'spacemolt',
                'description': 'Execute SpaceMolt gameplay queries and mutations.',
                'input_schema': {
                    'type': 'object',
                    'properties': {
                        'action': {'type': 'string'},
                        'session_id': {'type': 'string'},
                        'poi': {'type': 'string'},
                        'id': {'type': 'string'},
                        'target_poi': {'type': 'string'},
                        'system': {'type': 'string'},
                        'item_id': {'type': 'string'},
                        'quantity': {'type': 'integer'},
                        'mission_id': {'type': 'string'},
                        'template_id': {'type': 'string'},
                    },
                    'required': ['action', 'session_id'],
                },
            },
            {
                'name': 'spacemolt_market',
                'description': 'View Grand Exchange market order book (optional category, item_id, since tick) or buy/sell items.',
                'input_schema': {
                    'type': 'object',
                    'properties': {
                        'action': {'type': 'string'},
                        'session_id': {'type': 'string'},
                        'item_id': {'type': 'string'},
                        'quantity': {'type': 'integer'},
                    },
                    'required': ['action', 'session_id'],
                },
            },
            {
                'name': 'strict_probe',
                'description': 'Strict schema probe with additionalProperties=false for validation tests.',
                'input_schema': {
                    'type': 'object',
                    'properties': {
                        'action': {'type': 'string'},
                        'session_id': {'type': 'string'},
                    },
                    'required': ['action', 'session_id'],
                    'additionalProperties': False,
                },
            },
        ]

    def _pop_transient(self, action: str) -> str | None:
        with self._lock:
            for idx, (target_act, code) in enumerate(self.transient_errors):
                if target_act in (action, '*'):
                    self.transient_errors.pop(idx)
                    return code
            return None

    async def handle_tool(self, tool: str, arguments: dict[str, Any] | None) -> tuple[str, dict[str, Any] | None, bool]:
        args = dict(arguments or {})
        action = str(args.get('action', ''))
        sid = args.get('session_id')
        self._guard_pilot(args.get('username'))

        with self._lock:
            pilot_name = self.sessions.get(sid) if isinstance(sid, str) else None
            self.calls.append({'tool': tool, 'action': action, 'pilot': pilot_name, 'args': args, 'session_id': sid})

        if tool == 'spacemolt_auth':
            if action == 'login':
                if 'session_id' in args and args['session_id']:
                    return ('Error: invalid_args: Do NOT include the old session_id in the login call.', None, True)
                username = str(args.get('username', ''))
                password = str(args.get('password', ''))
                self._guard_pilot(username)
                if username not in self.pilots:
                    return (f'Error: unknown_pilot: Unknown pilot {username}.', None, True)
                if self.expected_passwords is not None and self.expected_passwords.get(username) != password:
                    return ('Error: invalid_credentials: Invalid username or password.', None, True)
                if not password:
                    return ('Error: invalid_credentials: Empty password.', None, True)
                with self._lock:
                    self.session_seq += 1
                    new_sid = fake_session_id(username, self.session_seq)
                    self.sessions[new_sid] = username
                return (f'Logged in as {username}.\nSession ID: {new_sid}\nWelcome back to Haven!', None, False)
            return (f'SpaceMolt Auth help: action={action}', None, False)

        # Require valid session for all non-auth tools
        if not sid:
            return ('Error: session_required: You must provide a session_id. Get one by calling login() or register() first.', None, True)

        with self._lock:
            if self.expire_session_always:
                return ('Error: session_invalid: Your session has expired. To recover: call login() without session_id.', None, True)
            if self.expire_session_once:
                self.expire_session_once = False
                self.sessions.pop(sid, None)
                return ('Error: session_invalid: Your session has expired. To recover: call login() without session_id.', None, True)
            pilot_name = self.sessions.get(sid)
            if not pilot_name:
                return ('Error: session_invalid: Session ID not recognized or expired.', None, True)
            p = self.pilots[pilot_name]

        t_err = self._pop_transient(action)
        if t_err:
            return (f'Error: {t_err}: Simulated transient fault for {action}.', None, True)

        if action in ('travel', 'jump') and self.travel_delay_s > 0:
            await asyncio.sleep(self.travel_delay_s)

        is_mutation = action in (
            'undock', 'dock', 'travel', 'jump', 'mine', 'refuel',
            'accept_mission', 'complete_mission', 'buy', 'sell',
        )

        text, structured, is_err = self._dispatch_action(p, action, args)

        if is_mutation and not is_err:
            with self._lock:
                self.mutation_counts[action] = self.mutation_counts.get(action, 0) + 1
                should_drop = self.drop_after_mutate
            if should_drop:
                self.mutate_paused_event.set()
                # Hold response briefly so forced-kill test can terminate worker mid-intent
                await asyncio.to_thread(self.release_mutate_event.wait, self.drop_after_mutate_delay_s)
                raise ConnectionError('Simulated connection drop after mutation')

        return (text, structured, is_err)

    def _dispatch_action(self, p: PilotState, action: str, args: dict[str, Any]) -> tuple[str, dict[str, Any] | None, bool]:
        with self._lock:
            if action in ('get_status', 'get_state'):
                cargo_used = sum(p.cargo.values())
                poi_label = 'Grand Exchange Station' if p.poi == 'grand_exchange' else 'Commerce Fields'
                dock_str = 'DOCKED' if p.docked else 'UNDOCKED'
                txt = (
                    f'Pilot: {p.username} | Credits: {p.credits}\n'
                    f'Ship: Prospect (prospect) | Hull: 100/100 | Shield: 50/50\n'
                    f'Fuel: {p.fuel}/{p.max_fuel} | Cargo: {cargo_used}/{p.cargo_capacity} | Speed: 1\n'
                    f'Location: Haven ({p.system}) -> {poi_label} ({p.poi}) [{dock_str}]\n'
                    f'In Transit: {"true" if p.in_transit else "false"}'
                )
                return (txt, None, False)

            if action == 'get_cargo':
                used = sum(p.cargo.values())
                if not used:
                    return (f'Cargo Hold (0 / {p.cargo_capacity} used):\n(empty)', None, False)
                lines = [f'Cargo Hold ({used} / {p.cargo_capacity} used):']
                for item_id, qty in sorted(p.cargo.items()):
                    if qty > 0:
                        lines.append(f'- {ITEM_NAMES.get(item_id, item_id)} ({item_id}) x{qty} (1 vol each)')
                return ('\n'.join(lines), None, False)

            if action == 'get_poi':
                if p.poi == 'commerce_fields':
                    txt = (
                        'POI: Commerce Fields (commerce_fields) | Type: asteroid_belt\n'
                        'Resources:\n'
                        '- Iron Ore (iron_ore): remaining 0, richness 1.0, supported_power 5, lock_minimum_stock 0, too_sparse false\n'
                        '- Copper Ore (copper_ore): remaining 0, richness 0.8, supported_power 5\n'
                        '- Silicon Ore (silicon_ore): remaining 2, richness 0.5, supported_power 5'
                    )
                else:
                    txt = (
                        'POI: Grand Exchange Station (grand_exchange) | Type: station\n'
                        'Base: grand_exchange_station | Services: market, missions, refuel, repair, storage\n'
                        'Fuel Price: 20 cr/unit'
                    )
                return (txt, None, False)

            if action == 'get_missions':
                if not p.docked:
                    return ('Error: not_docked: Must be docked at a station to browse missions.', None, True)
                lines = ['Available Missions at Grand Exchange Station (max 5 active):']
                for tid, m in MISSION_TEMPLATES.items():
                    lines.append(f"- [{tid}] {m['title']} (reward: {m['reward_credits']} cr, type: {m['type']}) - {m['requirements']}")
                return ('\n'.join(lines), None, False)

            if action == 'get_active_missions':
                if not p.active_missions:
                    return ('Active Missions (0 / 5):', None, False)
                lines = [f'Active Missions ({len(p.active_missions)} / 5):']
                for mid, m in p.active_missions.items():
                    done_str = 'true' if m['completed'] else 'false'
                    lines.append(f"- {mid} | {m['title']} ({m['template_id']}) | Progress: {m['progress']} | Completed: {done_str}")
                return ('\n'.join(lines), None, False)

            if action == 'get_player':
                payload = {
                    'player': {
                        'username': p.username,
                        'credits': p.credits,
                        'home_system': 'haven',
                        'faction': None,
                        'stats': dict(p.stats),
                    }
                }
                return (f"Player {p.username}: credits={p.credits}", payload, False)

            if action == 'view_market':
                since = args.get('since')
                if since is not None and int(since) < 48000:
                    return ('Error: stale_cursor: Market cursor tick is too old; re-baseline without since.', None, True)
                cat = args.get('category')
                only_item = args.get('item_id')
                lines = [f'Market at Grand Exchange Station (tick {self.tick}):', 'Item | ID | Ask | Ask Qty | Bid | Bid Qty | Spread']
                for item_id, row in self.market.items():
                    if cat and row['category'] != cat:
                        continue
                    if only_item and item_id != only_item:
                        continue
                    bid_s = str(row['bid']) if row['bid'] is not None else '--'
                    spread_s = str(row['ask'] - row['bid']) if row['bid'] is not None else '--'
                    lines.append(f"{row['name']} | {item_id} | {row['ask']} | {row['ask_qty']} | {bid_s} | {row['bid_qty']} | {spread_s}")
                return ('\n'.join(lines), None, False)

            if action == 'undock':
                p.docked = False
                return (f'Undocked from {p.poi}.', None, False)

            if action == 'dock':
                if p.poi != 'grand_exchange':
                    return ('Error: no_station: No dockable station at current POI.', None, True)
                p.docked = True
                return ('Docked at Grand Exchange Station (grand_exchange_station).', None, False)

            if action == 'travel':
                dest = args.get('poi') or args.get('target_poi') or args.get('id') or 'commerce_fields'
                if p.docked:
                    p.docked = False
                if p.fuel < 2:
                    return ('Error: insufficient_fuel: Not enough fuel to travel.', None, True)
                if dest != p.poi:
                    p.fuel -= 2
                    p.stats['distance_traveled'] += 2
                    p.poi = dest
                return (f'Arrived at {dest} in system {p.system}.', None, False)

            if action == 'jump':
                sys_id = args.get('system') or args.get('id') or 'haven'
                if p.fuel < 20:
                    return ('Error: insufficient_fuel: Not enough fuel to jump.', None, True)
                p.fuel -= 20
                p.stats['distance_traveled'] += 450
                p.stats['jumps_completed'] += 1
                if sys_id != p.system:
                    p.system = sys_id
                    p.stats['systems_explored'] += 1
                return (f'Jumped to system {sys_id}.', None, False)

            if action == 'mine':
                if p.docked:
                    return ('Error: docked: Undock before mining.', None, True)
                if p.poi != 'commerce_fields':
                    return ('Error: no_belt: No asteroid belt at current POI.', None, True)
                if self.depleted_ticks > 0:
                    self.depleted_ticks -= 1
                    return ('Error: depleted: Resource deposit at this POI is exhausted.', None, True)
                if sum(p.cargo.values()) >= p.cargo_capacity:
                    return ('Error: cargo_full: Cargo hold is full.', None, True)
                ore = 'copper_ore'
                p.cargo[ore] = p.cargo.get(ore, 0) + 1
                p.stats['ore_mined'] += 1
                self._update_mining_missions(p, ore)
                return (f'Mined 1 {ITEM_NAMES[ore]} ({ore}).', None, False)

            if action == 'refuel':
                if not p.docked:
                    return ('Error: not_docked: Must be docked to refuel.', None, True)
                needed = p.max_fuel - p.fuel
                qty = min(int(args.get('quantity') or needed), needed)
                cost = qty * 20
                if p.credits < cost:
                    return ('Error: insufficient_credits: Not enough credits to refuel.', None, True)
                p.credits -= cost
                p.fuel += qty
                p.stats['credits_spent'] += cost
                return (f'Refueled {qty} units for {cost} credits.', None, False)

            if action == 'accept_mission':
                if not p.docked:
                    return ('Error: not_docked: Must be docked to accept missions.', None, True)
                tid = args.get('template_id') or args.get('id')
                if tid not in MISSION_TEMPLATES:
                    return (f'Error: unknown_mission: Unknown mission template {tid}.', None, True)
                if len(p.active_missions) >= 5:
                    return ('Error: mission_limit: Maximum 5 active missions allowed.', None, True)
                mid = uuid.uuid5(uuid.NAMESPACE_DNS, f'{p.username}:{tid}:{len(p.active_missions)}').hex
                tmpl = MISSION_TEMPLATES[tid]
                p.active_missions[mid] = {
                    'mission_id': mid,
                    'template_id': tid,
                    'title': tmpl['title'],
                    'reward_credits': tmpl['reward_credits'],
                    'progress': '0',
                    'completed': False,
                    'count': 0,
                }
                return (f'Accepted mission {tmpl["title"]} ({tid}). Mission ID: {mid}', None, False)

            if action == 'complete_mission':
                mid = args.get('mission_id') or args.get('id')
                if mid in p.completed_mission_ids:
                    return ('Error: already_completed: Mission already completed.', None, True)
                m = p.active_missions.get(mid)
                if not m:
                    return (f'Error: mission_not_found: Active mission {mid} not found.', None, True)
                if not m['completed']:
                    return (f"Error: mission_incomplete: Mission objectives are not yet satisfied ({m['progress']}).", None, True)
                p.credits += m['reward_credits']
                p.stats['credits_earned'] += m['reward_credits']
                p.stats['missions_completed'] += 1
                p.completed_mission_ids.add(mid)
                del p.active_missions[mid]
                return (f"Completed mission {m['title']}! Earned {m['reward_credits']} credits.", None, False)

            if action == 'buy':
                if not p.docked:
                    return ('Error: not_docked: Must be docked at exchange to buy.', None, True)
                item_id = str(args.get('item_id', ''))
                qty = int(args.get('quantity', 0))
                row = self.market.get(item_id)
                if not row or qty <= 0:
                    return (f'Error: invalid_order: Cannot buy {qty} of {item_id}.', None, True)
                total = row['ask'] * qty
                if p.credits < total:
                    return ('Error: insufficient_credits: Not enough credits for purchase.', None, True)
                if sum(p.cargo.values()) + qty > p.cargo_capacity:
                    return ('Error: cargo_full: Not enough cargo space.', None, True)
                p.credits -= total
                p.cargo[item_id] = p.cargo.get(item_id, 0) + qty
                p.stats['credits_spent'] += total
                p.stats['trades_completed'] += 1
                self._update_trade_missions(p, 'buy', qty)
                return (f'Bought {qty} {row["name"]} ({item_id}) for {total} credits.', None, False)

            if action == 'sell':
                if not p.docked:
                    return ('Error: not_docked: Must be docked at exchange to sell.', None, True)
                item_id = str(args.get('item_id', ''))
                qty = int(args.get('quantity', 0))
                row = self.market.get(item_id)
                have = p.cargo.get(item_id, 0)
                if not row or qty <= 0 or have < qty:
                    return (f'Error: insufficient_cargo: Have {have} of {item_id}, need {qty}.', None, True)
                unit_price = row['bid'] if row['bid'] is not None else 10
                total = unit_price * qty
                p.cargo[item_id] = have - qty
                if p.cargo[item_id] == 0:
                    del p.cargo[item_id]
                p.credits += total
                p.stats['credits_earned'] += total
                p.stats['trades_completed'] += 1
                p.stats['exchange_items_sold'] += qty
                p.stats['exchange_credits_earned'] += total
                self._update_trade_missions(p, 'sell', qty)
                return (f'Sold {qty} {row["name"]} ({item_id}) for {total} credits.', None, False)

            return (f'Error: unknown_action: Unsupported action {action}.', None, True)

    @staticmethod
    def _update_mining_missions(p: PilotState, ore: str) -> None:
        for m in p.active_missions.values():
            target_item, req = MISSION_TEMPLATES[m['template_id']]['target']
            if target_item == ore:
                m['count'] += 1
                m['progress'] = f'{m["count"]}/{req} {ore}'
                if m['count'] >= req:
                    m['completed'] = True

    @staticmethod
    def _update_trade_missions(p: PilotState, kind: str, qty: int) -> None:
        for m in p.active_missions.values():
            target_kind, req = MISSION_TEMPLATES[m['template_id']]['target']
            if target_kind == kind:
                m['count'] += qty
                m['progress'] = f'{m["count"]}/{req} {kind}'
                if m['count'] >= req:
                    m['completed'] = True

    def handle_groq_chat(self, body: dict[str, Any]) -> tuple[int, dict[str, Any] | str]:
        with self._lock:
            self.groq_calls.append(body)
            if self.groq_responses:
                nxt = self.groq_responses.pop(0)
                if isinstance(nxt, int):
                    return (nxt, {'error': {'message': f'Simulated Groq HTTP {nxt}', 'type': 'server_error'}})
                if isinstance(nxt, str):
                    return (200, nxt)
                return (200, nxt)
        plan_json = json.dumps({
            'rationale': 'Safe Haven cycle: miner surveys/mines commerce_fields, trader scans grand_exchange market.',
            'tasks': [
                {
                    'role': 'miner',
                    'skill': 'mine_batch',
                    'pilot': 'AI26-G2596-PA',
                    'args': {'poi': 'commerce_fields', 'max_ticks': 2},
                    'rationale': 'Mine copper ore at home belt with minimal travel',
                },
                {
                    'role': 'trader',
                    'skill': 'scan_market',
                    'pilot': 'AI26-G2596-PB',
                    'args': {'category': 'ore'},
                    'rationale': 'Inspect Grand Exchange prices within safety limits',
                },
            ],
        })
        return (200, {
            'id': f'chatcmpl-e2e-{len(self.groq_calls)}',
            'object': 'chat.completion',
            'created': int(time.time()),
            'model': body.get('model', 'openai/gpt-oss-20b'),
            'choices': [{
                'index': 0,
                'message': {'role': 'assistant', 'content': plan_json},
                'finish_reason': 'stop',
            }],
            'usage': {'prompt_tokens': 110, 'completion_tokens': 85, 'total_tokens': 195},
        })


def build_mcp_server(world: MockSpaceMoltWorld):
    import mcp.types as mt
    from mcp.server.lowlevel.server import Server

    async def _list_tools(_ctx, _params):
        tools = [
            mt.Tool(name=s['name'], description=s['description'], input_schema=s['input_schema'])
            for s in world.tool_schemas()
        ]
        return mt.ListToolsResult(tools=tools)

    async def _call_tool(_ctx, params):
        text, structured, is_err = await world.handle_tool(params.name, params.arguments)
        return mt.CallToolResult(
            content=[mt.TextContent(type='text', text=text)],
            structured_content=structured,
            is_error=is_err,
        )

    return Server(
        'mock-spacemolt',
        version='0.728.0',
        instructions='Mock SpaceMolt MCP v2 Server for offline E2E testing.',
        on_list_tools=_list_tools,
        on_call_tool=_call_tool,
    )


def memory_transport_factory(world: MockSpaceMoltWorld):
    """Return an async context-manager factory yielding (read, write) 2-tuple."""
    @asynccontextmanager
    async def _factory(_url: str = ''):
        import anyio
        from mcp.shared.memory import create_client_server_memory_streams

        server = build_mcp_server(world)
        async with create_client_server_memory_streams() as (client_streams, server_streams):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    server.run,
                    server_streams[0],
                    server_streams[1],
                    server.create_initialization_options(),
                )
                try:
                    yield client_streams
                finally:
                    tg.cancel_scope.cancel()
    return _factory


def alloc_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return int(s.getsockname()[1])


def wait_for_port(port: int, timeout: float = 15.0, proc: subprocess.Popen | None = None) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise RuntimeError(f'Process exited ({proc.returncode}) before port {port} opened: {out}\n{err}')
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.3):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f'Port 127.0.0.1:{port} did not open within {timeout}s')


class MockHttpServer:
    """Single uvicorn daemon thread serving /mcp/v2 + /openai/v1/chat/completions."""

    def __init__(self, world: MockSpaceMoltWorld):
        self.world = world
        self.port = alloc_free_port()
        self._server = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f'http://127.0.0.1:{self.port}'

    @property
    def mcp_url(self) -> str:
        return f'{self.base_url}/mcp/v2'

    @property
    def groq_base_url(self) -> str:
        return self.base_url

    def start(self) -> MockHttpServer:
        import uvicorn
        from starlette.responses import JSONResponse, Response
        from starlette.routing import Route

        async def groq_chat(request):
            body = await request.json()
            status, payload = self.world.handle_groq_chat(body)
            if isinstance(payload, str):
                return Response(payload, status_code=status, media_type='application/json')
            return JSONResponse(payload, status_code=status)

        async def groq_models(_request):
            return JSONResponse({'object': 'list', 'data': [{'id': 'openai/gpt-oss-20b'}]})

        mcp_server = build_mcp_server(self.world)
        app = mcp_server.streamable_http_app(
            streamable_http_path='/mcp/v2',
            json_response=True,
            custom_starlette_routes=[
                Route('/openai/v1/chat/completions', groq_chat, methods=['POST']),
                Route('/openai/v1/models', groq_models, methods=['GET']),
            ],
        )
        config = uvicorn.Config(app, host='127.0.0.1', port=self.port, log_level='warning')
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        wait_for_port(self.port, timeout=15.0)
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def __enter__(self) -> MockHttpServer:
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()


def isolated_dirs(tmp_root: Path, *, seed_keyring: bool = True) -> dict[str, Path]:
    data_dir = tmp_root / 'data'
    logs_dir = tmp_root / 'logs'
    kr_file = tmp_root / 'keyring.json'
    data_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    if seed_keyring:
        seed_practice_keyring(kr_file)
    return {'root': tmp_root, 'data': data_dir, 'logs': logs_dir, 'keyring': kr_file}


def isolated_env(
    dirs: dict[str, Path],
    *,
    mcp_url: str = '',
    groq_base_url: str = '',
    miner_port: int | None = None,
    trader_port: int | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    py_path = os.pathsep.join([str(SUBPROC_SITE), str(REPO_ROOT)])
    if env.get('PYTHONPATH'):
        py_path = py_path + os.pathsep + env['PYTHONPATH']
    env.update({
        'E2E_ISOLATE': '1',
        'E2E_DATA_DIR': str(dirs['data']),
        'E2E_LOGS_DIR': str(dirs['logs']),
        'E2E_KEYRING_FILE': str(dirs['keyring']),
        'PYTHON_KEYRING_BACKEND': 'tests.e2e._harness.FileKeyring',
        'GROQ_API_KEY': fake_groq_key(),
        'PYTHONPATH': py_path,
        'PYTHONUNBUFFERED': '1',
    })
    if mcp_url:
        env['E2E_MCP_URL'] = mcp_url
    if groq_base_url:
        env['GROQ_BASE_URL'] = groq_base_url
    if miner_port is not None:
        env['E2E_MINER_PORT'] = str(miner_port)
    if trader_port is not None:
        env['E2E_TRADER_PORT'] = str(trader_port)
    return env


def spawn_isolated(
    module: str,
    args: list[str],
    dirs: dict[str, Path],
    *,
    mcp_url: str = '',
    groq_base_url: str = '',
    miner_port: int | None = None,
    trader_port: int | None = None,
) -> subprocess.Popen:
    env = isolated_env(
        dirs,
        mcp_url=mcp_url,
        groq_base_url=groq_base_url,
        miner_port=miner_port,
        trader_port=trader_port,
    )
    return subprocess.Popen(
        [sys.executable, '-m', module, *args],
        cwd=str(dirs['root']),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        errors='replace',
    )


def kill_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


async def fetch_agent_card(url: str):
    import httpx
    from a2a.client import A2ACardResolver

    async with httpx.AsyncClient(timeout=15.0) as http:
        return await A2ACardResolver(httpx_client=http, base_url=url).get_agent_card()


async def send_a2a_data_task(url: str, payload: dict[str, Any], *, return_immediately: bool = True):
    import httpx
    from a2a.client import A2ACardResolver, ClientConfig, create_client
    from a2a.helpers import new_data_message
    from a2a.types import Role, SendMessageConfiguration, SendMessageRequest

    async with httpx.AsyncClient(timeout=15.0) as http:
        card = await A2ACardResolver(httpx_client=http, base_url=url).get_agent_card()
    client = await create_client(agent=card, client_config=ClientConfig(streaming=False))
    try:
        msg = new_data_message(payload, role=Role.ROLE_USER)
        req = SendMessageRequest(
            message=msg,
            configuration=SendMessageConfiguration(return_immediately=return_immediately),
        )
        last_task = None
        async for resp in client.send_message(req):
            if resp.HasField('task'):
                last_task = resp.task
        return card, last_task
    finally:
        await client.close()


async def poll_a2a_task(url: str, task_id: str, *, timeout: float = 20.0):
    import httpx
    from a2a.client import A2ACardResolver, ClientConfig, create_client
    from a2a.types import GetTaskRequest, TaskState

    terminal = {
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_FAILED,
        TaskState.TASK_STATE_CANCELED,
        TaskState.TASK_STATE_REJECTED,
    }
    async with httpx.AsyncClient(timeout=15.0) as http:
        card = await A2ACardResolver(httpx_client=http, base_url=url).get_agent_card()
    client = await create_client(agent=card, client_config=ClientConfig(streaming=False))
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = await client.get_task(GetTaskRequest(id=task_id))
            if task.status.state in terminal:
                return task
            await asyncio.sleep(0.15)
        raise TimeoutError(f'A2A task {task_id} did not reach terminal state within {timeout}s')
    finally:
        await client.close()

