"""Connect flows for WhatsApp and Signal, driven by fake bridge/signal-cli."""
import io
import json
import os
import stat
import sys
import textwrap
from pathlib import Path

import pytest

from clover_cli import gateway_connect as gc


def _script(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(body))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("CLOVER_HOME", str(h))
    for k in ("SIGNAL_HTTP_URL", "SIGNAL_ACCOUNT", "WHATSAPP_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    return h


def run(platform, home, extra=None):
    out = io.StringIO()
    rc = gc.run_connect(platform, json_mode=True, home=home, out=out, extra=extra)
    return rc, [json.loads(l) for l in out.getvalue().splitlines()]


def _fake_bridge(monkeypatch, tmp_path, script_body):
    import plugins.platforms.whatsapp.adapter as wa
    fake = _script(tmp_path / "fakebridge", script_body)
    def argv(session_dir):
        Path(session_dir).mkdir(parents=True, exist_ok=True)
        return [str(fake), str(session_dir)], str(tmp_path)
    monkeypatch.setattr(wa, "_pairing_argv", argv)


def test_unsupported_platform_message(home):
    rc, steps = run("nosuchapp", home)
    assert rc == 1
    assert steps == [{"step": "error", "text": "Nosuchapp can't be connected from the app yet"}]


def test_whatsapp_qr_refresh_and_done(home, tmp_path, monkeypatch):
    _fake_bridge(monkeypatch, tmp_path, """
        import json, sys, time
        def e(**k): print(json.dumps(k), flush=True)
        e(event="started")
        e(event="qr", qr="2@AAA,bbb,ccc,1")
        e(event="qr", qr="2@AAA,bbb,ccc,1")
        time.sleep(0.2)
        e(event="qr", qr="2@ZZZ,bbb,ccc,2")
        e(event="connected", user={"id": "15145550123:7@s.whatsapp.net", "name": "Ant"})
        time.sleep(30)
    """)
    rc, steps = run("whatsapp", home)
    assert rc == 0
    qrs = [s["data"] for s in steps if s["step"] == "qr"]
    assert qrs == ["2@AAA,bbb,ccc,1", "2@ZZZ,bbb,ccc,2"]  # refreshed, no duplicate
    assert steps[-1] == {"step": "done", "account": "+15145550123"}
    assert "WHATSAPP_ENABLED=true" in (home / ".env").read_text()


def test_whatsapp_logged_out(home, tmp_path, monkeypatch):
    _fake_bridge(monkeypatch, tmp_path, """
        import json
        print(json.dumps({"event":"error","error":"logged_out","reason":401}), flush=True)
    """)
    rc, steps = run("whatsapp", home)
    assert rc == 1 and steps[-1]["step"] == "error"
    assert "logged this device out" in steps[-1]["text"]
    assert not (home / ".env").exists()


def test_whatsapp_timeout(home, tmp_path, monkeypatch):
    _fake_bridge(monkeypatch, tmp_path, """
        import json, time
        print(json.dumps({"event":"qr","qr":"x"}), flush=True)
        time.sleep(30)
    """)
    rc, steps = run("whatsapp", home, {"timeout": 1.5})
    assert rc == 1
    assert steps[-1] == {"step": "error", "text": "WhatsApp was not linked in time. Try again."}


FAKE_SIGNAL = """
    import sys, time, os
    state = os.path.join(os.path.dirname(os.path.abspath(__file__)), "linked")
    cmd = sys.argv[1]
    if cmd == "listAccounts":
        if os.path.exists(state):
            print("Number: +15145550199")
    elif cmd == "link":
        print("sgnl://linkdevice?uuid=abc123&pub_key=Zm9v", flush=True)
        MODE
"""


def _fake_signal(tmp_path, monkeypatch, mode):
    body = FAKE_SIGNAL.replace("MODE", mode)
    exe = _script(tmp_path / "signal-cli", body)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    return exe


def test_signal_qr_and_done(home, tmp_path, monkeypatch):
    _fake_signal(tmp_path, monkeypatch,
                 'time.sleep(0.3); open(state, "w").write("1"); print("Associated with: +15145550199")')
    rc, steps = run("signal", home)
    assert rc == 0
    qr = [s for s in steps if s["step"] == "qr"]
    assert len(qr) == 1 and qr[0]["data"].startswith("sgnl://linkdevice?")
    assert steps[-1] == {"step": "done", "account": "+15145550199"}
    env = (home / ".env").read_text()
    assert "SIGNAL_ACCOUNT=+15145550199" in env and "SIGNAL_HTTP_URL=" in env


def test_signal_link_rejected(home, tmp_path, monkeypatch):
    _fake_signal(tmp_path, monkeypatch, 'print("Link request timed out"); sys.exit(1)')
    rc, steps = run("signal", home)
    assert rc == 1
    assert steps[-1]["step"] == "error" and "timed out" in steps[-1]["text"]
    assert not (home / ".env").exists()


def test_signal_not_installed(home, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    rc, steps = run("signal", home)
    assert rc == 1 and "signal-cli is not installed" in steps[-1]["text"]


def test_signal_timeout(home, tmp_path, monkeypatch):
    _fake_signal(tmp_path, monkeypatch, "time.sleep(30)")
    rc, steps = run("signal", home, {"timeout": 1.5})
    assert rc == 1 and "not linked in time" in steps[-1]["text"]


def test_cli_json_subprocess(home, tmp_path):
    env = dict(os.environ, CLOVER_HOME=str(home), PATH="/nonexistent:" + os.path.dirname(sys.executable))
    import subprocess
    r = subprocess.run([sys.executable, "-m", "clover_cli.main", "gateway", "connect", "signal", "--json"],
                       capture_output=True, text=True, env=env, timeout=120)
    lines = [json.loads(l) for l in r.stdout.splitlines() if l.startswith("{")]
    assert lines and lines[-1]["step"] == "error" and r.returncode == 1


def test_qr_renders_png(tmp_path):
    qrcode = pytest.importorskip("qrcode")
    out = Path(os.environ.get("CONNECT_QR_SHOTS", tmp_path))
    out.mkdir(parents=True, exist_ok=True)
    for name, data in (("whatsapp-qr.png", "2@AAA,bbb,ccc,1"),
                       ("signal-qr.png", "sgnl://linkdevice?uuid=abc123&pub_key=Zm9v")):
        qrcode.make(data).save(out / name)
        assert (out / name).stat().st_size > 200
