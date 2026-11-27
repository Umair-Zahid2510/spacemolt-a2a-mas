"""Build a clean submission ZIP for SpaceMolt_MAS excluding secrets, .venv, and runtime databases."""
from __future__ import annotations

import argparse
import re
import zipfile
from pathlib import Path

EXCLUDED_DIRS = frozenset({'.venv', 'venv', 'data', '__pycache__', '.git', '.pytest_cache', '.mypy_cache'})
EXCLUDED_SUFFIXES = frozenset({'.pyc', '.pyo', '.db', '.sqlite', '.sqlite3', '.db-wal', '.db-shm', '.zip'})
SECRET_PATTERNS = (
    re.compile(r'gsk_[A-Za-z0-9_-]{15,}'),
    re.compile(r'sm_sess_[A-Za-z0-9_]{8,}'),
    re.compile(r'\b[0-9a-f]{64}\b'),
)


def should_exclude(rel_parts: tuple[str, ...]) -> bool:
    if not rel_parts:
        return True
    for part in rel_parts[:-1]:
        if part in EXCLUDED_DIRS:
            return True
    leaf = rel_parts[-1]
    if leaf == '.env' or (leaf.startswith('.env.') and leaf != '.env.example'):
        return True
    for suf in EXCLUDED_SUFFIXES:
        if leaf.lower().endswith(suf):
            return True
    return False


KNOWN_TEST_DUMMIES = frozenset({
    'gsk_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345',
    'sm_sess_offline_check_1',
})


def scan_for_secrets(path: Path, rel_posix: str) -> list[str]:
    if rel_posix.endswith(('build_submission_zip.py', 'events.py', 'evidence.py', '_harness.py', 'test_m2_parsers_gateway.py')):
        return []
    try:
        text = path.read_text(encoding='utf-8')
    except (UnicodeDecodeError, OSError):
        return []
    for dummy in KNOWN_TEST_DUMMIES:
        text = text.replace(dummy, '')
    hits: list[str] = []
    for pat in SECRET_PATTERNS:
        m = pat.search(text)
        if m:
            hits.append(f'{rel_posix}: matched secret pattern {pat.pattern}')
    return hits


def build_zip(root: Path, out_zip: Path) -> Path:
    staged: list[tuple[Path, str]] = []
    violations: list[str] = []

    for fpath in sorted(root.rglob('*')):
        if not fpath.is_file():
            continue
        if fpath.resolve() == out_zip.resolve():
            continue
        rel = fpath.relative_to(root)
        if should_exclude(rel.parts):
            continue
        rel_posix = rel.as_posix()
        violations.extend(scan_for_secrets(fpath, rel_posix))
        staged.append((fpath, rel_posix))

    if violations:
        raise RuntimeError('Refusing to build submission ZIP; secret patterns detected:\n' + '\n'.join(violations))

    with zipfile.ZipFile(out_zip, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for fpath, rel_posix in staged:
            zf.write(fpath, arcname=rel_posix)
    return out_zip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Build clean SpaceMolt_MAS submission ZIP.')
    parser.add_argument('--root', default=None, help='Project root directory (defaults to script parent)')
    parser.add_argument('--out', default='SpaceMolt_MAS_AI26-G2596_submission.zip', help='Output ZIP filename')
    args = parser.parse_args(argv)

    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parents[1]
    out_zip = Path(args.out)
    if not out_zip.is_absolute():
        out_zip = root / out_zip

    try:
        built = build_zip(root, out_zip)
    except RuntimeError as exc:
        print(f'[FAIL] {exc}')
        return 1
    print(f'[PASS] Built submission archive: {built.name}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

