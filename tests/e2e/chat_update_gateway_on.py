"""Contained e2e: a Telegram user types /update while the gateway is ON.

Run only through scripts/e2e_chat_update_gateway_on.sh (bubblewrap: real home
read-only, network cut). Everything lives under /tmp inside the sandbox.

World:
  * install  = git clone of the repo under test at HEAD~0 into
               $HOME/.clover/clover-c1, origin = a local bare repo one commit
               ahead (so /update really pulls and really restarts);
  * venv     = the interpreter running this script (deps already present);
  * Telegram = a fake Bot API on 127.0.0.1 (python-telegram-bot base_url);
  * model    = a fake OpenAI-compatible server that streams slowly, so a turn
               is in flight when /update arrives;
  * desktop  = a fake signed release (same contract as CONTRACT.md) with a
               tiny app that answers on the host port and writes its window
               marker; an OLD app footprint (clover.desktop + release dir).

Pass (all must hold, checked again after a 60 s hold):
  P1 the updater pulled (install HEAD == origin tip)
  P2 desktop installed + confirmed, old launcher/build moved aside, receipt
  P3 exactly ONE `gateway run` process, and it is NOT the pre-update pid
  P4 gateway_state.json: running, restart_requested false
  P5 the in-flight turn's full reply reached the chat (not cut off)
  P6 the user saw the update result in chat
  P7 config.yaml and the session DB are untouched by the desktop step
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

REPO = Path(sys.argv[1])
OUT = Path(sys.argv[2])
HOME = Path(os.environ["HOME"])
CH = HOME / ".clover"
INSTALL = CH / "clover-c1"
LOG = OUT / "chat-update-gateway-on.log"
RESULTS: dict = {}
_lock = threading.Lock()


def log(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def git(*args, cwd=None, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0",
                               "GIT_AUTHOR_NAME": "e2e", "GIT_AUTHOR_EMAIL": "e2e@x",
                               "GIT_COMMITTER_NAME": "e2e", "GIT_COMMITTER_EMAIL": "e2e@x"})


# ── fake Telegram Bot API ──────────────────────────────────────────────────

CHAT_ID = 4242
USER_ID = 4242
BOT_TOKEN = "123456:E2E-fake-token-not-real"
tg_inbox: list[dict] = []        # updates waiting for getUpdates
tg_sent: list[dict] = []          # every sendMessage / editMessageText
_update_id = [1000]
_msg_id = [1]


def tg_push_text(text: str):
    with _lock:
        _update_id[0] += 1
        _msg_id[0] += 1
        tg_inbox.append({
            "update_id": _update_id[0],
            "message": {
                "message_id": _msg_id[0], "date": int(time.time()),
                "chat": {"id": CHAT_ID, "type": "private", "first_name": "Ant"},
                "from": {"id": USER_ID, "is_bot": False, "first_name": "Ant"},
                "text": text,
                **({"entities": [{"type": "bot_command", "offset": 0,
                                  "length": len(text.split()[0])}]} if text.startswith("/") else {}),
            },
        })


class TG(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _params(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        ctype = self.headers.get("Content-Type", "")
        if "json" in ctype:
            try:
                return json.loads(raw or b"{}")
            except ValueError:
                return {}
        if "form-urlencoded" in ctype:
            from urllib.parse import parse_qs
            return {k: v[0] for k, v in parse_qs(raw.decode()).items()}
        if "multipart" in ctype:
            out = {}
            for part in raw.split(b"--"):
                if b'name="' in part:
                    try:
                        name = part.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
                        val = part.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0].decode("utf-8", "replace")
                        out[name] = val
                    except IndexError:
                        pass
            return out
        return {}

    def do_GET(self):
        self.do_POST()

    def do_POST(self):
        method = self.path.rsplit("/", 1)[-1]
        p = self._params()
        result: object = True
        if method == "getMe":
            result = {"id": 999, "is_bot": True, "first_name": "Clover", "username": "clover_e2e_bot",
                      "can_join_groups": True, "can_read_all_group_messages": False,
                      "supports_inline_queries": False}
        elif method == "getUpdates":
            offset = int(p.get("offset") or 0)
            timeout = min(float(p.get("timeout") or 0), 2.0)
            end = time.time() + timeout
            while True:
                with _lock:
                    batch = [u for u in tg_inbox if u["update_id"] >= offset]
                    for u in list(tg_inbox):
                        if u["update_id"] < offset:
                            tg_inbox.remove(u)
                if batch or time.time() >= end:
                    break
                time.sleep(0.1)
            result = batch
        elif method in ("sendMessage", "editMessageText", "sendDocument", "sendPhoto"):
            with _lock:
                _msg_id[0] += 1
                mid = int(p.get("message_id") or _msg_id[0])
                tg_sent.append({"method": method, "text": str(p.get("text") or p.get("caption") or ""),
                                "message_id": mid, "at": time.time()})
            result = {"message_id": mid, "date": int(time.time()),
                      "chat": {"id": CHAT_ID, "type": "private"}, "text": str(p.get("text") or "")}
        elif method == "getChat":
            result = {"id": CHAT_ID, "type": "private", "first_name": "Ant"}
        elif method in ("getMyCommands",):
            result = []
        body = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # long-poll client went away (gateway stopping)


# ── fake model (OpenAI-compatible, slow stream) ────────────────────────────

LONG_REPLY_WORDS = [f"w{i}" for i in range(60)] + ["END-OF-LONG-TURN"]
model_calls: list[float] = []


class Model(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"object": "list", "data": [{"id": "e2e-model", "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n) or b"{}")
        model_calls.append(time.time())
        last = ""
        for m in reversed(req.get("messages", [])):
            if m.get("role") == "user":
                c = m.get("content")
                last = c if isinstance(c, str) else json.dumps(c)
                break
        slow = "LONG TURN" in last
        words = LONG_REPLY_WORDS if slow else ["ok"]
        delay = 0.5 if slow else 0.0  # 61 words * 0.5 s ≈ 30 s in flight
        if req.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            def chunk(delta, finish=None):
                d = {"id": "c1", "object": "chat.completion.chunk", "created": int(time.time()),
                     "model": "e2e-model",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                self.wfile.write(f"data: {json.dumps(d)}\n\n".encode())
                self.wfile.flush()

            try:
                chunk({"role": "assistant", "content": ""})
                for w in words:
                    chunk({"content": w + " "})
                    time.sleep(delay)
                chunk({}, "stop")
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                log("MODEL: client hung up mid-stream (turn cut off?)")
            return
        time.sleep(delay * len(words))
        body = json.dumps({
            "id": "c1", "object": "chat.completion", "created": int(time.time()), "model": "e2e-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": " ".join(words)},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": len(words), "total_tokens": 1 + len(words)},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ── fake signed desktop release ────────────────────────────────────────────

APP = r"""#!/bin/sh
if [ "$1" = "--version" ]; then echo "{version}"; exit 0; fi
ud="${{XDG_CONFIG_HOME:-$HOME/.config}}/Clover Desktop"
mkdir -p "$ud"
exec {py} - "$ud" <<'PY'
import http.server, json, os, sys, datetime
ud = sys.argv[1]
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.send_response(401); self.end_headers()
    def log_message(self, *a): pass
srv = http.server.HTTPServer(("127.0.0.1", {port}), H)
json.dump({{"version": "{version}", "pid": os.getpid(), "windowShown": True,
           "at": datetime.datetime.now(datetime.timezone.utc).isoformat()}},
          open(os.path.join(ud, "last-launch.json"), "w"))
srv.serve_forever()
PY
"""


def make_release(version: str, host_port: int):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    key = ed25519.Ed25519PrivateKey.generate()
    pub = base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data, mode in [
            ("clover-desktop/clover-desktop",
             APP.format(version=version, port=host_port, py=sys.executable).encode(), 0o755),
            ("clover-desktop/resources/clover.png", b"png", 0o644),
        ]:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = mode
            tf.addfile(ti, io.BytesIO(data))
    pkg = buf.getvalue()
    name = f"clover-desktop-{version}-linux-x64.tar.gz"
    manifest = json.dumps({
        "schema": 1, "version": version, "appId": "ca.cloverai.desktop", "environment": "main",
        "hostPort": host_port,
        "assets": {"linux-x64": {"name": name, "sha256": hashlib.sha256(pkg).hexdigest(),
                                 "size": len(pkg), "exec": "clover-desktop/clover-desktop"}},
    }, indent=2).encode()
    sig = base64.b64encode(key.sign(manifest)) + b"\n"
    return pub, {"desktop-manifest.json": manifest, "desktop-manifest.json.sig": sig, name: pkg}


def serve_release(files: dict, tag: str) -> int:
    port = free_port()
    names = list(files)

    class R(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if "/releases?" in self.path or self.path.endswith("/releases/latest"):
                rel = {"tag_name": tag, "prerelease": True, "assets": [
                    {"name": n, "url": f"http://127.0.0.1:{port}/asset/{i}"} for i, n in enumerate(names)]}
                body = json.dumps([rel] if "?" in self.path else rel).encode()
            elif self.path.startswith("/asset/"):
                body = files[names[int(self.path.rsplit("/", 1)[1])]]
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), R)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return port


# ── world setup ────────────────────────────────────────────────────────────

def gateway_pids() -> list[int]:
    out = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            argv = (d / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        a = [x.decode("utf-8", "replace") for x in argv if x]
        if "gateway" in a and "run" in a and a.index("run") == a.index("gateway") + 1:
            out.append(int(d.name))
    return sorted(out)


def state() -> dict:
    try:
        return json.loads((CH / "gateway_state.json").read_text())
    except (OSError, ValueError):
        return {}


def main() -> int:
    LOG.write_text("")
    os.environ.pop("DISPLAY", None)
    HOME.mkdir(parents=True, exist_ok=True)
    CH.mkdir(parents=True, exist_ok=True)

    # Containment proof first: the real home must refuse a write.
    real = Path(os.environ["REAL_HOME"])
    try:
        (real / ".clover" / "e2e-contained-write-probe").write_text("x")
        log("CONTAINMENT FAILED: wrote into the real home")
        return 2
    except OSError:
        log("containment: real home write refused (ok)")

    # Release key first: the code users pull must trust it.
    host_port = free_port()
    pub, files = make_release("2.1.16-rc.1", host_port)
    FROM = os.environ.get("E2E_FROM", "")  # e.g. 5a52b0f6 = the updater users run today

    bare = Path("/tmp/origin.git")
    git("clone", "-q", "--bare", "--no-local", str(REPO), str(bare))
    work = Path("/tmp/originwork")
    git("clone", "-q", str(bare), str(work))
    head = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    # origin/main = the working tree under test (+ the test release key).
    dirty = git("status", "--porcelain", cwd=REPO).stdout.splitlines()
    for line in dirty:
        rel = line[3:].strip()
        src = REPO / rel
        if src.is_file():
            dst = work / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "e2e: working tree", "--allow-empty", cwd=work)
    git("push", "-q", "-f", "origin", "HEAD:main", cwd=work)
    tree_sha = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    # The install: either the working tree (new updater) or FROM (old updater).
    git("clone", "-q", "--branch", "main", str(bare), str(INSTALL))
    if FROM:
        git("reset", "-q", "--hard", FROM, cwd=INSTALL)
    git("remote", "add", "upstream", str(bare), cwd=INSTALL)  # like a real install tracking clover
    (work / "E2E_UPDATE_MARKER.txt").write_text("pulled by /update\n")
    (work / "packaging").mkdir(exist_ok=True)
    (work / "packaging" / "desktop-release-public-key.txt").write_text(pub + "\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "e2e: one commit ahead (test release key)", cwd=work)
    git("push", "-q", "origin", "HEAD:main", cwd=work)
    target = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    start_sha = git("rev-parse", "HEAD", cwd=INSTALL).stdout.strip()
    log("install", start_sha[:10], "(FROM " + (FROM or "working tree") + ")", "-> origin", target[:10],
        "(base", head[:10] + ", tree", tree_sha[:10] + ")")

    # The install's own venv (like install.sh makes): system site-packages
    # supply the deps (no network), a .pth maps the install like `pip -e`.
    venv = INSTALL / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", "--without-pip", str(venv)],
                   check=True)
    vpy = venv / "bin" / "python"
    site = subprocess.run([str(vpy), "-c", "import sysconfig;print(sysconfig.get_paths()['purelib'])"],
                          capture_output=True, text=True, check=True).stdout.strip()
    import sysconfig
    parent_site = sysconfig.get_paths()["purelib"]  # the runner's venv holds the deps
    Path(site, "clover_e2e_install.pth").write_text(f"{INSTALL}\n{parent_site}\n")
    (INSTALL / ".git" / "info" / "exclude").write_text("venv/\n")
    bindir = HOME / ".local" / "bin"
    bindir.mkdir(parents=True)
    shim = bindir / "clover"
    shim.write_text(f"#!/bin/sh\nexec {vpy} -m clover_cli.main \"$@\"\n")
    shim.chmod(0o755)
    os.environ["PATH"] = f"{venv / 'bin'}:{bindir}:{os.environ['PATH']}"
    os.environ.pop("PYTHONPATH", None)

    # Servers.
    tg_port = free_port()
    threading.Thread(target=http.server.ThreadingHTTPServer(("127.0.0.1", tg_port), TG).serve_forever,
                     daemon=True).start()
    model_port = free_port()
    threading.Thread(target=http.server.ThreadingHTTPServer(("127.0.0.1", model_port), Model).serve_forever,
                     daemon=True).start()
    rel_port = serve_release(files, "v2.1.16-rc.1")

    # The user's Clover home.
    (CH / ".env").write_text(f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_ALLOWED_USERS={USER_ID}\n"
                             "OPENAI_API_KEY=sk-e2e-fake\n")
    cfg = (
        "model:\n"
        "  default: e2e-model\n"
        "  provider: custom\n"
        f"  base_url: http://127.0.0.1:{model_port}/v1\n"
        "platforms:\n"
        "  telegram:\n"
        "    enabled: true\n"
        "    extra:\n"
        f"      base_url: http://127.0.0.1:{tg_port}/bot\n"
        f"      base_file_url: http://127.0.0.1:{tg_port}/file/bot\n"
        "updates:\n"
        "  backup: off\n"
        "  desktop_release: v2.1.16-rc.1\n"
        f"  desktop_feed_url: http://127.0.0.1:{rel_port}\n"
    )
    (CH / "config.yaml").write_text(cfg)
    cfg_hash = hashlib.sha256((CH / "config.yaml").read_bytes()).hexdigest()

    # Old desktop app footprint (RECON §6, Linux).
    old_rel = INSTALL / "apps/desktop/release/linux-unpacked"
    old_rel.mkdir(parents=True)
    (old_rel / "clover").write_text("#!/bin/sh\n")
    (old_rel / "Clover").write_text("#!/bin/sh\n")
    (old_rel / "Clover").chmod(0o755)
    if FROM:
        stamp = subprocess.run(
            [str(vpy), "-c", "import json,sys;from pathlib import Path;from clover_cli import main as m;"
             "print(json.dumps({'sourceMode': False, 'contentHash': m._compute_desktop_content_hash(Path(sys.argv[1]))}))",
             str(INSTALL)], capture_output=True, text=True, env={**os.environ, "CLOVER_HOME": str(CH)})
        if stamp.returncode == 0 and stamp.stdout.strip():
            (CH / "desktop-build-stamp.json").write_text(stamp.stdout.strip().splitlines()[-1])
            log("old build stamp written (old app looks up to date to the old updater)")
        else:
            log("could not write old stamp:", stamp.stderr[-300:])
    old_entry = HOME / ".local/share/applications/clover.desktop"
    old_entry.parent.mkdir(parents=True)
    old_entry.write_text("[Desktop Entry]\nType=Application\nName=Clover\nExec=clover desktop\n"
                         "StartupWMClass=Clover\n")
    # A display the updater can "see" (the fake app needs none).
    gw_env = {**os.environ, "DISPLAY": ":99", "CLOVER_HOME": str(CH)}

    # Start the gateway the way a no-supervisor install does.
    gw_log = open(OUT / "chat-update-gateway.log", "ab")
    subprocess.Popen(["clover", "gateway", "run"], env=gw_env, cwd=str(INSTALL), stdin=subprocess.DEVNULL,
                     stdout=gw_log, stderr=subprocess.STDOUT, start_new_session=True)
    deadline = time.time() + 90
    while time.time() < deadline:
        st = state()
        if st.get("gateway_state") == "running" and (st.get("platforms") or {}).get("telegram", {}).get(
                "state") == "connected":
            break
        time.sleep(0.5)
    st = state()
    pre = gateway_pids()
    log("gateway up:", st.get("gateway_state"), "pids", pre,
        "telegram", (st.get("platforms") or {}).get("telegram", {}).get("state"))
    if st.get("gateway_state") != "running":
        log("FAIL: gateway did not start; see chat-update-gateway.log")
        return 1

    # A long turn in flight, then /update while it streams.
    tg_push_text("Please write a LONG TURN reply")
    t0 = time.time()
    while not model_calls and time.time() - t0 < 30:
        time.sleep(0.2)
    time.sleep(3)
    log("long turn in flight; model calls:", len(model_calls))
    cfg_hash = hashlib.sha256((CH / "config.yaml").read_bytes()).hexdigest()  # after gateway's own migrations
    tg_push_text("/update")
    t_update = time.time()

    # Wait for the update to finish: install pulled + a new gateway running.
    deadline = time.time() + 900
    while time.time() < deadline:
        sha = git("rev-parse", "HEAD", cwd=INSTALL).stdout.strip()
        pids = gateway_pids()
        st = state()
        if sha == target and pids and set(pids) != set(pre) and st.get("gateway_state") == "running":
            break
        time.sleep(1)
    log(f"update settled after {time.time() - t_update:.0f}s; holding 60 s")
    samples = []
    for _ in range(12):
        time.sleep(5)
        samples.append(gateway_pids())
    final = gateway_pids()
    st = state()
    sha = git("rev-parse", "HEAD", cwd=INSTALL).stdout.strip()

    receipt_p = CH / "desktop" / "swap-receipt.json"
    receipt = json.loads(receipt_p.read_text()) if receipt_p.exists() else {}
    texts = [m["text"] for m in tg_sent]
    joined = "\n".join(texts).replace("\\", "")  # MarkdownV2 escapes
    RESULTS["P1 pulled"] = sha == target
    RESULTS["P2 desktop installed+old removed"] = bool(
        receipt.get("version") == "2.1.16-rc.1" and not old_entry.exists() and not old_rel.exists()
        and (HOME / ".local/share/applications/ca.cloverai.desktop.desktop").exists())
    RESULTS["P3 exactly one gateway, new pid, held 60s"] = (
        len(final) == 1 and final[0] not in pre and all(len(s) == 1 and s == final for s in samples))
    RESULTS["P4 state running, no stale restart"] = (
        st.get("gateway_state") == "running" and not st.get("restart_requested"))
    RESULTS["P5 in-flight turn finished"] = "END-OF-LONG-TURN" in joined
    RESULTS["P6 user saw update result"] = any(
        ("desktop" in t.lower() or "update" in t.lower()) and t_update <= m["at"]
        for t, m in zip(texts, tg_sent))
    RESULTS["P7 config untouched"] = hashlib.sha256((CH / "config.yaml").read_bytes()).hexdigest() == cfg_hash

    log("pre pids", pre, "samples", samples, "final", final)
    log("state", json.dumps({k: st.get(k) for k in ("gateway_state", "restart_requested", "pid")}))
    log("receipt removed", [r.get("id") for r in receipt.get("removed", [])])
    log("--- chat transcript (bot -> user) ---")
    for m in tg_sent:
        t = m['text']
        log(f"  [{m['at'] - t_update:+7.1f}s] {m['method']} len={len(t)}: {t[:120]!r} ... {t[-60:]!r}")
    upd_out = CH / ".update_output.txt"
    if upd_out.exists():
        log("--- updater output (tail) ---")
        for line in upd_out.read_text(errors="replace").splitlines()[-40:]:
            log("  " + line)
    log("--- results ---")
    for k, v in RESULTS.items():
        log(("PASS " if v else "FAIL ") + k)
    ok = sum(RESULTS.values())
    log(f"{ok} of {len(RESULTS)} pass")
    for pid in gateway_pids():
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
