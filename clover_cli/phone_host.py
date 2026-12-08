"""Pair a phone from a headless computer (Raspberry Pi, server).

The Clover iPhone app talks to the Clover host (``clover-host``). The desktop
app already brings one; a computer without a screen gets it from
``clover phone setup``, which downloads the host for this OS and chip from the
latest Clover release (checked against the release's sha256), runs it as a
systemd user service and prints a pairing link.  ``/pair`` in any chat asks the
same host for a fresh link so the owner can tap it on the iPhone.

Downloads reuse :mod:`clover_cli.desktop_swap` (GitHub release lookup,
token handling that never leaks to the storage host, streamed sha256).
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from clover_cli import desktop_swap as ds

HOST_PORT = 19222
UNIT_NAME = "clover-host.service"
SUMS_ASSET = "clover-host-SHA256SUMS"
SETUP_COMMAND = "clover phone setup"
HOST_DATA_DIRNAME = ".clover-desktop"  # the host's data folder (main builds); CLOVER_HOST_HOME overrides

_ARCH = {
    "x86_64": "x64", "amd64": "x64",
    "aarch64": "arm64", "arm64": "arm64",
}


def host_asset_name(system: Optional[str] = None, machine: Optional[str] = None) -> Optional[str]:
    """Release asset for this computer, or None where none is built (desktop OSes bring their own)."""
    system = (system if system is not None else sys.platform).lower()
    machine = (machine if machine is not None else platform.machine()).lower()
    if not system.startswith("linux"):
        return None
    arch = _ARCH.get(machine)
    return f"clover-host-linux-{arch}" if arch else None


# ── paths ──────────────────────────────────────────────────────────────────

@dataclass
class HostPaths:
    home: Path = field(default_factory=Path.home)

    @property
    def root(self) -> Path:
        xdg = os.environ.get("XDG_DATA_HOME")
        return (Path(xdg) if xdg else self.home / ".local" / "share") / "clover-host"

    @property
    def binary(self) -> Path:
        return self.root / "clover-host"

    @property
    def data(self) -> Path:
        # The host's own data folder (identity, token, paired phones): the same one `clover-host pair` reads.
        return Path(os.environ.get("CLOVER_HOST_HOME") or self.home / HOST_DATA_DIRNAME)

    @property
    def unit(self) -> Path:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        return (Path(xdg) if xdg else self.home / ".config") / "systemd" / "user" / UNIT_NAME


def render_unit(binary: Path, clover_home: Path, port: int = HOST_PORT) -> str:
    """The systemd user unit: the host on ``port``, finding the charms in ``clover_home``."""
    path = os.pathsep.join([str(Path.home() / ".local" / "bin"), "/usr/local/bin", "/usr/bin", "/bin"])
    return (
        "[Unit]\n"
        "Description=Clover host (lets the Clover phone app reach this computer)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        f'ExecStart="{binary}" serve --port {port}\n'
        f'Environment="CLOVER_HOME={clover_home}"\n'
        f'Environment="PATH={path}"\n'
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def find_host_binary(paths: Optional[HostPaths] = None) -> Optional[Path]:
    """The installed host: ours first, then the desktop app's, then PATH."""
    paths = paths or HostPaths()
    candidates = [paths.binary,
                  paths.home / ".local/share/clover-desktop/app/resources/clover-host/clover-host"]
    on_path = shutil.which("clover-host")
    if on_path:
        candidates.append(Path(on_path))
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return c
    return None


# ── download + verify (desktop_swap's release/download code) ────────────────

def parse_sums(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(\S+)\s*$", line.strip())
        if m:
            out[m.group(2)] = m.group(1).lower()
    return out


def expected_sha256(asset: dict, sums: dict) -> Optional[str]:
    """The sha256 the release vouches for: the SHA256SUMS line, else GitHub's own asset digest.

    When both exist they must agree, else nothing is trusted."""
    listed = sums.get(asset.get("name", ""))
    digest = str(asset.get("digest") or "")
    gh = digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else None
    if listed and gh and listed != gh:
        return None
    return listed or gh


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _github_token() -> Optional[str]:
    """GH_TOKEN / GITHUB_TOKEN (headless boxes often have no git credential helper), else git's / gh's."""
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ds.git_credential_token()


def download_host(asset_name: str, dest: Path, *, api_base: str = ds.DEFAULT_API, repo: str = ds.DEFAULT_REPO,
                  release_tag: Optional[str] = None,
                  token_provider: Optional[Callable[[], Optional[str]]] = None) -> str:
    """Download ``asset_name`` from the release to ``dest`` (atomically) and return its verified sha256."""
    token = (token_provider or _github_token)() or ""
    ctx = ds.SwapContext(platform_key=None, home=Path.home(), clover_home=Path.home(), install_dir=dest.parent,
                         api_base=api_base, repo=repo, release_tag=release_tag)
    rel = ds._release(ctx, token)
    assets = {a["name"]: a for a in rel.get("assets", [])}
    if asset_name not in assets:
        raise LookupError(f"release {rel.get('tag_name')} has no {asset_name}")
    sums = {}
    if SUMS_ASSET in assets:
        sums = parse_sums(ds._get(assets[SUMS_ASSET]["url"], token, accept="application/octet-stream").decode())
    want = expected_sha256(assets[asset_name], sums)
    if not want:
        raise ValueError("the release gives no sha256 for the host")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".clover-host-", dir=dest.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        got = ds._get(assets[asset_name]["url"], token, accept="application/octet-stream", dest=tmp,
                      limit=int(assets[asset_name].get("size") or 0)).decode()
        if got != want:
            raise ValueError("the downloaded host failed its sha256 check")
        tmp.chmod(0o755)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return want


# ── host calls ─────────────────────────────────────────────────────────────

def host_answers(port: int = HOST_PORT, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as r:
            return json.loads(r.read() or b"{}").get("ok") is True
    except Exception:
        return False


def pairing_info(binary: Path, port: int = HOST_PORT, run=subprocess.run) -> dict:
    """``clover-host pair --json``: link, short code, expiry (ms)."""
    r = run([str(binary), "pair", "--json", "--port", str(port)], capture_output=True, text=True,
            timeout=30, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "clover-host pair failed").strip().splitlines()[-1])
    data = json.loads(r.stdout.strip().splitlines()[0])
    data["link"] = data.get("pairingUrl") or data.get("legacyPairingUrl")
    if not data["link"]:
        raise RuntimeError("the host gave no pairing link")
    return data


def host_token(home: Optional[Path] = None) -> Optional[str]:
    try:
        return (HostPaths(home=home or Path.home()).data / "token").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def host_call(method: str, body: Optional[dict] = None, *, port: int = HOST_PORT, token: Optional[str] = None,
              timeout: float = 20.0) -> dict:
    token = token or host_token()
    if not token:
        raise RuntimeError("no host token")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/{method}", data=json.dumps(body or {}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def code_of(link: str) -> Optional[str]:
    import urllib.parse
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
    return (q.get("code") or [None])[0]


def decision_for(request: dict) -> dict:
    """A computer with no screen can't be asked "let this phone in?". The owner asked for this link (owner-only
    /pair or the setup command) and the host only asks about phones holding a live code, so say yes: join the
    phone's account when it can (the phone then also reaches it through the Clover cloud), else phone-only."""
    body = {"requestId": request.get("requestId"), "approve": True}
    if request.get("canJoin"):
        body["join"] = True
    elif request.get("phoneOnly"):
        body["join"] = False
    return body


def approve_while_open(code: str, expires_at_ms: int, *, call=host_call, sleep=time.sleep,
                       now=time.time) -> int:
    """Let in the phone that opens ``code``, until it's used or expires. Returns phones let in."""
    let_in = 0
    while now() * 1000 < expires_at_ms:
        try:
            for r in (call("pairingRequests").get("requests") or []):
                try:
                    call("decidePairing", decision_for(r))
                    let_in += 1
                except Exception:
                    pass
            if call("pairingCodeOpen", {"code": code}).get("open") is not True:
                return let_in
        except Exception:
            pass
        sleep(1)
    return let_in


def start_approver(info: dict) -> None:
    """Run :func:`approve_while_open` detached, so the chat reply isn't held for 10 minutes."""
    code = code_of(info.get("link") or "")
    if not code:
        return
    subprocess.Popen(
        [sys.executable, "-m", "clover_cli.phone_host", "approve", code, str(int(info.get("expiresAt") or 0))],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, cwd=str(Path(__file__).resolve().parent.parent))


def _host_charm_name(call=None) -> Optional[str]:
    """The name the phone app will show: the host's only charm, when it has exactly one."""
    try:
        bots = (call or host_call)("widgetBots", timeout=5).get("bots") or []
    except Exception:
        return None
    names = [b.get("name") for b in bots if b.get("name")]
    return names[0] if len(names) == 1 else None


def charm_name(clover_home: Path, *, call=None, ask_host: bool = True) -> str:
    """The charm's name: the host's, else SOUL.md's first real heading or "Name:" line, else "your assistant"."""
    if ask_host:
        name = _host_charm_name(call)
        if name:
            return name
    try:
        soul = (clover_home / "SOUL.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "your assistant"
    for line in soul.splitlines():
        s = line.strip()
        m = re.match(r"^#\s+(.+)$", s) or re.match(r"^[-*\s]*\**name:?\**:?\s*(.+)$", s, re.I)
        if m:
            name = re.sub(r"[*_`]", "", m.group(1)).strip()
            name = re.split(r"\s+[—-]\s+", name)[0].strip()
            if name and len(name) <= 40 and not re.search(r"\.(md|txt)$|^soul$", name, re.I):
                return name
    return "your assistant"


def _minutes_left(expires_at_ms, now: Optional[float] = None) -> int:
    now = time.time() if now is None else now
    try:
        return max(1, round((int(expires_at_ms) / 1000 - now) / 60))
    except (TypeError, ValueError):
        return 10


def pair_reply_text(name: str, info: dict, now: Optional[float] = None) -> str:
    mins = _minutes_left(info.get("expiresAt"), now)
    lines = [
        f"Tap this on your iPhone to add {name} to the Clover app. Works for {mins} minutes.",
        "",
        info["link"],
    ]
    if info.get("shortCode"):
        lines += ["", f"Or type this code in the app where it asks for a link: {info['shortCode']}"]
    return "\n".join(lines)


NO_HOST_TEXT = (
    "The Clover phone app can't reach this computer yet. Run this once on it, then send /pair again:\n\n"
    f"{SETUP_COMMAND}"
)
NOT_OWNER_TEXT = "Only the owner can pair a phone with this assistant."


def pair_reply(clover_home: Path, *, paths: Optional[HostPaths] = None, port: int = HOST_PORT,
               run=subprocess.run, answers=host_answers, approver=start_approver,
               can_setup: Callable[[], bool] = lambda: host_asset_name() is not None and bool(shutil.which("systemctl"))) -> str:
    """What ``/pair`` answers: a fresh link. Installs the phone host first when it is missing."""
    binary = find_host_binary(paths)
    if binary is None or not answers(port):
        if not can_setup():
            return NO_HOST_TEXT
        lines: list = []
        rc = setup(clover_home, paths=paths, port=port, run=run, answers=answers, out=lines.append,
                   approver=lambda info: None)
        binary = find_host_binary(paths)
        if rc != 0 or binary is None or not answers(port):
            return "\n".join([*lines[-2:], "", NO_HOST_TEXT]).strip()
    try:
        info = pairing_info(binary, port, run=run)
    except Exception as exc:
        return f"Couldn't make a pairing link: {exc}"
    approver(info)
    return pair_reply_text(charm_name(clover_home), info)


# ── setup / uninstall ──────────────────────────────────────────────────────

def _systemctl(*args, run=subprocess.run):
    return run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60)


def _ensure_linger(run=subprocess.run) -> None:
    user = os.environ.get("USER") or ""
    if not user or not shutil.which("loginctl"):
        return
    r = run(["loginctl", "show-user", user, "-p", "Linger"], capture_output=True, text=True, timeout=20)
    if "Linger=yes" not in (r.stdout or ""):
        run(["loginctl", "enable-linger", user], capture_output=True, text=True, timeout=20)


def setup(clover_home: Path, *, paths: Optional[HostPaths] = None, port: int = HOST_PORT,
          download: Callable[[str, Path], str] = download_host, run=subprocess.run,
          answers=host_answers, out=print, wait_s: float = 30.0, approver=start_approver) -> int:
    paths = paths or HostPaths()
    asset = host_asset_name()
    if asset is None:
        if sys.platform in ("darwin", "win32"):
            out("This computer uses the Clover desktop app, which already brings the phone link.")
        else:
            out(f"No Clover host is built for this computer ({sys.platform} {platform.machine()}) yet.")
        return 1
    if not shutil.which("systemctl"):
        out("This needs systemd (systemctl) to keep the host running.")
        return 1
    try:
        out(f"Downloading {asset} from the latest Clover release…")
        download(asset, paths.binary)
    except Exception as exc:
        if paths.binary.is_file():
            out(f"Couldn't download a new host ({exc}); keeping the one installed.")
        else:
            out(f"Couldn't download the host: {exc}")
            return 1
    unit = render_unit(paths.binary, clover_home, port)
    paths.unit.parent.mkdir(parents=True, exist_ok=True)
    changed = not paths.unit.is_file() or paths.unit.read_text(encoding="utf-8") != unit
    if changed:
        paths.unit.write_text(unit, encoding="utf-8")
    _ensure_linger(run=run)
    _systemctl("daemon-reload", run=run)
    _systemctl("enable", UNIT_NAME, run=run)
    _systemctl("restart", UNIT_NAME, run=run)
    deadline = time.time() + wait_s
    while not answers(port):
        if time.time() > deadline:
            out(f"The host didn't start. See: journalctl --user -u {UNIT_NAME}")
            return 1
        time.sleep(1)
    out(f"The Clover host is running (user service {UNIT_NAME}, port {port}).")
    try:
        info = pairing_info(paths.binary, port, run=run)
    except Exception as exc:
        out(f"Couldn't make a pairing link yet: {exc}. Message your assistant /pair to get one.")
        return 0
    approver(info)
    out("")
    out(pair_reply_text(charm_name(clover_home), info))
    out("")
    out("Need a new link later? Message your assistant /pair, or run this again.")
    return 0


def uninstall(*, paths: Optional[HostPaths] = None, run=subprocess.run, out=print) -> int:
    paths = paths or HostPaths()
    if shutil.which("systemctl"):
        _systemctl("disable", "--now", UNIT_NAME, run=run)
    paths.unit.unlink(missing_ok=True)
    if shutil.which("systemctl"):
        _systemctl("daemon-reload", run=run)
    paths.binary.unlink(missing_ok=True)
    out(f"Removed the Clover host service. Its pairings stay in {paths.data} (delete it to forget them).")
    return 0


def cmd_phone(args) -> int:
    from clover_constants import get_clover_home

    action = getattr(args, "phone_action", None) or "setup"
    port = int(getattr(args, "port", None) or HOST_PORT)
    if action == "pair":
        print(pair_reply(get_clover_home(), port=port))
        return 0
    if getattr(args, "uninstall", False):
        return uninstall()
    return setup(get_clover_home(), port=port)


if __name__ == "__main__":  # detached approver: python -m clover_cli.phone_host approve <code> <expiresAtMs>
    if len(sys.argv) == 4 and sys.argv[1] == "approve":
        approve_while_open(sys.argv[2], int(sys.argv[3]))
