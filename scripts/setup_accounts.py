"""One-time private setup: register all four pilots and save the Groq key.

Run from the project folder:
    .venv\\Scripts\\python.exe -m scripts.setup_accounts

* Asks for the SpaceMolt registration code ONCE (hidden input) and registers
  the practice pilots and the two graded pilots, skipping any pilot whose
  password is already stored in Windows Credential Manager.
* Never retries a registration whose result is unclear (that could create a
  duplicate account); it stops and tells you instead.
* Asks for a Groq API key (hidden input, Enter to skip), checks it with a
  free model-list call (no tokens used) and writes it into .env.
Nothing secret is printed or logged.
"""
from __future__ import annotations

import getpass
import json
import re
import sys
from pathlib import Path

import keyring

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'examples'))
from pilot_setup import APIClient, VAULT, first_field  # noqa: E402

DEFAULT_PILOTS = ['AI26-G2596-PA', 'AI26-G2596-PB', 'AI26-G2596-A', 'AI26-G2596-B']


def pilot_names() -> list[str]:
    cfg = ROOT / 'config.json'
    if cfg.exists():
        data = json.loads(cfg.read_text(encoding='utf-8'))
        names = list(data.get('practice_pilots', [])) + list(data.get('graded_pilots', []))
        if names:
            return names
    return DEFAULT_PILOTS


def register_all() -> None:
    names = pilot_names()
    todo = [n for n in names if not keyring.get_password(VAULT, n)]
    for n in names:
        if n not in todo:
            print(f'[SKIP] {n}: already registered (password found in Credential Manager)')
    if not todo:
        return
    print('\nPilots to create:', ', '.join(todo))
    code = getpass.getpass('SpaceMolt registration code (hidden, then Enter): ').strip().strip('`').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,}', code):
        raise SystemExit('That does not look like a registration code. Nothing was created.')
    for name in todo:
        try:
            client = APIClient()
            data = client.action('spacemolt_auth', 'register',
                                 {'username': name, 'empire': 'nebula', 'registration_code': code})
        except RuntimeError as e:
            msg = str(e)
            print(f'[FAIL] {name}: {msg}')
            if 'HTTP 5' in msg or 'Non-JSON' in msg:
                print('       Server problem: stopping so we never create a duplicate. Tell Claude this message.')
                break
            continue  # clear refusal (e.g. name taken) -> safe to continue with the next pilot
        except Exception as e:  # network timeout etc.: outcome unknown
            print(f'[STOP] {name}: no clear answer from the server ({type(e).__name__}).')
            print('       It may or may not exist now. Not retrying. Tell Claude this message.')
            break
        password = first_field(data, {'password', 'generated_password', 'player_password'})
        if not password:
            print(f'[STOP] {name}: registered but no password came back. Not retrying. Tell Claude.')
            break
        keyring.set_password(VAULT, name, password)
        ok = keyring.get_password(VAULT, name) == password
        print(f'[PASS] Registered {name} (nebula); password saved to Credential Manager' + ('' if ok else ' [VERIFY FAILED]'))
    code = ''


def save_groq_key() -> None:
    env = ROOT / '.env'
    text = env.read_text(encoding='utf-8') if env.exists() else ''
    if re.search(r'^GROQ_API_KEY=\S+', text, flags=re.M):
        print('[SKIP] Groq key already present in .env')
        return
    key = getpass.getpass('\nGroq API key (hidden, then Enter; or just Enter to skip): ').strip()
    if not key:
        print('[SKIP] No Groq key entered. Add it later by running this script again.')
        return
    try:
        from groq import Groq
        Groq(api_key=key).models.list()  # free call, uses no tokens
        print('[PASS] Groq key works')
    except Exception as e:
        print(f'[WARN] Groq key check failed ({type(e).__name__}); saving it anyway, Claude will re-check.')
    if re.search(r'^GROQ_API_KEY=.*$', text, flags=re.M):
        text = re.sub(r'^GROQ_API_KEY=.*$', 'GROQ_API_KEY=' + key, text, flags=re.M)
    else:
        text = text.rstrip('\n') + '\nGROQ_API_KEY=' + key + '\n'
    env.write_text(text, encoding='utf-8')
    print('[PASS] Groq key saved to .env (this file is never submitted)')


if __name__ == '__main__':
    register_all()
    save_groq_key()
    print('\nSetup finished. Tell Claude "done".')
