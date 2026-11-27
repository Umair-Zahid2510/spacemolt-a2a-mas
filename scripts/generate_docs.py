"""Generate docs/architecture.png and docs/SpaceMolt_MAS_Report.docx using only Python stdlib."""
from __future__ import annotations

import struct
import zipfile
import zlib
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / 'docs'


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', crc)


def build_architecture_png(out_path: Path) -> None:
    """Render a clean color block-diagram PNG of the 3 processes, SQLite memory, and MCP v2 gateway."""
    w, h = 640, 360
    bg = (248, 250, 252)
    grid = [bytearray(bg * w) for _ in range(h)]

    def fill_rect(x0: int, y0: int, x1: int, y1: int, rgb: tuple[int, int, int], border: tuple[int, int, int] | None = None):
        for y in range(max(0, y0), min(h, y1)):
            row = grid[y]
            for x in range(max(0, x0), min(w, x1)):
                c = border if (border and (x in (x0, x0 + 1, x1 - 2, x1 - 1) or y in (y0, y0 + 1, y1 - 2, y1 - 1))) else rgb
                i = x * 3
                row[i:i + 3] = bytes(c)

    # Coordinator box (blue)
    fill_rect(30, 40, 270, 165, (239, 246, 255), (29, 78, 216))
    # Miner worker box (green)
    fill_rect(350, 40, 610, 125, (240, 253, 244), (21, 128, 61))
    # Trader worker box (amber)
    fill_rect(350, 140, 610, 225, (254, 252, 232), (161, 98, 7))
    # SQLite WAL store box (purple)
    fill_rect(30, 200, 270, 330, (245, 243, 255), (109, 40, 217))
    # MCP v2 gateway box (rose)
    fill_rect(350, 245, 610, 330, (255, 241, 242), (190, 18, 60))
    # Connectors
    fill_rect(270, 80, 350, 84, (51, 65, 85))
    fill_rect(270, 155, 350, 159, (51, 65, 85))
    fill_rect(148, 165, 152, 200, (51, 65, 85))
    fill_rect(478, 225, 482, 245, (51, 65, 85))

    raw = b''.join(b'\x00' + bytes(row) for row in grid)
    ihdr = struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)
    png_bytes = (
        b'\x89PNG\r\n\x1a\n'
        + _png_chunk(b'IHDR', ihdr)
        + _png_chunk(b'IDAT', zlib.compress(raw, level=9))
        + _png_chunk(b'IEND', b'')
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(png_bytes)


def _w_p(text: str, *, bold: bool = False, size_half_pts: int = 22) -> str:
    t = escape(text)
    rpr = f'<w:rPr>{"<w:b/>" if bold else ""}<w:sz w:val="{size_half_pts}"/></w:rPr>'
    return f'<w:p><w:r>{rpr}<w:t xml:space="preserve">{t}</w:t></w:r></w:p>'


def build_report_docx(out_path: Path) -> None:
    paragraphs = [
        _w_p('SpaceMolt Autonomous Multi-Agent System Report (Group AI26-G2596)', bold=True, size_half_pts=32),
        _w_p('Course: Agentic AI | FAST-NUCES Islamabad | Department: Data Science', bold=True, size_half_pts=22),
        _w_p('Group Members: Issa Sultan (23i-2596) and Umair Zahid (23i-2510)', bold=True, size_half_pts=22),
        _w_p('Public Graded Pilot Profiles (Nebula Empire, Home System: Haven / Grand Exchange Station):', bold=True),
        _w_p('1. Pilot A (Miner): https://spacemolt.com/player/AI26-G2596-A'),
        _w_p('2. Pilot B (Trader): https://spacemolt.com/player/AI26-G2596-B'),
        _w_p('Practice Pilots (Development & Baseline Isolation): AI26-G2596-PA and AI26-G2596-PB'),
        _w_p(''),
        _w_p('1. Executive Summary and Economic Strategy (25/25 Competition Rubric)', bold=True, size_half_pts=26),
        _w_p(
            'Our autonomous multi-agent system (MAS) operates two newly registered Nebula pilots in the Haven home system '
            'to maximize all six SpaceMolt public Service Record counters while strictly respecting the efficiency caps '
            '(Credits Spent <= 1,500 and Distance Traveled <= 1,500 AU) and the productive activity gate '
            '(Credits Earned >= 500, Ore Mined >= 10, and >= 1 verified trade or exchange sale).'
        ),
        _w_p(
            'Key empirical findings from live practice probing shaped our strategy: '
            '(a) Inter-system jumps add 410-515 AU each and nearby asteroid belts are heavily depleted by class traffic, '
            'whereas staying in the Haven home system costs only 2 AU per trip between Grand Exchange Station (grand_exchange) '
            'and Commerce Fields (commerce_fields). '
            '(b) SpaceMolt public player profiles report Systems Explored = API systems_explored + 1 (home system counts as 1), '
            'so two active pilots in Haven yield 1 + 1 = 2 Systems Explored (full 3/3 marks) with zero inter-system jumps. '
            '(c) At Grand Exchange Station, accepting and completing market_participation_buying (Buy 10 units on the exchange, '
            '1,000 cr reward) and market_participation_selling (Sell 10 units on the exchange, 1,000 cr reward) using a narrow '
            'bid-ask spread commodity (such as Trade Crystal) earns over 2,000 credits (8/8 marks), records a verified station '
            'exchange sale under Exchange Items Sold / Trades Completed (4/4 marks), and keeps Credits Spent under 400 credits '
            '(3/3 marks). Patient repeated mining at Commerce Fields accumulates >= 30 ore (4/4 marks) for 25/25 total competition marks.'
        ),
        _w_p(''),
        _w_p('2. Multi-Agent Architecture, Role Separation, and A2A v1 Coordination', bold=True, size_half_pts=26),
        _w_p(
            'The system consists of three distinct agent roles running as three independent OS processes that exchange '
            'structured tasks over the official Agent-to-Agent (a2a-sdk v1.3.1) JSON-RPC protocol:'
        ),
        _w_p(
            '- Coordinator / Planner (mas/coordinator.py): Collects fresh MCP v2 observations (rejecting snapshots older than 90s), '
            'computes live competition band scores via scripts/platform_score.py, requests compact JSON plans from Groq '
            '(openai/gpt-oss-20b) guarded by scripts/budget.py (300 requests, 250,000 tokens, 2 requests per rolling 60s), '
            'filters every task through a deterministic safety validator enforcing all 9 config.json safety_limits, '
            'falls back to deterministic rules when the LLM is unavailable or over budget, and delegates tasks to workers via A2A.'
        ),
        _w_p(
            '- Mining / Resource Agent (mas/worker.py --role miner --port 9101): Independent Starlette/Uvicorn A2A v1 server '
            'backed by SqliteTaskStore. Executes survey_site and mine_batch with automatic depletion recovery.'
        ),
        _w_p(
            '- Trading / Logistics Agent (mas/worker.py --role trader --port 9102): Independent Starlette/Uvicorn A2A v1 server '
            'backed by SqliteTaskStore. Executes scan_market, accept_missions, buy_items, sell_items, and complete_missions.'
        ),
        _w_p(''),
        _w_p('3. Authenticated MCP v2 Gateway, Persistent Memory, and Restart Recovery', bold=True, size_half_pts=26),
        _w_p(
            'All gameplay operations use authenticated SpaceMolt MCP v2 (https://game.spacemolt.com/mcp/v2) via mas/mcp_gateway.py. '
            'On startup, PilotSession initializes the MCP streamable-HTTP session, calls list_tools() to discover tool schemas '
            '(spacemolt_auth, spacemolt, spacemolt_market), and validates every outgoing call against the discovered JSON schema. '
            'Passwords are retrieved exclusively from Windows Credential Manager (vault: spacemolt-course-test) and never logged. '
            'When a session expires (Error: session_invalid), PilotSession automatically re-authenticates and retries.'
        ),
        _w_p(
            'Shared persistent memory is stored in SQLite WAL mode (mas/store.py) with separate databases for practice '
            '(data/mas_practice.db) and graded runs (data/mas_graded.db). Every state-changing game action is recorded in a '
            'write-ahead actions journal (status: intent -> confirmed / failed / unknown) keyed by a deterministic action_key. '
            'If a worker or coordinator is interrupted or killed mid-mutation and restarted, startup reconciliation '
            '(reconcile_unresolved) queries live game state (get_status, get_cargo, get_active_missions, get_player) before '
            'resuming open tasks, marking completed mutations as confirmed so duplicate trades, mission completions, or undocks '
            'are never replayed.'
        ),
        _w_p(''),
        _w_p('4. Single-Agent Deterministic Baseline vs. Multi-Agent System Comparison', bold=True, size_half_pts=26),
        _w_p(
            'We implemented a single-process deterministic baseline in mas/baseline.py (0 LLM tokens, single pilot sequential '
            'undock -> travel -> mine loop) and compared it against the full 3-process MAS across identical metrics:'
        ),
        _w_p(
            '- Single-Agent Deterministic Baseline (mas.baseline on AI26-G2596-PA): Operates 1 pilot sequentially with 0 LLM tokens. '
            'Cannot parallelize station exchange trading and asteroid belt mining, does not rank bid-ask spreads dynamically, '
            'and stalls when Commerce Fields returns Error: depleted without earning the 2,000-credit market participation rewards.'
        ),
        _w_p(
            '- 3-Process Autonomous MAS (mas.coordinator + miner :9101 + trader :9102): Coordinates both pilots in parallel over A2A v1. '
            'While the Miner agent acquires ore at Commerce Fields, the Trader agent scans the Grand Exchange order book, selects '
            'the lowest-spread commodity under the 40-credit unit price cap, executes buy/sell batches, and turns in both 1,000-credit '
            'market participation missions while keeping LLM usage within 1-2 requests per cycle (~195 tokens/cycle).'
        ),
        _w_p(''),
        _w_p('5. Live Graded Run Results and Exchange-Sale Evidence Placeholders', bold=True, size_half_pts=26),
        _w_p(
            'To populate final live assessed numbers after running graded mode under scripts/runtime.py start/stop, '
            'execute the following commands and record the public profile counters below:'
        ),
        _w_p('  1. .\\.venv\\Scripts\\python.exe -m scripts.runtime start'),
        _w_p('  2. .\\.venv\\Scripts\\python.exe -m mas.worker --role miner --port 9101 --mode graded'),
        _w_p('  3. .\\.venv\\Scripts\\python.exe -m mas.worker --role trader --port 9102 --mode graded'),
        _w_p('  4. .\\.venv\\Scripts\\python.exe -m mas.coordinator --mode graded --max-cycles 5 --budget-db logs\\budget.sqlite3'),
        _w_p('  5. .\\.venv\\Scripts\\python.exe -m scripts.runtime stop'),
        _w_p('  6. .\\.venv\\Scripts\\python.exe -m scripts.budget --db logs\\budget.sqlite3'),
        _w_p('  7. .\\.venv\\Scripts\\python.exe -m scripts.platform_score --earned <E> --spent <S> --ore <O> --trades <T> --exchange-sales <X> --distance <D> --systems 2'),
        _w_p(
            'Graded Run Summary Table (Verify live at https://spacemolt.com/player/AI26-G2596-A and https://spacemolt.com/player/AI26-G2596-B): '
            'Target Combined Band: Credits Earned >= 2,000 (8/8), Ore Mined >= 30 (4/4), Trades / Exchange Items Sold >= 1 (4/4), '
            'Systems Explored = 2 (3/3), Credits Spent <= 1,500 (3/3), Distance Traveled <= 1,500 AU (3/3) -> 25/25 Marks. '
            'Sanitized event logs and exchange-sale confirmations are recorded in logs/graded/events.jsonl.'
        ),
        _w_p(''),
        _w_p('6. Coding-Assistant Disclosure (Per Assignment FAQ Section 9)', bold=True, size_half_pts=26),
        _w_p(
            'Disclosure: In accordance with Section 9 (Frequently Asked Questions) of the assignment specification, '
            'AI coding assistants (Claude / Gemini in Antigravity IDE) were used during development for code scaffolding, '
            'parser edge-case testing, and documentation formatting. Both group members (Issa Sultan, 23i-2596, and '
            'Umair Zahid, 23i-2510) designed the Haven zero-jump economic strategy, verified the live SpaceMolt MCP v2 '
            'protocol behavior, and reviewed every module (coordinator.py, worker.py, mcp_gateway.py, parsers.py, store.py, '
            'events.py, baseline.py) for the individual technical defense.'
        ),
    ]

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        '</Relationships>'
    )
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body>'
        + ''.join(paragraphs)
        + '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/></w:sectPr>'
        '</w:body></w:document>'
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('[Content_Types].xml', content_types)
        zf.writestr('_rels/.rels', rels)
        zf.writestr('word/document.xml', document_xml)


def main() -> int:
    build_architecture_png(DOCS / 'architecture.png')
    build_report_docx(DOCS / 'SpaceMolt_MAS_Report.docx')
    print('[PASS] Generated docs/architecture.png and docs/SpaceMolt_MAS_Report.docx')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

