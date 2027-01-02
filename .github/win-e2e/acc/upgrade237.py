"""Guest-only 2.3.6 -> 2.3.7 acceptance. Default is offline package preflight."""
import argparse
import base64
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import subprocess as sp
import sys
import time
import urllib.request
import zipfile

BASE = 'bb6c251aec8bbc9909c0c99f3104f686a959c0d2'
TARGET = '1d0f28ea9771508a98ace5b6b1a5539c8174732d'
DESKTOP = 'e5fcb5cc3472d1385eaec5164e181f115967c680'
FEED = 'http://127.0.0.1:19457'
PACKAGE = 'clover-desktop-2.3.7-windows-x64.zip'


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def digest(f):
    return hashlib.file_digest(f, 'sha256').hexdigest()


def version(f):
    header = f.read(16)
    _, header_size, _, n = struct.unpack('<4I', header)
    require(0 < n <= 32 * 1024 * 1024 and header_size >= n + 8, 'invalid ASAR header')
    entry = json.loads(f.read(n))['files']['package.json']
    require(0 < entry['size'] <= 2**20 and int(entry['offset']) >= 0, 'invalid package metadata')
    f.seek(8 + header_size + int(entry['offset']))
    return json.loads(f.read(entry['size']))['version']


def package_gate(a):
    require(a.desktop_commit == DESKTOP, 'wrong desktop build commit from handoff')
    require(re.fullmatch('[a-f0-9]{64}', a.sha256), 'expected full SHA-256 from handoff')
    require(a.package.name == PACKAGE, 'wrong package filename')
    with a.package.open('rb') as f:
        require(digest(f) == a.sha256, 'candidate package checksum mismatch')
        f.seek(0)
        with zipfile.ZipFile(f) as z:
            require('Clover/Clover.exe' in z.namelist(), 'candidate missing Windows executable')
            with z.open('Clover/resources/app.asar') as app:
                require(version(app) == '2.3.7', 'candidate desktop version mismatch')


def checked(*args):
    r = sp.run([str(x) for x in args], capture_output=True, text=True,
               encoding='utf-8', errors='replace', timeout=30, stdin=sp.DEVNULL)
    require(r.returncode == 0, f'{args[0]} probe failed ({r.returncode}): {r.stderr.strip()}')
    return r.stdout.strip()


def stable(sample, seconds, budget):
    deadline = time.monotonic() + budget
    last, since = None, time.monotonic()
    while time.monotonic() < deadline:
        value = sample()
        now = time.monotonic()
        if value is None or last != value:
            last, since = value, now
        elif now - since >= seconds and now < deadline:
            return value
        time.sleep(1)
    raise RuntimeError(f'no stable observation for {seconds}s')


def stamp(value):
    t = dt.datetime.fromisoformat(value)
    require(t.tzinfo is not None, 'receipt timestamp has no timezone')
    return t.timestamp()


def fresh_terminal(r, old, launch, now):
    started = r.get('started_at')
    if not started or started == old or r.get('outcome') == 'running':
        return False
    require(r.get('schema') == 1 and 'update' in r.get('argv', []), 'unexpected receipt type')
    require(launch <= stamp(started) <= stamp(r['finished_at']) <= now + 2,
            'terminal receipt timestamps are outside this launch')
    return True


def feed_gate(a):
    # Use the same loopback feed as the product. Do not accept redirected assets.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    def get(path):
        return opener.open(FEED + path, timeout=15)
    with get('/releases/latest') as r:
        rel = json.load(r)
    require(rel['tag_name'] == 'v2.3.7', 'feed release mismatch')
    assets = {item['name']: item['url'] for item in rel['assets']}
    manifest_bytes = signature = b''
    for name in ('desktop-manifest.json', 'desktop-manifest.json.sig', PACKAGE):
        path = '/a/' + name
        require(assets.get(name) == FEED + path, f'incorrect feed asset URL: {name}')
        with get(path) as r:
            if name == PACKAGE:
                require(digest(r) == a.sha256, 'served package checksum mismatch')
            elif name.endswith('.sig'):
                signature = r.read(1024)
            else:
                manifest_bytes = r.read(1024 * 1024)
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    key = Ed25519PublicKey.from_public_bytes(base64.b64decode('7RkIyHdyUtdiOfPHNKkwEpmMO1r7eipmfxVj/gaFkVM='))
    key.verify(base64.b64decode(signature.strip(), validate=True), manifest_bytes)
    manifest = json.loads(manifest_bytes)
    entry = manifest.get('assets', {}).get('windows-x64', {})
    require(manifest.get('schema') == 1 and str(manifest.get('version')) == '2.3.7' and
            entry.get('name') == PACKAGE and entry.get('sha256') == a.sha256 and
            entry.get('size') == a.package.stat().st_size,
            'signed feed manifest does not pin candidate Windows package')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def run_guest(a):
    require(os.name == 'nt', 'execution requires Windows')
    require(a.confirm_clean_copy and a.engine_repo and a.evidence,
            'execution requires a verified disposable copy, local engine repo and new evidence path')
    import psutil
    import yaml
    la = Path(os.environ['LOCALAPPDATA']).resolve()
    home = la / 'clover'
    install = home / 'clover-c1'
    app = la / 'Programs/Clover Desktop'
    for path in (sys.executable, psutil.__file__, yaml.__file__):
        require(not Path(path).resolve().is_relative_to(install.resolve()), 'observer must be outside product tree')
    require(not os.environ.get('CLOVER_HOME'), 'run with default CLOVER_HOME')
    a.evidence.mkdir(parents=True, exist_ok=False)
    with (a.evidence / 'harness.log').open('x', encoding='utf-8') as log:
        def say(*items):
            print(*items, file=log, flush=True)
            print(*items, flush=True)

        def git(*args):
            return checked('git', '-C', install, *args)

        def app_version(expected):
            with (app / 'resources/app.asar').open('rb') as f:
                require(version(f) == expected, f'installed desktop is not {expected}')

        def closed():
            cmd = """$ErrorActionPreference='Stop'; Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and ($_.Name -match '^(Clover|clover-hostw?|clover-desktop)\\.exe$' -or $_.CommandLine -match 'windows_app_keeper|clover_cli\\.main.*\\sacp(?:\\s|$)') } | Select-Object ProcessId,Name,ExecutablePath | ConvertTo-Json -Compress"""
            require(not checked('powershell.exe', '-NoProfile', '-NonInteractive', '-Command', cmd),
                    'desktop, host, ACP or pending app keeper is running')
            require(not (home / 'desktop/app-paused.json').exists(), 'app pause marker exists')

        def health():
            try:
                with urllib.request.urlopen('http://127.0.0.1:19222/health', timeout=5) as r:
                    return r.status == 200
            except OSError:
                return False

        def app_running():
            names = set()
            for proc in psutil.process_iter(['exe']):
                exe = proc.info['exe']
                if exe and Path(exe).is_relative_to(app):
                    names.add(Path(exe).name.lower())
            return {'clover.exe', 'clover-hostw.exe'} <= names and health()

        def baseline_app():
            if a.app_open:
                require(app_running(), 'the app is not open before the update')
            else:
                closed()

        def gateway_sample(sha):
            result = {}
            try:
                for name, h in [('main', home), ('nova', home / 'profiles/nova')]:
                    state = json.loads((h / 'gateway_state.json').read_text(encoding='utf-8'))
                    raw = (h / 'gateway.pid').read_text(encoding='utf-8').strip()
                    pid = int(json.loads(raw)['pid']) if raw.startswith('{') else int(raw)
                    if pid <= 0 or state.get('pid') != pid or state.get('code_sha') not in (sha, sha[:8]):
                        return None
                    proc = psutil.Process(pid)
                    env = proc.environ()
                    if not env.get('CLOVER_HOME') or Path(env['CLOVER_HOME']).resolve() != h.resolve():
                        return None
                    if not re.search(r'\bgateway\s+run\b', ' '.join(proc.cmdline()), re.I):
                        return None
                    result[name] = (pid, proc.create_time(), str(h), state['code_sha'])
                return result if result['main'][0] != result['nova'][0] else None
            except (OSError, ValueError, KeyError, psutil.NoSuchProcess):
                return None

        def chats():
            db = Path.home() / '.clover-desktop/clover.db'
            with sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=3) as con:
                return con.execute('select seq, bot_id, kind, data from entries order by seq').fetchall()

        def receipt():
            f = home / 'logs/update_receipts/latest.json'
            try:
                return json.loads(f.read_text(encoding='utf-8'))
            except FileNotFoundError:
                return {}

        try:
            require(git('rev-parse', 'HEAD') == BASE and git('branch', '--show-current') == 'main',
                    'wrong starting engine or branch')
            require(not git('status', '--porcelain'), 'starting checkout is dirty')
            repo = a.engine_repo.resolve(strict=True)
            require(repo.is_dir() and repo.drive == install.drive and not str(repo).startswith('\\\\'),
                    'candidate Git repository must be on the local install drive')

            def sources():
                require(git('remote', 'get-url', 'origin') == repo.as_uri(), 'origin is not the isolated repository')
                require(git('ls-remote', '--exit-code', 'origin', 'refs/heads/main') ==
                        TARGET + '\trefs/heads/main', 'isolated upstream does not offer the exact engine')
                cfg = yaml.safe_load((home / 'config.yaml').read_text(encoding='utf-8'))
                require(cfg['updates']['desktop_feed_url'] == FEED, 'desktop feed is not pinned to loopback')
                feed_gate(a)

            app_version('2.3.6')
            baseline_app()
            before = stable(lambda: gateway_sample(BASE), 60, 180)
            say('baseline gateways', before)
            kept = stable(chats, 15, 90)
            for kind in ('user', 'agent'):
                require(any(row[2] == kind for row in kept), f'no saved {kind} chat entries')
            (a.evidence / 'baseline-chats.json').write_text(json.dumps(kept, default=str), encoding='utf-8')
            sources()
            baseline_app()
            require(gateway_sample(BASE) == before and chats() == kept, 'baseline changed during preflight')
            old = receipt()
            require(not old or (old.get('outcome') in ('success', 'partial', 'failed') and old.get('started_at')),
                    'existing receipt is not terminal')
            require(not (home / '.clover-update-in-progress').exists(), 'update already in progress')
            launch, start = time.time(), time.monotonic()
            if old:
                require(stamp(old['started_at']) < launch, 'old receipt is ahead of guest clock')
            if a.from_chat:
                a.irc_trigger.touch()
                say(time.strftime('%T'), 'UPDATE STARTS: sent /update from chat')
                rc, limit = 0, 1800
            else:
                say(time.strftime('%T'), 'UPDATE STARTS: clover update')
                with (a.evidence / 'terminal.log').open('xb') as f:
                    rc = sp.run([str(install / 'venv/Scripts/clover.exe'), 'update'], cwd=Path.home(),
                                stdout=f, stderr=sp.STDOUT, stdin=sp.DEVNULL, timeout=1500).returncode
                say('launcher exit', rc)
                limit = 780
            deadline = time.monotonic() + limit
            while time.monotonic() < deadline:
                now = time.time()
                require(abs((now - launch) - (time.monotonic() - start)) <= 5, 'guest clock jumped')
                r = receipt()
                if fresh_terminal(r, old.get('started_at'), launch, now):
                    (a.evidence / 'terminal-receipt.json').write_text(json.dumps(r, indent=2), encoding='utf-8')
                    break
                time.sleep(2)
            else:
                raise RuntimeError('no fresh terminal receipt before deadline')
            say(time.strftime('%T'), 'UPDATE RECEIPT FINAL:', r['outcome'])
            say('update minutes (launch to receipt)', round((stamp(r['finished_at']) - launch) / 60, 2))
            if a.from_chat:
                ending = re.compile(r'Clover update (finished|failed|timed out|did not complete)', re.I)

                def endings():
                    lines = a.irc_log.read_text(encoding='utf-8', errors='replace').splitlines()
                    return [x for x in lines if ' << PRIVMSG ' in x and ending.search(x)]

                end = time.monotonic() + 600
                while time.monotonic() < end and not endings():
                    time.sleep(2)
                time.sleep(150)  # a second ending message must have time to show up
                got = endings()
                say('chat ending messages', got)
                require(len(got) == 1, f'chat got {len(got)} ending messages, expected exactly one')
                require(('update finished' in got[0].lower()) == (r['outcome'] == 'success'),
                        'chat ending message does not match the receipt')
            require(rc == 0 and r['outcome'] == 'success', f'launcher/receipt failed: {rc}/{r["outcome"]}')
            require(git('rev-parse', 'HEAD') == TARGET, 'installed engine mismatch')
            app_version('2.3.7')
            if a.app_open:
                end = time.monotonic() + 240
                while time.monotonic() < end and not app_running():
                    time.sleep(2)
                require(app_running(), 'the app did not come back by itself')
                require(not (home / 'desktop/app-paused.json').exists(), 'app pause marker left behind')
                say('app and host are running again')
            after = stable(lambda: gateway_sample(TARGET), 60, 300)
            say('candidate gateways', after)
            require(all(after[k][:2] != before[k][:2] for k in before), 'a baseline gateway did not restart')
            now = {row[0]: row for row in stable(chats, 15, 120)}
            require(all(now.get(row[0]) == row for row in kept), 'saved chat entries changed or disappeared')
            require(gateway_sample(TARGET) == after and git('rev-parse', 'HEAD') == TARGET, 'candidate changed during final checks')
            say('PASS: pinned engine, desktop 2.3.7, fresh receipt, restarted gateways and retained chats')
        except Exception:
            import traceback
            say(traceback.format_exc())
            raise


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--package', required=True, type=Path)
    p.add_argument('--sha256', required=True)
    p.add_argument('--desktop-commit', required=True)
    p.add_argument('--execute', action='store_true')
    p.add_argument('--confirm-clean-copy', action='store_true')
    p.add_argument('--engine-repo', type=Path)
    p.add_argument('--evidence', type=Path)
    p.add_argument('--app-open', action='store_true')
    p.add_argument('--from-chat', action='store_true')
    p.add_argument('--irc-trigger', type=Path)
    p.add_argument('--irc-log', type=Path)
    a = p.parse_args()
    package_gate(a)
    print('Candidate package identity and version verified', flush=True)
    if a.execute:
        run_guest(a)


if __name__ == '__main__':
    main()
