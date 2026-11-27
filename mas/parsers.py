"""Deterministic stateless parsers for SpaceMolt MCP v2 text and structured responses."""
from __future__ import annotations

import json
import math
import re
from typing import Any

SCORE_STAT_MAP = (
    ('earned', ('earned', 'credits_earned')),
    ('spent', ('spent', 'credits_spent')),
    ('ore', ('ore', 'ore_mined')),
    ('trades', ('trades', 'trades_completed')),
    ('exchange_sales', ('exchange_sales', 'exchange_items_sold')),
    ('distance', ('distance', 'distance_traveled')),
    ('systems', ('systems', 'systems_explored')),
)
_HEX32_RE = re.compile(r'^[0-9a-fA-F]{32}$')
_HEX32_FIND_RE = re.compile(r'\b([0-9a-fA-F]{32})\b')


def _extract(raw: Any, structured: Any = None) -> tuple[str, Any, bool]:
    """Unpack CallToolResult or (text, structured) into (text, structured_data, is_error)."""
    parts: list[str] = []
    if raw is None:
        text, sc, is_err = '', structured, False
    elif isinstance(raw, str):
        text, sc, is_err = raw, structured, False
    elif isinstance(raw, dict):
        text = str(raw.get('text', '') or '')
        sc = structured if structured is not None else raw.get('structured')
        if sc is None and raw.get('content') is None and not text:
            sc = raw
        is_err = bool(raw.get('is_error') or raw.get('isError'))
    else:
        for item in (getattr(raw, 'content', None) or ()):
            t = item.get('text') if isinstance(item, dict) else getattr(item, 'text', None)
            if isinstance(t, str) and t:
                parts.append(t)
        text = '\n'.join(parts)
        sc = structured
        if sc is None:
            sc = getattr(raw, 'structured_content', None)
        if sc is None:
            sc = getattr(raw, 'structuredContent', None)
        is_err = bool(getattr(raw, 'is_error', False) or getattr(raw, 'isError', False))

    if sc is None and text.lstrip().startswith(('{', '[')):
        try:
            sc = json.loads(text)
        except ValueError:
            pass
    if sc is None and parts:
        for part in parts:
            if part.lstrip().startswith(('{', '[')):
                try:
                    sc = json.loads(part)
                    break
                except ValueError:
                    pass
    return text, sc, is_err


extract_result = _extract


def _int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        f = float(val)
        return int(round(f)) if math.isfinite(f) else default
    m = re.search(r'-?[\d,]+(?:\.\d+)?', str(val))
    if not m:
        return default
    return int(round(float(m.group(0).replace(',', ''))))


def _num_or_none(val: Any) -> int | float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        return int(val) if val.is_integer() else val
    s = str(val).strip().replace(',', '')
    if not s or s.lower() in ('--', '-', 'n/a', 'na', 'none', 'null'):
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    if not math.isfinite(f):
        return None
    return int(f) if f.is_integer() else f


def _bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    s = str(val).strip().lower()
    if s in ('true', 'yes', '1', 'y', 'on', 'docked', 'completed', 'complete'):
        return True
    if s in ('false', 'no', '0', 'n', 'off', 'undocked'):
        return False
    return default


def _slug(val: str) -> str:
    m = re.search(r'\(([A-Za-z0-9_.-]+)\)\s*$', val.strip())
    if m:
        return m.group(1)
    return val.strip()


def parse_error(raw: Any, structured: Any = None) -> tuple[str, str] | None:
    text, sc, is_err = _extract(raw, structured)
    if isinstance(sc, dict):
        err = sc.get('error')
        if isinstance(err, dict) and (err.get('code') or err.get('message')):
            return (str(err.get('code') or 'error'), str(err.get('message') or 'Tool error').strip())
        if isinstance(err, str) and err.strip():
            return ('error', err.strip())
        if sc.get('code') and sc.get('message'):
            return (str(sc['code']), str(sc['message']).strip())

    m = re.search(r'(?im)^\s*Error\s*:\s*([A-Za-z0-9_.-]+)\s*:\s*(.+)$', text)
    if not m:
        m = re.search(r'(?i)\bError\s*:\s*([A-Za-z0-9_.-]+)\s*:\s*(.+)', text)
    if m:
        return (m.group(1).strip(), m.group(2).strip())

    m2 = re.search(r'(?im)^\s*Error\s*:\s*(.+)$', text)
    if m2:
        return ('error', m2.group(1).strip())

    if is_err:
        return ('unknown_error', text.strip() or 'Tool error')
    return None


def _raise_if_error(raw: Any, structured: Any = None) -> tuple[str, Any]:
    err = parse_error(raw, structured)
    if err is not None:
        raise ValueError(f'Error {err[0]}: {err[1]}')
    text, sc, _ = _extract(raw, structured)
    return text, sc


def parse_login(raw: Any, structured: Any = None) -> str:
    text, sc = _raise_if_error(raw, structured)
    if isinstance(sc, dict):
        sid = sc.get('session_id') or sc.get('sessionId')
        if not sid and isinstance(sc.get('session'), dict):
            sid = sc['session'].get('id') or sc['session'].get('session_id')
        if isinstance(sid, str) and sid.strip():
            return sid.strip()
    m = re.search(r'(?im)\bSession[\s_-]*ID\s*[:=]\s*([A-Za-z0-9_-]+)', text)
    if not m:
        raise ValueError('Missing Session ID in login response')
    return m.group(1).strip()


def parse_status(raw: Any, structured: Any = None) -> dict[str, Any]:
    text, sc = _raise_if_error(raw, structured)
    out: dict[str, Any] = {
        'credits': 0,
        'fuel': 0,
        'max_fuel': 0,
        'cargo_used': 0,
        'cargo_capacity': 0,
        'system': '',
        'poi': '',
        'docked': False,
        'in_transit': False,
        'ship': '',
        'base': '',
    }
    matched = False

    if isinstance(sc, dict):
        src = sc.get('status') if isinstance(sc.get('status'), dict) else sc
        player = src.get('player') if isinstance(src.get('player'), dict) else {}
        ship = src.get('ship') if isinstance(src.get('ship'), dict) else {}
        sys_d = src.get('system') if isinstance(src.get('system'), dict) else {}
        poi_d = src.get('poi') if isinstance(src.get('poi'), dict) else {}
        for key in ('credits', 'fuel', 'max_fuel', 'cargo_used', 'cargo_capacity',
                    'system', 'current_system', 'poi', 'current_poi', 'docked',
                    'docked_at_base', 'in_transit', 'ship', 'base'):
            if key in src or key in player or key in ship:
                matched = True
                break
        if matched:
            out['credits'] = _int(src.get('credits', player.get('credits', 0)))
            out['fuel'] = _int(src.get('fuel', ship.get('fuel', 0)))
            out['max_fuel'] = _int(src.get('max_fuel', ship.get('max_fuel', out['fuel'])))
            out['cargo_used'] = _int(src.get('cargo_used', ship.get('cargo_used', 0)))
            out['cargo_capacity'] = _int(src.get('cargo_capacity', ship.get('cargo_capacity', 0)))
            out['system'] = str(sys_d.get('id') or src.get('current_system') or src.get('system') or player.get('current_system') or '')
            out['poi'] = str(poi_d.get('id') or src.get('current_poi') or src.get('poi') or player.get('current_poi') or '')
            out['base'] = str(src.get('docked_at_base') or src.get('base') or player.get('docked_at_base') or '')
            docked_val = src.get('docked', player.get('docked'))
            out['docked'] = _bool(docked_val, default=bool(out['base']))
            out['in_transit'] = _bool(src.get('in_transit', player.get('in_transit', False)))
            ship_val = src.get('ship')
            out['ship'] = str(ship.get('id') or ship.get('name') or (ship_val if isinstance(ship_val, str) else ''))
            return out

    if not text.strip():
        raise ValueError('Empty status response')

    if m := re.search(r'(?im)\bCredits\s*[:=]\s*([\d,]+)', text):
        out['credits'] = _int(m.group(1)); matched = True
    if m := re.search(r'(?im)\bFuel\s*[:=]\s*([\d,]+)\s*/\s*([\d,]+)', text):
        out['fuel'], out['max_fuel'] = _int(m.group(1)), _int(m.group(2)); matched = True
    elif m := re.search(r'(?im)\bFuel\s*[:=]\s*([\d,]+)', text):
        out['fuel'] = _int(m.group(1)); matched = True
    if m := re.search(r'(?im)\bCargo\s*[:=]\s*([\d,]+)\s*/\s*([\d,]+)', text):
        out['cargo_used'], out['cargo_capacity'] = _int(m.group(1)), _int(m.group(2)); matched = True
    if m := re.search(r'(?im)\bShip\s*[:=]\s*([^|\n]+)', text):
        out['ship'] = _slug(m.group(1)); matched = True
    if m := re.search(r'(?im)\bLocation\s*[:=]\s*([^\n]+?)\s*->\s*([^\[\n]+?)(?:\s*\[([^\]]+)\])?\s*$', text):
        out['system'] = _slug(m.group(1))
        out['poi'] = _slug(m.group(2))
        if m.group(3):
            out['docked'] = m.group(3).strip().upper() == 'DOCKED'
        matched = True
    if m := re.search(r'(?im)(?:^|\|)\s*System\s*[:=]\s*([^|\n]+)', text):
        out['system'] = _slug(m.group(1)); matched = True
    if m := re.search(r'(?im)\bPOI\s*[:=]\s*([^|\n]+)', text):
        out['poi'] = _slug(m.group(1)); matched = True
    if m := re.search(r'(?im)\bDocked\s*[:=]\s*([^\n|]+)', text):
        raw_dock = m.group(1).strip()
        paren = re.search(r'\(([A-Za-z0-9_.-]+)\)', raw_dock)
        if paren and not out['base']:
            out['base'] = paren.group(1)
        out['docked'] = _bool(raw_dock.split('(')[0].strip())
        matched = True
    elif re.search(r'(?i)\[DOCKED\]', text) or re.search(r'(?i)\bDocked at\b', text):
        out['docked'] = True; matched = True
    elif re.search(r'(?i)\[UNDOCKED\]', text):
        out['docked'] = False; matched = True
    if m := re.search(r'(?im)\bBase\s*[:=]\s*([A-Za-z0-9_.-]+)', text):
        out['base'] = m.group(1).strip(); matched = True
    if m := re.search(r'(?im)\bIn[\s_-]*Transit\s*[:=]\s*([A-Za-z0-9_]+)', text):
        out['in_transit'] = _bool(m.group(1)); matched = True

    if not matched:
        raise ValueError('Unrecognized status text')
    return out


def parse_cargo(raw: Any, structured: Any = None) -> list[dict[str, Any]]:
    text, sc = _raise_if_error(raw, structured)
    items_src: list[Any] | None = None
    if isinstance(sc, list):
        items_src = sc
    elif isinstance(sc, dict):
        for k in ('cargo', 'items', 'inventory'):
            if isinstance(sc.get(k), list):
                items_src = sc[k]
                break
    if items_src is not None:
        out = []
        for it in items_src:
            if not isinstance(it, dict):
                continue
            item_id = str(it.get('item_id') or it.get('id') or '').strip()
            if not item_id:
                continue
            qty = _int(it.get('quantity', it.get('qty', 0)))
            vol = _num_or_none(it.get('volume', it.get('unit_volume', 1)))
            out.append({
                'item_id': item_id,
                'name': str(it.get('name') or item_id),
                'quantity': qty,
                'volume': 1 if vol is None else vol,
            })
        return out

    s = text.strip()
    if not s:
        return []

    rows: list[dict[str, Any]] = []
    for line in s.splitlines():
        ln = line.strip()
        if not ln:
            continue
        if ln.startswith(('-', '*')):
            body = ln.lstrip('-* ').strip()
            m = re.match(
                r'^(.+?)\s*\(([A-Za-z0-9_.-]+)\)\s*[:\-]?\s*x?\s*([\d,]+)\b(?:.*?([\d,]+(?:\.\d+)?)\s*vol|\s*\(vol(?:ume)?\s*[:=]?\s*([\d,]+(?:\.\d+)?)\))?',
                body,
                re.I,
            )
            if m:
                vol = _num_or_none(m.group(4) or m.group(5))
                rows.append({
                    'item_id': m.group(2).strip(),
                    'name': m.group(1).strip(),
                    'quantity': _int(m.group(3)),
                    'volume': 1 if vol is None else vol,
                })
                continue
            m2 = re.match(r'^([A-Za-z0-9_.-]+)\s*(?:x|:)\s*([\d,]+)\b', body, re.I)
            if m2:
                rows.append({'item_id': m2.group(1), 'name': m2.group(1), 'quantity': _int(m2.group(2)), 'volume': 1})
                continue
        if '|' in ln or '\t' in ln:
            sep = '|' if '|' in ln else '\t'
            cols = [c.strip() for c in ln.strip('|').split(sep)]
            if len(cols) >= 3 and not all(re.fullmatch(r'[-:\s]+', c or '-') for c in cols):
                low0 = cols[0].lower()
                if low0 in ('item', 'item_id', 'id', 'name'):
                    continue
                if len(cols) >= 4 and re.fullmatch(r'[\d,]+', cols[2]):
                    item_id = cols[0]
                    name = cols[1] or item_id
                    qty = _int(cols[2])
                    vol = _num_or_none(cols[3])
                    rows.append({'item_id': item_id, 'name': name, 'quantity': qty, 'volume': 1 if vol is None else vol})
                    continue
                if re.fullmatch(r'[\d,]+', cols[1]):
                    vol = _num_or_none(cols[2])
                    rows.append({'item_id': cols[0], 'name': cols[0], 'quantity': _int(cols[1]), 'volume': 1 if vol is None else vol})
                    continue
                if re.fullmatch(r'[\d,]+', cols[2]):
                    item_id = cols[0]
                    name = cols[1] or item_id
                    rows.append({'item_id': item_id, 'name': name, 'quantity': _int(cols[2]), 'volume': 1})
                    continue
        m_kv = re.match(r'^([a-z0-9_.-]+)\s*:\s*([\d,]+)\s*$', ln)
        if m_kv:
            rows.append({'item_id': m_kv.group(1), 'name': m_kv.group(1), 'quantity': _int(m_kv.group(2)), 'volume': 1})

    if rows:
        return rows
    if re.search(r'(?i)(cargo\s+is\s+empty|\(empty\)|\(none\)|no\s+cargo|\bcargo\b.*\b0\s*/\s*\d+)', s):
        return []
    raise ValueError('Unrecognized cargo text')


def parse_poi(raw: Any, structured: Any = None) -> dict[str, Any]:
    text, sc = _raise_if_error(raw, structured)
    if isinstance(sc, dict):
        src = sc.get('poi') if isinstance(sc.get('poi'), dict) else sc
        pid = str(src.get('id') or src.get('poi_id') or '').strip()
        name = str(src.get('name') or pid).strip()
        ptype = str(src.get('type') or src.get('poi_type') or '').strip()
        if pid or name or ptype:
            res_list = []
            for r in (src.get('resources') or src.get('deposits') or []):
                if not isinstance(r, dict):
                    continue
                rid = str(r.get('resource_id') or r.get('id') or r.get('item_id') or '').strip()
                rem = _int(r.get('remaining', 0))
                rich = str(r.get('richness') if r.get('richness') is not None else ('depleted' if rem <= 0 else ''))
                res_list.append({
                    'resource_id': rid,
                    'name': str(r.get('name') or rid),
                    'remaining': rem,
                    'richness': rich,
                })
            return {'id': pid, 'name': name, 'type': ptype, 'resources': res_list}

    if not text.strip():
        raise ValueError('Empty POI response')

    pid, name, ptype = '', '', ''
    if m := re.search(r'(?im)\bPOI\s*[:=]\s*([^|\n(]+?)\s*\(([A-Za-z0-9_.-]+)\)', text):
        name, pid = m.group(1).strip(), m.group(2).strip()
    elif m := re.search(r'(?im)\bPOI\s*[:=]\s*([^|\n]+)', text):
        pid = _slug(m.group(1)); name = pid
    if m := re.search(r'(?im)\bID\s*[:=]\s*([A-Za-z0-9_.-]+)', text):
        pid = pid or m.group(1).strip()
    if m := re.search(r'(?im)\bName\s*[:=]\s*([^|\n]+)', text):
        name = name or m.group(1).strip()
    if m := re.search(r'(?im)\bType\s*[:=]\s*([A-Za-z0-9_.-]+)', text):
        ptype = m.group(1).strip()

    if not (pid or name or ptype):
        raise ValueError('Unrecognized POI text')

    resources: list[dict[str, Any]] = []
    for line in text.splitlines():
        ln = line.strip()
        if ln.startswith(('-', '*')):
            body = ln.lstrip('-* ').strip()
            m = re.match(r'^(.+?)\s*\(([A-Za-z0-9_.-]+)\)\s*:\s*(.+)$', body)
            if m:
                rname, rid, meta = m.group(1).strip(), m.group(2).strip(), m.group(3)
                rem_m = re.search(r'remaining\s*[:=]?\s*([\d,]+)', meta, re.I)
                rich_m = re.search(r'richness\s*[:=]?\s*([A-Za-z0-9_.-]+)', meta, re.I)
                rem = _int(rem_m.group(1)) if rem_m else 0
                rich = rich_m.group(1) if rich_m else ('depleted' if rem <= 0 or 'depleted' in meta.lower() else '')
                resources.append({'resource_id': rid, 'name': rname, 'remaining': rem, 'richness': rich})
        elif '|' in ln and not re.search(r'(?i)\bPOI\s*:', ln):
            cols = [c.strip() for c in ln.strip('|').split('|')]
            if len(cols) >= 3 and re.fullmatch(r'[\d,]+', cols[2]) and cols[0].lower() not in ('id', 'resource_id'):
                rem = _int(cols[2])
                rich = cols[3] if len(cols) > 3 and cols[3] else ('depleted' if rem <= 0 else '')
                resources.append({'resource_id': cols[0], 'name': cols[1] or cols[0], 'remaining': rem, 'richness': rich})

    return {'id': pid or name, 'name': name or pid, 'type': ptype, 'resources': resources}


def parse_missions(raw: Any, structured: Any = None) -> list[dict[str, Any]]:
    text, sc = _raise_if_error(raw, structured)
    src_list: list[Any] | None = None
    if isinstance(sc, list):
        src_list = sc
    elif isinstance(sc, dict):
        for k in ('missions', 'available_missions'):
            if isinstance(sc.get(k), list):
                src_list = sc[k]
                break
    if src_list is not None:
        return [{
            'id': str(m.get('id') or m.get('template_id') or ''),
            'title': str(m.get('title') or ''),
            'reward_credits': _int(m.get('reward_credits', m.get('reward', 0))),
            'type': str(m.get('type') or ''),
            'requirements': m.get('requirements', ''),
        } for m in src_list if isinstance(m, dict)]

    s = text.strip()
    if not s:
        return []

    out: list[dict[str, Any]] = []
    for line in s.splitlines():
        ln = line.strip()
        if ln.startswith(('-', '*')) or ln.startswith('['):
            body = ln.lstrip('-* ').strip()
            m = re.match(
                r'^\[([A-Za-z0-9_.-]+)\]\s*(.+?)\s*\(([^)]+)\)\s*(?:-\s*(.+))?$',
                body,
            )
            if m:
                tid, title, meta, reqs = m.group(1), m.group(2).strip(), m.group(3), (m.group(4) or '').strip()
                rew_m = re.search(r'reward\s*[:=]?\s*([\d,]+)', meta, re.I)
                if not rew_m and reqs:
                    rew_m = re.search(r'reward\s*[:=]?\s*([\d,]+)', reqs, re.I)
                typ_m = re.search(r'type\s*[:=]?\s*([A-Za-z0-9_.-]+)', meta, re.I)
                mtype = typ_m.group(1) if typ_m else (meta.strip() if 'reward' not in meta.lower() else '')
                out.append({
                    'id': tid,
                    'title': title,
                    'reward_credits': _int(rew_m.group(1)) if rew_m else 0,
                    'type': mtype,
                    'requirements': reqs,
                })
        elif '|' in ln:
            cols = [c.strip() for c in ln.strip('|').split('|')]
            if len(cols) >= 3 and cols[0].lower() not in ('id', 'template_id') and not all(re.fullmatch(r'[-:\s]+', c or '-') for c in cols):
                out.append({
                    'id': cols[0],
                    'title': cols[1],
                    'reward_credits': _int(cols[2]),
                    'type': cols[3] if len(cols) > 3 else '',
                    'requirements': cols[4] if len(cols) > 4 else '',
                })

    if not out:
        blocks = re.split(r'\n\s*\n', s)
        for blk in blocks:
            id_m = re.search(r'(?im)^\s*ID\s*[:=]\s*([A-Za-z0-9_.-]+)', blk)
            if id_m:
                title_m = re.search(r'(?im)^\s*Title\s*[:=]\s*(.+)$', blk)
                typ_m = re.search(r'(?im)^\s*Type\s*[:=]\s*([A-Za-z0-9_.-]+)', blk)
                rew_m = re.search(r'(?im)^\s*Reward\s*[:=]\s*([\d,]+)', blk)
                req_m = re.search(r'(?im)^\s*Requirements?\s*[:=]\s*(.+)$', blk)
                out.append({
                    'id': id_m.group(1).strip(),
                    'title': title_m.group(1).strip() if title_m else '',
                    'reward_credits': _int(rew_m.group(1)) if rew_m else 0,
                    'type': typ_m.group(1).strip() if typ_m else '',
                    'requirements': req_m.group(1).strip() if req_m else '',
                })

    if out:
        return out
    if re.search(r'(?i)(^\s*available\s+missions[^\n]*?:\s*$|no\s+missions|\(none\)|\(empty\))', s):
        return []
    raise ValueError('Unrecognized missions text')


def parse_active_missions(raw: Any, structured: Any = None) -> list[dict[str, Any]]:
    text, sc = _raise_if_error(raw, structured)
    src_list: list[Any] | None = None
    if isinstance(sc, list):
        src_list = sc
    elif isinstance(sc, dict):
        for k in ('active_missions', 'missions'):
            if isinstance(sc.get(k), list):
                src_list = sc[k]
                break
    if src_list is not None:
        out = []
        for m in src_list:
            if not isinstance(m, dict):
                continue
            mid = str(m.get('mission_id') or m.get('id') or '').strip()
            if not _HEX32_RE.fullmatch(mid):
                raise ValueError(f'Active mission missing 32-hex mission_id: {mid!r}')
            out.append({
                'mission_id': mid.lower(),
                'template_id': str(m.get('template_id') or ''),
                'title': str(m.get('title') or ''),
                'completed': _bool(m.get('completed'), default=str(m.get('status', '')).lower() in ('completed', 'complete', 'ready', 'turn_in')),
                'progress': str(m.get('progress') or ''),
            })
        return out

    s = text.strip()
    if not s:
        return []

    out = []
    item_lines = [ln.strip() for ln in s.splitlines() if ln.strip().startswith(('-', '*'))]
    for ln in item_lines:
        body = ln.lstrip('-* ').strip()
        hm = _HEX32_FIND_RE.search(body)
        if not hm:
            raise ValueError(f'Active mission entry missing 32-hex mission_id: {body}')
        mid = hm.group(1).lower()
        cols = [c.strip() for c in body.split('|')]
        title, tid, progress, completed = '', '', '', False
        if len(cols) >= 2:
            tm = re.match(r'^(.+?)\s*\(([A-Za-z0-9_.-]+)\)$', cols[1])
            if tm:
                title, tid = tm.group(1).strip(), tm.group(2).strip()
            else:
                title = cols[1]
        for c in cols[2:]:
            if re.match(r'(?i)^progress\s*[:=]', c):
                progress = re.sub(r'(?i)^progress\s*[:=]\s*', '', c).strip()
            elif re.match(r'(?i)^(?:completed|status)\s*[:=]', c):
                val = re.sub(r'(?i)^(?:completed|status)\s*[:=]\s*', '', c).strip()
                completed = _bool(val)
        out.append({
            'mission_id': mid,
            'template_id': tid,
            'title': title,
            'completed': completed,
            'progress': progress,
        })

    if not out and not item_lines:
        for blk in re.split(r'\n\s*\n', s):
            if re.search(r'(?im)^\s*(?:Mission\s*ID|Title|Template|Progress)\s*[:=]', blk):
                hm = _HEX32_FIND_RE.search(blk)
                if not hm:
                    raise ValueError('Active mission block missing 32-hex mission_id')
                tid_m = re.search(r'(?im)^\s*Template(?:\s*ID)?\s*[:=]\s*([A-Za-z0-9_.-]+)', blk)
                ttl_m = re.search(r'(?im)^\s*Title\s*[:=]\s*(.+)$', blk)
                prg_m = re.search(r'(?im)^\s*Progress\s*[:=]\s*(.+)$', blk)
                cmp_m = re.search(r'(?im)^\s*(?:Completed|Status)\s*[:=]\s*(\S+)', blk)
                out.append({
                    'mission_id': hm.group(1).lower(),
                    'template_id': tid_m.group(1).strip() if tid_m else '',
                    'title': ttl_m.group(1).strip() if ttl_m else '',
                    'completed': _bool(cmp_m.group(1)) if cmp_m else False,
                    'progress': prg_m.group(1).strip() if prg_m else '',
                })

    if out:
        return out
    if re.search(r'(?i)(active\s+missions\s*\(\s*0|^\s*active\s+missions\s*:\s*$|no\s+active\s+missions|\(none\)|\(empty\))', s):
        return []
    raise ValueError('Unrecognized active missions text')


def _spread(ask: int | float | None, bid: int | float | None) -> int | float | None:
    if ask is None or bid is None:
        return None
    diff = ask - bid
    return int(diff) if isinstance(ask, int) and isinstance(bid, int) else round(float(diff), 4)


def _market_sort_key(row: dict[str, Any]) -> tuple:
    sp = row['spread']
    ask = row['ask']
    return (
        0 if sp is not None else 1,
        sp if sp is not None else 0,
        0 if ask is not None else 1,
        ask if ask is not None else 0,
        row['item_id'],
    )


def parse_market(raw: Any, structured: Any = None) -> list[dict[str, Any]]:
    text, sc = _raise_if_error(raw, structured)
    src_list: list[Any] | None = None
    if isinstance(sc, list):
        src_list = sc
    elif isinstance(sc, dict):
        for k in ('items', 'market', 'orders'):
            if isinstance(sc.get(k), list):
                src_list = sc[k]
                break
    if src_list is not None:
        rows = []
        for it in src_list:
            if not isinstance(it, dict):
                continue
            item_id = str(it.get('item_id') or it.get('id') or '').strip()
            if not item_id:
                continue
            ask = _num_or_none(it.get('ask', it.get('sell_price')))
            bid = _num_or_none(it.get('bid', it.get('buy_price')))
            rows.append({
                'item_id': item_id,
                'name': str(it.get('name') or item_id),
                'ask': ask,
                'bid': bid,
                'spread': _spread(ask, bid),
                'ask_qty': _int(it.get('ask_qty', 0)),
                'bid_qty': _int(it.get('bid_qty', 0)),
            })
        rows.sort(key=_market_sort_key)
        return rows

    s = text.strip()
    if not s:
        return []

    rows = []
    col_map: dict[str, int] | None = None
    saw_header = False
    for line in s.splitlines():
        ln = line.strip()
        if not ln:
            continue
        if '|' in ln or '\t' in ln:
            sep = '|' if '|' in ln else '\t'
            cols = [c.strip() for c in ln.strip('|').split(sep)]
            if all(re.fullmatch(r'[-:\s]+', c or '-') for c in cols):
                continue
            lows = [c.lower().replace(' ', '_') for c in cols]
            if any(h in lows for h in ('item_id', 'id', 'ask', 'bid')):
                col_map = {h: i for i, h in enumerate(lows)}
                saw_header = True
                continue
            if len(cols) >= 3:
                def _col(*names: str, idx: int) -> str:
                    if col_map:
                        for n in names:
                            if n in col_map and col_map[n] < len(cols):
                                return cols[col_map[n]]
                        return ''
                    return cols[idx] if idx < len(cols) else ''

                item_id = _col('item_id', 'id', idx=1 if len(cols) >= 6 else 0)
                name = _col('item', 'name', idx=0)
                if not item_id:
                    item_id = name
                ask = _num_or_none(_col('ask', idx=2))
                ask_qty = _int(_col('ask_qty', idx=3))
                bid = _num_or_none(_col('bid', idx=4))
                bid_qty = _int(_col('bid_qty', idx=5))
                if item_id:
                    rows.append({
                        'item_id': item_id,
                        'name': name or item_id,
                        'ask': ask,
                        'bid': bid,
                        'spread': _spread(ask, bid),
                        'ask_qty': ask_qty,
                        'bid_qty': bid_qty,
                    })
                    continue

        _mkt_val = r'(?:[\d,]+(?:\.\d+)?|--|-|N/A|NA|none|null)'
        m = re.match(
            rf'^(.+?)\s*(?:\(([^)]+)\))?\s*:\s*.*?ask\s*[:=]?\s*({_mkt_val})(?:\s*\(qty\s*([\d,]+)\))?.*?bid\s*[:=]?\s*({_mkt_val})(?:\s*\(qty\s*([\d,]+)\))?',
            ln,
            re.I,
        )
        if m:
            head, paren = m.group(1).strip(), (m.group(2) or '').strip()
            if not paren and not re.fullmatch(r'[A-Za-z0-9_.-]+', head):
                continue
            if paren and re.fullmatch(r'[A-Za-z0-9_.-]+', paren) and (
                not re.fullmatch(r'[A-Za-z0-9_.-]+', head)
                or (any(c.isupper() for c in head) and paren == paren.lower() and '_' not in head)
            ):
                item_id, name = paren, head
            else:
                item_id, name = head, paren or head
            ask = _num_or_none(m.group(3))
            bid = _num_or_none(m.group(5))
            rows.append({
                'item_id': item_id,
                'name': name,
                'ask': ask,
                'bid': bid,
                'spread': _spread(ask, bid),
                'ask_qty': _int(m.group(4), 0),
                'bid_qty': _int(m.group(6), 0),
            })

    if rows:
        rows.sort(key=_market_sort_key)
        return rows
    if saw_header or re.search(r'(?i)(no\s+market\s+orders|market\s+is\s+empty|\(empty\)|\(none\))', s):
        return []
    raise ValueError('Unrecognized market text')


def parse_player(raw: Any, structured: Any = None) -> dict[str, Any]:
    text, sc = _raise_if_error(raw, structured)
    if isinstance(sc, dict):
        p = sc.get('player') if isinstance(sc.get('player'), dict) else sc
        raw_stats = p.get('stats') if isinstance(p.get('stats'), dict) else None
        if raw_stats is not None or 'username' in p or 'credits' in p:
            raw_stats = raw_stats or {}
            stats = {}
            for short_k, aliases in SCORE_STAT_MAP:
                val = 0
                for ak in aliases:
                    if ak in raw_stats and raw_stats[ak] is not None:
                        val = _int(raw_stats[ak], 0)
                        break
                stats[short_k] = max(0, val)
            return {
                'username': str(p.get('username') or ''),
                'credits': _int(p.get('credits', 0)),
                'home_system': str(p.get('home_system') or ''),
                'faction': p.get('faction'),
                'stats': stats,
                'raw_stats': dict(raw_stats),
            }

    s = text.strip()
    if not s:
        raise ValueError('Empty player response')

    matched = False
    username, credits, home_system = '', 0, ''
    if m := re.search(r'(?im)\b(?:Player|Username)\s*[:=]\s*([A-Za-z0-9_.-]+)', s):
        username = m.group(1).strip(); matched = True
    if m := re.search(r'(?im)\bcredits\s*[:=]\s*([\d,]+)', s):
        credits = _int(m.group(1)); matched = True
    if m := re.search(r'(?im)\bhome[\s_]*system\s*[:=]\s*([A-Za-z0-9_.-]+)', s):
        home_system = m.group(1).strip(); matched = True

    raw_stats: dict[str, int] = {}
    stats: dict[str, int] = {}
    text_labels = {
        'earned': r'(?:credits[\s_]*earned|earned)',
        'spent': r'(?:credits[\s_]*spent|spent)',
        'ore': r'(?:ore[\s_]*mined|ore)',
        'trades': r'(?:trades[\s_]*completed|trades)',
        'exchange_sales': r'(?:exchange[\s_]*items[\s_]*sold|exchange[\s_]*sales)',
        'distance': r'(?:distance[\s_]*traveled|distance)',
        'systems': r'(?:systems[\s_]*explored|systems)',
    }
    for short_k, pat in text_labels.items():
        if m := re.search(rf'(?im)\b{pat}\s*[:=]\s*([\d,]+(?:\.\d+)?)', s):
            v = max(0, _int(m.group(1)))
            stats[short_k] = v
            raw_stats[short_k] = v
            matched = True
        else:
            stats[short_k] = 0

    if not matched:
        raise ValueError('Unrecognized player text')
    return {
        'username': username,
        'credits': credits,
        'home_system': home_system,
        'faction': None,
        'stats': stats,
        'raw_stats': raw_stats,
    }


if __name__ == '__main__':
    from mcp.types import CallToolResult, TextContent
    from scripts.platform_score import calculate

    assert parse_login(CallToolResult(content=[TextContent(type='text', text='Session ID: sm_sess_check_1')])) == 'sm_sess_check_1'
    assert parse_error('Error: depleted: Exhausted') == ('depleted', 'Exhausted')
    st = parse_status('Pilot: P | Credits: 250\nFuel: 130/130 | Cargo: 2/110\nLocation: Haven (haven) -> Grand Exchange (grand_exchange) [DOCKED]\nIn Transit: false')
    assert st['credits'] == 250 and st['docked'] and st['poi'] == 'grand_exchange'
    assert parse_cargo('Cargo Hold (0 / 110 used):\n(empty)') == []
    assert len(parse_cargo('- Iron Ore (iron_ore) x3 (1 vol each)')) == 1
    poi = parse_poi('POI: Commerce Fields (commerce_fields) | Type: asteroid_belt\nResources:\n- Copper Ore (copper_ore): remaining 5, richness 0.8')
    assert poi['resources'][0]['remaining'] == 5
    assert parse_missions('Available Missions:') == []
    assert parse_active_missions('Active Missions (0 / 5):') == []
    mkt = parse_market('Item | ID | Ask | Ask Qty | Bid | Bid Qty | Spread\nIron Ore | iron_ore | 18 | 50 | -- | 0 | --\nTrade Crystal | trade_crystal | 15 | 40 | 12 | 25 | 3')
    assert mkt[0]['item_id'] == 'trade_crystal' and mkt[0]['spread'] == 3 and mkt[1]['spread'] is None
    pl = parse_player('', structured={'player': {'username': 'P', 'credits': 500, 'stats': {
        'credits_earned': 2000, 'credits_spent': 500, 'ore_mined': 30, 'trades_completed': 1,
        'exchange_items_sold': 10, 'distance_traveled': 100.0, 'systems_explored': 2,
    }}})
    assert calculate(pl['stats'])['competition_marks_out_of_25'] == 25
    print('PARSERS SELF-TEST PASS')
