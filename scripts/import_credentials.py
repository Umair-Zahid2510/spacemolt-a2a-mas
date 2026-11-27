"""Store or check SpaceMolt pilot passwords in Windows Credential Manager."""
from __future__ import annotations

import argparse
import getpass
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # allow `python scripts\import_credentials.py`

import keyring

from mas.settings import config, pilots


def target_pilots(mode: str, pilot: str | None = None) -> list[str]:
    names = pilots(mode)
    if pilot is None:
        return names
    if pilot not in names:
        raise ValueError(f'Pilot {pilot!r} is not configured for mode {mode!r}')
    return [pilot]


def check_credentials(names: list[str], vault: str, kr=None) -> int:
    if kr is None:
        kr = keyring
    missing = 0
    for name in names:
        try:
            present = bool(kr.get_password(vault, name))
        except Exception as e:
            print(f'{name}: keyring error ({type(e).__name__})')
            return 1
        print(f'{name}: {"OK" if present else "MISSING"}')
        if not present:
            missing += 1
    return 1 if missing else 0


def import_credentials(names: list[str], vault: str, kr=None, prompt_fn=None) -> int:
    if kr is None:
        kr = keyring
    if prompt_fn is None:
        prompt_fn = getpass.getpass
    for name in names:
        try:
            existing = bool(kr.get_password(vault, name))
        except Exception as e:
            print(f'{name}: keyring error ({type(e).__name__})')
            return 1
        hint = 'keep existing' if existing else 'skip'
        try:
            pw = prompt_fn(f'Password for {name} (hidden, Enter to {hint}): ').strip()
        except (EOFError, KeyboardInterrupt):
            print('\nAborted; remaining pilots unchanged.')
            return 1
        if not pw:
            print(f'{name}: {"kept existing" if existing else "skipped"}')
            continue
        try:
            kr.set_password(vault, name, pw)
            ok = kr.get_password(vault, name) == pw
        except Exception as e:
            print(f'{name}: keyring error ({type(e).__name__})')
            return 1
        finally:
            pw = ''
        if not ok:
            print(f'{name}: verify failed')
            return 1
        print(f'{name}: saved')
    return 0


class _MemKeyring:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.data[(service, username)] = password


def run_self_test() -> int:
    vault = config()['keyring_vault']
    assert vault == 'spacemolt-course-test'
    assert target_pilots('practice') == ['AI26-G2596-PA', 'AI26-G2596-PB']
    assert target_pilots('graded') == ['AI26-G2596-A', 'AI26-G2596-B']
    try:
        target_pilots('practice', 'AI26-G2596-A')
        raise AssertionError('Cross-mode pilot must be rejected')
    except ValueError:
        pass

    mem = _MemKeyring()
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert check_credentials(['AI26-G2596-PA', 'AI26-G2596-PB'], vault, kr=mem) == 1
        answers = iter(['mock-secret-pa', '   '])
        assert import_credentials(['AI26-G2596-PA', 'AI26-G2596-PB'], vault, kr=mem, prompt_fn=lambda _: next(answers)) == 0
        assert mem.get_password(vault, 'AI26-G2596-PA') == 'mock-secret-pa'
        assert mem.get_password(vault, 'AI26-G2596-PB') is None
        answers2 = iter(['', 'mock-secret-pb'])
        assert import_credentials(['AI26-G2596-PA', 'AI26-G2596-PB'], vault, kr=mem, prompt_fn=lambda _: next(answers2)) == 0
        assert mem.get_password(vault, 'AI26-G2596-PA') == 'mock-secret-pa'
        assert mem.get_password(vault, 'AI26-G2596-PB') == 'mock-secret-pb'
        assert check_credentials(['AI26-G2596-PA', 'AI26-G2596-PB'], vault, kr=mem) == 0
        for exc in (EOFError, KeyboardInterrupt):
            def _abort(_: str, e=exc) -> str:
                raise e
            assert import_credentials(['AI26-G2596-PA'], vault, kr=mem, prompt_fn=_abort) == 1
        assert mem.get_password(vault, 'AI26-G2596-PA') == 'mock-secret-pa'
    out = buf.getvalue()
    assert 'AI26-G2596-PA: MISSING' in out and 'AI26-G2596-PA: OK' in out
    assert 'mock-secret-pa' not in out and 'mock-secret-pb' not in out

    # Verify late-bound patching of keyring and getpass.getpass works through main()
    orig_kr, orig_gp = keyring, getpass.getpass
    mem2 = _MemKeyring()
    buf2 = io.StringIO()
    globals()['keyring'] = mem2
    getpass.getpass = lambda _: 'patched-secret'
    try:
        with redirect_stdout(buf2):
            assert main(['--check']) == 1
            assert main(['--pilot', 'AI26-G2596-PA']) == 0
            assert main(['--pilot', 'AI26-G2596-PA', '--check']) == 0
    finally:
        globals()['keyring'] = orig_kr
        getpass.getpass = orig_gp
    assert mem2.get_password(vault, 'AI26-G2596-PA') == 'patched-secret'
    assert 'patched-secret' not in buf2.getvalue()

    print('SELF-TEST PASS')
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Store or check SpaceMolt pilot passwords in Windows Credential Manager.')
    parser.add_argument('--mode', choices=('practice', 'graded'), default='practice',
                        help='Pilot set to target (default: practice)')
    parser.add_argument('--pilot', help='Optional single pilot ID within the selected mode')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--check', action='store_true', help='Check credential presence (OK/MISSING) without modifying')
    group.add_argument('--self-test', action='store_true', help='Run isolated in-memory self-test')
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()
    try:
        names = target_pilots(args.mode, args.pilot)
    except ValueError as e:
        parser.error(str(e))
    vault = config()['keyring_vault']
    if args.check:
        return check_credentials(names, vault)
    return import_credentials(names, vault)


if __name__ == '__main__':
    raise SystemExit(main())
