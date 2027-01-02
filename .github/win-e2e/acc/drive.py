"""Build the 2.3.6 fixture with test chats on a hosted runner, then run upgrade237.py once."""
import json, os, re, sqlite3, subprocess as sp, sys, tempfile, time, urllib.request, uuid, winreg
from pathlib import Path

import psutil, yaml

LEG = os.environ['LEG']  # closed | open | chat
BASE, TARGET = 'bb6c251aec8bbc9909c0c99f3104f686a959c0d2', '1d0f28ea9771508a98ace5b6b1a5539c8174732d'
OLD_SHA = '121a1bcc85dfd7c85a5245e102303fdcfa28dfe4ffba66348fc5716a1abd4d1d'
NEW_SHA = '0b58a7836c6b20afa9c4fd997d6d196949e865010ea27d5f0353adccf6246ded'
FEED = 'http://127.0.0.1:19457'
HERE = Path(__file__).resolve().parent
ROOT = Path('C:/upgrade237'); FEEDDIR = ROOT / 'feed'; REPO = ROOT / 'engine237.git'; EV = ROOT / 'evidence'
SRC = Path(os.environ['SRC_REPO'])
LA = Path(os.environ['LOCALAPPDATA']); CH = LA / 'clover'; INST = CH / 'clover-c1'; APP = LA / 'Programs/Clover Desktop'
PY = INST / 'venv/Scripts/python.exe'; EXE = INST / 'venv/Scripts/clover.exe'
os.environ.pop('CLOVER_HOME', None)
os.environ['CLOVER_CLOUD'] = 'off'
# what a new terminal would have after install.ps1: the user's PATH additions
with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as k:
    for i in range(winreg.QueryInfoKey(k)[1]):
        name, value, _ = winreg.EnumValue(k, i)
        if name.lower() == 'path':
            os.environ['PATH'] = os.path.expandvars(value) + ';' + os.environ['PATH']
        elif name.upper() == 'CLOVER_GIT_BASH_PATH':
            os.environ[name] = value


def say(*a):
    print(time.strftime('%T'), *a, flush=True)


def run(*args, home=None, check=True, timeout=900):
    env = {**os.environ, 'CLOVER_CLOUD': 'off'}
    if home:
        env['CLOVER_HOME'] = str(home)
    # a file, not a pipe: a gateway or app started by the command would hold a pipe open forever
    with tempfile.TemporaryFile() as f:
        r = sp.run([str(x) for x in args], stdout=f, stderr=sp.STDOUT, stdin=sp.DEVNULL, timeout=timeout,
                   env=env, cwd=Path.home())
        f.seek(0)
        out = f.read().decode('utf-8', 'replace').strip()
    say('$', Path(str(args[0])).name, *args[1:], '->', r.returncode, out[-1500:])
    if check and r.returncode:
        raise RuntimeError(f'setup command failed: {args}')
    return r.returncode, out


def wait(fn, secs, what):
    end = time.time() + secs
    err = None
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception as exc:
            err = exc
        time.sleep(2)
    raise RuntimeError(f'setup: timed out waiting for {what} ({err})')


def background(log, *args):
    return sp.Popen([str(x) for x in args], stdout=open(log, 'w'), stderr=sp.STDOUT, stdin=sp.DEVNULL,
                    creationflags=0x08000000)


def api(method, body):
    tok = (Path.home() / '.clover-desktop/token').read_text().strip()
    q = urllib.request.Request(f'http://127.0.0.1:19222/api/{method}', json.dumps(body).encode(),
                               {'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(q, timeout=120))


def rows():
    db = sqlite3.connect((Path.home() / '.clover-desktop/clover.db').as_uri() + '?mode=ro', uri=True)
    try:
        return db.execute('select seq, bot_id, kind, data from entries order by seq').fetchall()
    finally:
        db.close()


def chat(bots, word):
    for name, bot in bots.items():
        text = f'{word} in {name}'
        api('send', {'botId': bot, 'text': f'Reply with exactly: {text}', 'clientNonce': str(uuid.uuid4())})
        say('sent', name, text)
        wait(lambda: [r for r in rows() if r[1] == bot and r[2] == 'agent' and text in r[3]], 240, f'reply from {name}')
        say('reply', name, 'ok')


def configure(home, feed=True):
    f = home / 'config.yaml'
    cfg = yaml.safe_load(f.read_text(encoding='utf-8')) if f.exists() else {}
    cfg = cfg or {}
    cfg['model'] = {'provider': 'custom', 'default': 'stand-in', 'base_url': FEED + '/v1', 'api_key': 'none',
                    'api_mode': 'chat_completions', 'context_length': 200000}
    if feed:
        cfg['updates'] = {**(cfg.get('updates') or {}), 'desktop_feed_url': FEED}
    f.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding='utf-8')


def gateways():
    out = []
    for h in (CH, CH / 'profiles/nova'):
        state = json.loads((h / 'gateway_state.json').read_text(encoding='utf-8'))
        raw = (h / 'gateway.pid').read_text(encoding='utf-8').strip()
        pid = int(json.loads(raw)['pid'])
        if not psutil.pid_exists(pid) or state.get('pid') != pid:
            return None
        out.append(pid)
    return out


def close_app():
    """The user quits Clover: the window, its host and the charm agents."""
    for _ in range(10):
        ours = []
        for p in psutil.process_iter(['exe', 'cmdline', 'name']):
            exe, cmd = p.info['exe'] or '', ' '.join(p.info['cmdline'] or [])
            if (exe and Path(exe).is_relative_to(APP)) or 'windows_app_keeper' in cmd or (
                    'clover' in cmd.lower() and (cmd.split()[-1:] == ['acp'] or ' acp ' in cmd)):
                ours.append(p)
        if not ours:
            return
        for p in ours:
            try:
                p.kill()
            except psutil.NoSuchProcess:
                pass
        time.sleep(2)
    raise RuntimeError('setup: app processes would not close')


def main():
    EV.mkdir(parents=True, exist_ok=True)
    background(EV / 'feed.log', sys.executable, HERE / 'ai.py', FEEDDIR)
    time.sleep(3)
    configure(CH, feed=False)  # 2.3.6 itself comes from the public release

    # start engine on branch main, like a normal install
    run('git', '-C', INST, 'checkout', '-q', '-B', 'main', BASE)

    # public 2.3.6 app, by its own installer path
    for n in range(4):
        rc, out = run(EXE, 'desktop', '--install', '--release', 'v2.3.6', check=False)
        if rc == 0 and (APP / 'Clover.exe').exists():
            break
        log = (CH / 'logs/agent.log').read_text(encoding='utf-8', errors='replace').splitlines()
        why = ([x for x in log if 'desktop swap:' in x] or [''])[-1]
        say('app install failed:', why)
        if not re.search(r'timed? ?out|connection|reset|SSL|URLError|HTTP Error (403|429|5\d\d)|rate limit|getaddrinfo', why + out, re.I):
            raise RuntimeError('setup: 2.3.6 app install failed, not a network error')
        time.sleep(60)
    receipt = json.loads((CH / 'desktop/swap-receipt.json').read_text(encoding='utf-8'))
    say('installed app', receipt['version'], receipt['sha256'])
    if receipt['version'] != '2.3.6' or receipt['sha256'] != OLD_SHA:
        raise RuntimeError('setup: wrong start app')
    configure(CH)
    wait(lambda: urllib.request.urlopen('http://127.0.0.1:19222/health', timeout=5).status == 200, 180, 'app host')

    bots = {n: api('createBot', {'name': n, 'backend': 'clover'})['bot']['id'] for n in ('Kiwi', 'Nova')}
    db = sqlite3.connect((Path.home() / '.clover-desktop/clover.db').as_uri() + '?mode=ro', uri=True)
    for i, c in db.execute('select id, config from bots').fetchall():
        c = json.loads(c)
        say('charm', c.get('name'), c.get('lead'), c.get('cloverHome'))
        bots.setdefault(c['name'], i)
    db.close()
    nova = CH / 'profiles/nova'
    wait(nova.is_dir, 120, 'profile nova')
    configure(nova)
    chat(bots, 'Saved')

    if LEG == 'chat':
        with (CH / '.env').open('a', encoding='utf-8') as f:
            f.write('\nIRC_SERVER=127.0.0.1\nIRC_PORT=6667\nIRC_USE_TLS=false\nIRC_CHANNEL=#clover\n'
                    'IRC_NICKNAME=cloverbot\nIRC_ALLOWED_USERS=ant\nGATEWAY_ALLOW_ALL_USERS=true\n')
        background(EV / 'ircd.out', sys.executable, HERE.parent / 'fake_ircd.py', EV / 'irc.log', ROOT / 'irc.trigger', '6667')

    for h in (CH, nova):
        run(EXE, 'gateway', 'install', '--start-now', '--start-on-login', home=h)
    say('gateways', wait(gateways, 240, 'both gateways'))
    if LEG == 'chat':
        wait(lambda: '<< JOIN' in (EV / 'irc.log').read_text(encoding='utf-8'), 120, 'gateway on IRC')

    run('git', 'clone', '-q', '--bare', SRC, REPO)
    run('git', '-C', REPO, 'update-ref', 'refs/heads/main', TARGET)
    run('git', '-C', REPO, 'symbolic-ref', 'HEAD', 'refs/heads/main')
    run('git', '-C', INST, 'remote', 'set-url', 'origin', REPO.as_uri())
    run('git', '-C', INST, 'status', '--porcelain')

    if LEG != 'open':
        close_app()

    cmd = [sys.executable, HERE / 'upgrade237.py', '--package', FEEDDIR / 'clover-desktop-2.3.7-windows-x64.zip',
           '--sha256', NEW_SHA, '--desktop-commit', 'e5fcb5cc3472d1385eaec5164e181f115967c680', '--engine-repo', REPO, '--evidence', EV / 'run',
           '--confirm-clean-copy', '--execute']
    if LEG == 'open':
        cmd.append('--app-open')
    if LEG == 'chat':
        cmd += ['--from-chat', '--irc-trigger', ROOT / 'irc.trigger', '--irc-log', EV / 'irc.log']
    rc = sp.run([str(x) for x in cmd], stdin=sp.DEVNULL, timeout=2700).returncode
    say('acceptance harness exit', rc)
    if rc:
        sys.exit(rc)

    # extra: the updated app answers in the old chats (opened here if the user had it closed)
    if LEG != 'open':
        run(EXE, 'desktop')
    wait(lambda: urllib.request.urlopen('http://127.0.0.1:19222/health', timeout=5).status == 200, 240, 'updated host')
    chat(bots, 'Works')
    say('PASS: updated app replies in both charms')


if __name__ == '__main__':
    main()
