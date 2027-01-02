"""Real 2.3.6 -> 2.3.7 `clover update` on a hosted Mac, then the one-password check. Throwaway machine and keychain only."""
import base64, json, os, plistlib, re, shutil, sqlite3, subprocess as sp, sys, tempfile, time, urllib.request, uuid
from pathlib import Path
import yaml

BASE, TARGET = 'bb6c251aec8bbc9909c0c99f3104f686a959c0d2', '1d0f28ea9771508a98ace5b6b1a5539c8174732d'
OLD_SHA, NEW_SHA = '0c8b832e8d95a2484879889a961d8f41f5392f16bd2897e50e6adcb830192d6e', '943b38a15e7bdcb331aa1469661bc40cf7c44925f93355cbb615fa24d5654837'
FEED = 'http://127.0.0.1:19457'; HERE = Path(__file__).resolve().parent; HOME = Path.home()
ROOT = HOME / 'upgrade237'; FEEDDIR = ROOT / 'feed'; EV = ROOT / 'evidence'; REPO = ROOT / 'engine.git'
CH = HOME / '.clover'; INST = CH / 'clover-c1'; EXE = INST / 'venv/bin/clover'; HD = HOME / '.clover-desktop'; DB = HD / 'clover.db'
SVC = 'ca.cloverai.clover.credentials'; AGENT = 'ca.cloverai.clover.host'; KC = os.environ['TEST_KEYCHAIN']; KPW = os.environ['TEST_KEYCHAIN_PW']
os.environ['CLOVER_CLOUD'] = 'off'


def say(*a): print(time.strftime('%T'), *a, flush=True)


def need(ok, what):
    say('PASS' if ok else 'FAIL', what)
    if not ok: raise SystemExit(1)


def run(*args, check=True, timeout=900, quiet=False):
    with tempfile.TemporaryFile() as f:
        r = sp.run([str(x) for x in args], stdout=f, stderr=sp.STDOUT, stdin=sp.DEVNULL, timeout=timeout, cwd=HOME)
        f.seek(0); out = f.read().decode('utf-8', 'replace').strip()
    say('$', Path(str(args[0])).name, *([] if quiet else args[1:]), '->', r.returncode, '' if quiet else out[-1500:])
    if check and r.returncode: raise RuntimeError(f'command failed: {Path(str(args[0])).name}')
    return r.returncode, out


def wait(fn, secs, what):
    end = time.time() + secs; err = None
    while time.time() < end:
        try:
            v = fn()
            if v: return v
        except Exception as e: err = e
        time.sleep(2)
    raise RuntimeError(f'timed out waiting for {what} ({err})')


def health(): return json.load(urllib.request.urlopen('http://127.0.0.1:19222/health', timeout=5))


def api(method, body):
    q = urllib.request.Request(f'http://127.0.0.1:19222/api/{method}', json.dumps(body).encode(),
                               {'Authorization': 'Bearer ' + (HD / 'token').read_text().strip(), 'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(q, timeout=150))


def sql(q, *a, write=False):
    db = sqlite3.connect(DB.as_uri() + ('' if write else '?mode=ro'), uri=True, timeout=20)
    try:
        r = db.execute(q, a).fetchall(); db.commit(); return r
    finally: db.close()


def kv(k):
    r = sql('select v from kv where k=?', k); return r[0][0] if r else None


def rows(): return sql('select seq, bot_id, kind, data from entries order by seq')


def chat(bots, word):
    for name, bot in bots.items():
        t = f'{word} in {name}'
        api('send', {'botId': bot, 'text': f'Reply with exactly: {t}', 'clientNonce': str(uuid.uuid4())})
        wait(lambda: [r for r in rows() if r[1] == bot and r[2] == 'agent' and t in r[3]], 240, f'reply from {name}'); say('reply', name, 'ok')


def app():
    for p in (Path('/Applications/Clover.app'), HOME / 'Applications/Clover.app'):
        if p.exists(): return p
    raise RuntimeError('no Clover.app')


def version(): return plistlib.loads((app() / 'Contents/Info.plist').read_bytes())['CFBundleShortVersionString']


def host_bin(): return app() / 'Contents/Resources/clover-host'


def agent(what):
    plist = HOME / f'Library/LaunchAgents/{AGENT}.plist'
    if what == 'stop':
        run('launchctl', 'bootout', f'gui/{os.getuid()}/{AGENT}', check=False); time.sleep(4)
    else:
        run('launchctl', 'bootstrap', f'gui/{os.getuid()}', plist, check=False); wait(health, 120, 'host')


def configure(feed):
    f = CH / 'config.yaml'; c = (yaml.safe_load(f.read_text()) if f.exists() else {}) or {}
    c['model'] = {'provider': 'custom', 'default': 'stand-in', 'base_url': FEED + '/v1', 'api_key': 'none', 'api_mode': 'chat_completions', 'context_length': 200000}
    if feed: c['updates'] = {**(c.get('updates') or {}), 'desktop_feed_url': FEED}
    f.write_text(yaml.safe_dump(c, sort_keys=False))


def access():
    """Asks the host to read the key, like the app's own Allow button, and says what it found."""
    try: r = api('allowCredentialAccess', {})
    except Exception as e: r = {'error': str(e)}
    say('credential access', r, 'health says', health().get('credentials')); return r.get('access')


def reset_legacy(id):
    sql("insert into kv(k,v) values('vault.id',?) on conflict(k) do update set v=excluded.v", id, write=True)
    sql("delete from kv where k='vault.signed_id'", write=True)


def main():
    EV.mkdir(parents=True, exist_ok=True)
    sp.Popen([sys.executable, str(HERE / 'ai.py'), str(FEEDDIR)], stdout=open(EV / 'feed.log', 'w'), stderr=sp.STDOUT, stdin=sp.DEVNULL); time.sleep(3)
    configure(False); run('git', '-C', INST, 'checkout', '-q', '-B', 'main', BASE)
    if not any(p.exists() for p in (Path('/Applications/Clover.app'), HOME / 'Applications/Clover.app')):
        for _ in range(4):
            if run(EXE, 'desktop', '--install', '--release', 'v2.3.6', check=False)[0] == 0: break
            time.sleep(45)
    os.environ.pop('GH_TOKEN', None)  # only for fetching public 2.3.6 past the shared runners' rate limit
    rec = json.loads((CH / 'desktop/swap-receipt.json').read_text())
    need(version() == '2.3.6' and rec['sha256'] == OLD_SHA, f"starts on the public 2.3.6 app ({rec['version']}, {rec['sha256'][:8]})")
    if not wait(lambda: True, 1, '') or run('pgrep', '-f', 'Clover.app/Contents/MacOS/Clover', check=False)[0]: run('open', app())
    wait(health, 240, '2.3.6 host'); say('health', health())

    # A key saved the way early versions left it: an item this Clover is not on the access list of.
    agent('stop'); old_id = str(uuid.uuid4()); key = base64.b64encode(os.urandom(32)).decode("ascii")  # 2.3.6 can read this format
    reset_legacy(old_id)
    run('security', 'add-generic-password', '-a', old_id, '-s', SVC, '-w', key, KC, quiet=True)
    agent('start')
    need(access() == 'needsApproval', '2.3.6 is refused by the old item (so this test can see a password prompt)')

    grant(old_id, key, host_bin()); agent('stop'); agent('start')
    need(access() == 'open', '2.3.6 opens the key once allowed'); need(kv('vault.id') != old_id and kv('vault.id') == kv('vault.signed_id'), '2.3.6 migrates the granted legacy item')
    agent('stop'); reset_legacy(old_id); ungrant(old_id, key); agent('start')
    need(access() == 'needsApproval', '2.3.6 is refused again after the access is gone, as users saw')
    grant(old_id, key, host_bin()); agent('stop'); agent('start'); need(access() == 'open', 'open again, to seed chats')

    bots = {n: api('createBot', {'name': n, 'backend': 'clover'})['bot']['id'] for n in ('Kiwi', 'Nova')}
    nova = CH / 'profiles/nova'; wait(nova.is_dir, 120, 'profile nova'); shutil.copy(CH / 'config.yaml', nova / 'config.yaml')
    chat(bots, 'Saved'); time.sleep(10); kept = rows(); say('kept rows', len(kept))
    # Restore a still-pending legacy item after seeding chats with the same key.
    agent('stop'); reset_legacy(old_id); ungrant(old_id, key); agent('start')
    need(access() == 'needsApproval', '2.3.6 starts the update with approval still pending')

    configure(True); run('git', 'clone', '-q', '--bare', os.environ['SRC_REPO'], REPO)
    run('git', '-C', REPO, 'update-ref', 'refs/heads/main', TARGET); run('git', '-C', REPO, 'symbolic-ref', 'HEAD', 'refs/heads/main')
    run('git', '-C', INST, 'remote', 'set-url', 'origin', REPO.as_uri())
    say('UPDATE STARTS, app open'); t = time.time()
    with (EV / 'terminal.log').open('wb') as f:
        rc = sp.run([str(EXE), 'update'], cwd=HOME, stdout=f, stderr=sp.STDOUT, stdin=sp.DEVNULL, timeout=1500).returncode
    print((EV / 'terminal.log').read_text(errors='replace')[-3500:]); say('update exit', rc, round((time.time() - t) / 60, 1), 'min')
    need(rc == 0, 'clover update finished'); need(run('git', '-C', INST, 'rev-parse', 'HEAD')[1] == TARGET, 'engine is the release commit')
    rec = json.loads((CH / 'desktop/swap-receipt.json').read_text())
    need(version() == '2.3.7' and rec['sha256'] == NEW_SHA, f"app is the exact 2.3.7 package ({rec['sha256'][:8]})")
    wait(health, 240, '2.3.7 host'); say('health', health())
    wait(lambda: run('pgrep', '-f', 'Clover.app/Contents/MacOS/Clover', check=False)[0] == 0, 120, 'the window app'); need(True, 'app is open again by itself')
    run('codesign', '--verify', '--deep', '--strict', app()); run('spctl', '--assess', '--type', 'execute', '-v', app())
    run('screencapture', '-x', EV / 'after-update.png', check=False)
    now = {r[0]: r for r in rows()}; need(all(now.get(r[0]) == r for r in kept), f'all {len(kept)} saved rows are unchanged')

    need(access() == 'needsApproval', 'PROMPT 1: 2.3.7 has to ask for the old item')
    grant(old_id, key, host_bin()); agent('stop'); agent('start')  # what Always Allow does
    need(access() == 'open', 'open after that one approval')
    new_id = kv('vault.id'); need(new_id != old_id and kv('vault.signed_id') == new_id, 'the key moved to its own new item')
    ungrant(old_id, key)
    agent('stop'); agent('start'); need(access() == 'open', 'NO PROMPT after a restart')
    chat(bots, 'Works')

    # A different release signed by us (the 2.3.6 program, another build of the same signer) stands in for the next update.
    agent('stop'); other = ROOT / 'other'; run('unzip', '-q', ROOT / 'old.zip', '-d', other)
    b = other / 'Clover.app/Contents/Resources/clover-host'
    p = sp.Popen([str(b), 'serve', '--port', '19222'], stdout=open(EV / 'other-host.log', 'w'), stderr=sp.STDOUT, stdin=sp.DEVNULL, cwd=HOME)
    wait(health, 120, 'other release host'); ok = access() == 'open'; p.terminate(); p.wait(30)
    need(ok, 'NO PROMPT for a different signed build (the next update)')
    agent('start'); need(access() == 'open', 'back on 2.3.7, still no prompt'); say('ALL PASS')


def drop(i): run('security', 'delete-generic-password', '-a', i, '-s', SVC, KC, check=False, quiet=True)


def grant(i, key, b):
    """The state Always Allow leaves: the host is on the item's access list and its team in the partition list."""
    drop(i); run('security', 'add-generic-password', '-a', i, '-s', SVC, '-w', key, '-T', b, KC, quiet=True)
    run('security', 'set-generic-password-partition-list', '-S', 'teamid:8H23UD9FF4,apple-tool:', '-a', i, '-s', SVC, '-k', KPW, KC, quiet=True)


def ungrant(i, key): drop(i); run('security', 'add-generic-password', '-a', i, '-s', SVC, '-w', key, KC, quiet=True)


if __name__ == '__main__': main()
