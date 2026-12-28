"""Install the prebuilt Clover desktop app and retire the old on-machine build.

Flow (``swap_desktop``), one path, no fallbacks:

1. Get a GitHub token from the credential git already uses on this machine
   (``git credential fill`` for github.com, then ``gh auth token``). None →
   keep the old app, one plain sentence.
2. Fetch ``desktop-manifest.json`` + ``.sig`` from the private core repo's
   release, verify the ed25519 signature with the public key committed in
   ``packaging/desktop-release-public-key.txt``, check appId + environment.
3. Download this OS's package, check size + sha256, unpack beside the install
   root, rename into place (the old app is not touched yet).
4. Launch the new app and confirm it is really up: process alive, host
   answering on its port, a window-shown marker newer than the launch.
5. Only then move the old app aside by EXACT identifiers (see
   ``old_app_identifiers``), write launchers, reclaim the old build cache
   and write a receipt.  Anything failing before step 5 removes the new app
   and leaves the old one exactly as it was.

``rollback`` reverses a swap from the receipt.  Never touches CLOVER_HOME
content other than ``<CLOVER_HOME>/desktop/``, the gateway, or the CLI.
Package contract: shots/release/CONTRACT.md (R1 → R2), schema 1.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import json
import re
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional
import logging

logger = logging.getLogger(__name__)

APP_ID = "ca.cloverai.clover"
# An older desktop build on the maintainer's Mac carries this id, not our app. The update quits it and moves it to the backup (rollback
# puts it back) so nothing old runs beside the new app.
FOREIGN_APP_IDS = frozenset({"ca.cloverai.desktop"})
OLD_APP_ID = "com.cloverc1.clover"
RETIRED_APP_IDS = frozenset({OLD_APP_ID}) | FOREIGN_APP_IDS  # old desktop builds, macOS
ENVIRONMENT = "main"
HOST_PORT = 19222
DEFAULT_REPO = "oaostarboy/clover"
DEFAULT_API = "https://api.github.com"
LINUX_LAUNCHER = f"{APP_ID}.desktop"
OLD_LINUX_LAUNCHER = "clover.desktop"
USER_DATA_DIRNAME = "Clover Desktop"  # the app's data folder; see CONTRACT.md "Data"

MSG_NO_CREDENTIAL = (
    "Your desktop app stays as it is for now: this computer could not get the new app. Nothing is lost. Send /update again, and if it still fails, ask your Clover contact."
)
MSG_NOT_SHIPPED = "Your desktop app stays as it is: there is no new desktop app for this computer yet."
MSG_DOWNLOAD = "Your desktop app stays as it is: the new one could not be downloaded, try /update again later."
MSG_VERIFY = "Your desktop app stays as it is: the new download failed its safety check."
MSG_START = "Your desktop app stays as it is: the new one did not start, so nothing was changed. Close the Clover app if it is open, then send /update again."
MSG_START_LEFTOVERS = ("Your desktop app stays as it is: the new one did not start, but its files could not "
                       "all be removed. Delete {paths} by hand.")
MSG_NO_DISPLAY = "Your desktop app stays as it is: open your desktop session and run /update again."
MSG_NO_SPACE = ("Your desktop app stays as it is: this computer needs about {mb} MB more free disk space "
                "for the new one. Free some space, then send /update again.")
MSG_DONE = "The new Clover desktop app is installed and open."

# The download and its unpacked copy sit on the install disk together (the old app is moved,
# not copied); unpacked is ~2.6x the package (2.2.3: 142 MB tar.gz -> 363 MB), plus headroom.
SPACE_HEADROOM_MB = 300


def _space_short_mb(work: Path, entry: dict) -> int:
    """MB still missing on the install disk for this package, or 0 when it fits (or can't be measured)."""
    try:
        free = shutil.disk_usage(str(work)).free
        size = int(entry.get("size") or 0)
    except (OSError, ValueError, TypeError):
        return 0
    unpacked = int(entry.get("unpackedSize") or size * 3)
    need = size + unpacked + SPACE_HEADROOM_MB * 1024 * 1024
    return 0 if free >= need else -(-(need - free) // (1024 * 1024))
MSG_UP_TO_DATE = "The Clover desktop app is up to date."


@dataclass
class SwapResult:
    status: str  # installed | up_to_date | kept_old | rolled_back | nothing_to_roll_back
    message: str
    detail: str = ""


@dataclass
class OldItem:
    id: str
    path: Path


@dataclass
class SwapContext:
    platform_key: Optional[str]
    home: Path
    clover_home: Path
    install_dir: Path
    api_base: str = DEFAULT_API
    repo: str = DEFAULT_REPO
    release_tag: Optional[str] = None
    public_key_b64: Optional[str] = None
    token_provider: Optional[Callable[[], Optional[str]]] = None
    host_port: int = HOST_PORT
    confirm_timeout: float = 90.0
    min_alive: float = 10.0
    on_launch: Optional[Callable[[subprocess.Popen], None]] = None
    command_log: Optional[list] = None
    system_applications: Path = Path("/Applications")
    appdata: Optional[Path] = None
    local_appdata: Optional[Path] = None
    env: dict = field(default_factory=lambda: dict(os.environ))
    registry_reader: Optional[Callable[[str], Optional[str]]] = None
    registry_deleter: Optional[Callable[[str], None]] = None
    registry_writer: Optional[Callable[[str, str], None]] = None
    # The Apps & features entry (Windows): writer(values) sets HKCU\\...\\Uninstall\\CloverDesktop, deleter() removes it.
    uninstall_writer: Optional[Callable[[dict], None]] = None
    uninstall_deleter: Optional[Callable[[], None]] = None
    # reader() -> the entry's values before the swap, or None when there is none (rollback puts exactly that back).
    uninstall_reader: Optional[Callable[[], Optional[dict]]] = None
    desktop_app: bool = True  # config.yaml updates.desktop_app
    # Windows .lnk seams (tests: no COM on Linux). reader(path) -> target;
    # writer(exe, places) points each shortcut at exe.
    lnk_reader: Optional[Callable[[Path], Optional[str]]] = None
    lnk_writer: Optional[Callable[[Path, List[Path]], None]] = None
    # Cleanup seams (tests: no real processes). lister() -> [(pid, exe)];
    # killer(pid, force); tree_remover(path) raises when it cannot delete.
    process_lister: Optional[Callable[[], list]] = None
    process_killer: Optional[Callable[[int, bool], None]] = None
    tree_remover: Optional[Callable[[Path], None]] = None
    cleanup_timeout: float = 30.0
    # config.yaml updates.desktop_backup_days: old-app backups older than this
    # many days are deleted; 0 keeps them forever.
    desktop_backup_days: int = 7


# ── paths ──────────────────────────────────────────────────────────────────

def detect_platform_key() -> Optional[str]:
    m = platform.machine().lower()
    if sys.platform.startswith("linux") and m in ("x86_64", "amd64"):
        return "linux-x64"
    if sys.platform == "win32" and m in ("amd64", "x86_64"):
        return "windows-x64"
    if sys.platform == "darwin":
        return "macos-universal"
    return None


def _os(ctx_or_key) -> str:
    key = ctx_or_key if isinstance(ctx_or_key, str) else ctx_or_key.platform_key
    return (key or "").split("-", 1)[0]


def _appdata(ctx: SwapContext) -> Path:
    return ctx.appdata or Path(ctx.env.get("APPDATA") or ctx.home / "AppData" / "Roaming")


def _local_appdata(ctx: SwapContext) -> Path:
    return ctx.local_appdata or Path(ctx.env.get("LOCALAPPDATA") or ctx.home / "AppData" / "Local")


def _xdg_config(ctx: SwapContext) -> Path:
    return Path(ctx.env.get("XDG_CONFIG_HOME") or ctx.home / ".config")


def _xdg_data(ctx: SwapContext) -> Path:
    return Path(ctx.env.get("XDG_DATA_HOME") or ctx.home / ".local" / "share")


def install_root(ctx: SwapContext) -> Path:
    os_ = _os(ctx)
    if os_ == "linux":
        return _xdg_data(ctx) / "clover-desktop" / "app"
    if os_ == "windows":
        return _local_appdata(ctx) / "Programs" / "Clover Desktop"
    return _mac_install_root(ctx)


def _mac_install_root(ctx: SwapContext) -> Path:
    """Where the Mac app really is: /Applications first, then ~/Applications
    (our app or a retired one by bundle id). Nothing installed: /Applications
    when we can write there without sudo, else ~/Applications."""
    system = ctx.system_applications / "Clover.app"
    user = ctx.home / "Applications" / "Clover.app"
    for app in (system, user):
        if app.is_dir() and _bundle_id(app) in ({APP_ID} | RETIRED_APP_IDS):
            return app
    if system.exists() or user.exists():  # someone else's app: keep it visible to the foreign-app guard
        return user if user.exists() and not system.exists() else system
    if ctx.system_applications.is_dir() and os.access(ctx.system_applications, os.W_OK):
        return system
    return user


def _quit_mac_app(ctx: SwapContext, root: Path) -> None:
    """Ask a running Mac app to quit like a user would (osascript), wait up to
    15 s; stop_processes_under then force-stops whatever is left."""
    if sys.platform != "darwin" or _os(ctx) != "macos":
        return
    lister = getattr(ctx, "process_lister", None) or (lambda: _default_process_lister(root))
    if not any(_exe_under(exe, root) for _, exe in lister()):
        return
    bid = _bundle_id(root) or APP_ID
    try:
        _run(ctx, ["osascript", "-e", f'quit app id "{bid}"'], capture_output=True, timeout=20,
             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass
    end = time.monotonic() + 15
    while time.monotonic() < end and any(_exe_under(exe, root) for _, exe in lister()):
        _sleep(0.5)


def app_executable(ctx: SwapContext, root: Optional[Path] = None) -> Path:
    root = root or install_root(ctx)
    os_ = _os(ctx)
    if os_ == "linux":
        return root / "clover-desktop"
    if os_ == "windows":
        return root / "Clover.exe"
    return root / "Contents" / "MacOS" / "Clover"


def manifest_executable(ctx: SwapContext, root: Path, entry: dict) -> Path:
    """The app executable named by the manifest's ``exec`` (never hard-coded:
    packaging may rename it). ``exec`` starts with the package's top dir,
    which becomes ``root``; on macOS it names the bundle and the binary comes
    from its Info.plist."""
    rel = Path(str(entry.get("exec") or "").replace("\\", "/"))
    if _os(ctx) == "macos" or len(rel.parts) < 2:
        if _os(ctx) == "macos":
            try:
                with open(root / "Contents" / "Info.plist", "rb") as f:
                    name = plistlib.load(f).get("CFBundleExecutable")
                if name:
                    return root / "Contents" / "MacOS" / name
            except (OSError, ValueError):
                pass
        return app_executable(ctx, root)
    return root.joinpath(*rel.parts[1:])


def user_data_dir(ctx: SwapContext) -> Path:
    os_ = _os(ctx)
    if os_ == "linux":
        return Path(ctx.env.get("XDG_CONFIG_HOME") or ctx.home / ".config") / USER_DATA_DIRNAME
    if os_ == "windows":
        return _appdata(ctx) / USER_DATA_DIRNAME
    return ctx.home / "Library" / "Application Support" / USER_DATA_DIRNAME


def _shared_home(home: Path) -> Path:
    """The computer has one desktop app, whichever profile asks: its record
    lives in the root home, never in ``<root>/profiles/<name>``."""
    from clover_constants import named_profile_home
    return home.parent.parent if named_profile_home(home) == home else home


def state_dir(ctx: SwapContext) -> Path:
    return _shared_home(ctx.clover_home) / "desktop"


def receipt_path(ctx: SwapContext) -> Path:
    return state_dir(ctx) / "swap-receipt.json"


def read_receipt(ctx: SwapContext) -> Optional[dict]:
    try:
        return json.loads(receipt_path(ctx).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def prebuilt_app_installed(clover_home: Optional[Path] = None) -> bool:
    """True once the prebuilt app is installed (a swap receipt exists).

    The old launcher writers (``linux_desktop_entry.install_desktop_entry``,
    ``desktop_app_entry.install_*_desktop_entry``) check this and stand down:
    the updater users run today reloads those modules from the freshly pulled
    code and calls them right after the desktop step, which would otherwise
    put the old ``clover.desktop`` / ``Clover.lnk`` straight back."""
    try:
        if clover_home is None:
            from clover_constants import get_clover_home
            clover_home = get_clover_home()
        return (_shared_home(Path(clover_home)) / "desktop" / "swap-receipt.json").is_file()
    except Exception:
        return False


def public_key_b64_default() -> Optional[str]:
    p = Path(__file__).resolve().parent.parent / "packaging" / "desktop-release-public-key.txt"
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError:
        return None


# ── credentials ────────────────────────────────────────────────────────────

def _quiet_env(env: dict) -> dict:
    e = dict(env)
    e.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_ASKPASS="", SSH_ASKPASS="")
    return e


def git_credential_token(env: Optional[dict] = None) -> Optional[str]:
    """Token from the credential git already uses for github.com, no prompts.

    HTTPS installs: the OS helper (osxkeychain / manager / store) answers.
    SSH installs have no token in git; ``gh auth token`` is tried next.
    """
    env = _quiet_env(env or dict(os.environ))
    try:
        r = subprocess.run(
            # The release repo is public: no helper is needed, and an empty `credential.helper`
            # also switches off Git for Windows' "Select a credential helper" window, which
            # waited for a click and froze `clover update` (GCM_INTERACTIVE does not stop it).
            ["git", "-c", "credential.helper=", "-c", "core.askPass=", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True, text=True, timeout=20, env=env,
        )
        if r.returncode == 0:
            # A helper that answers nothing means "not signed in", never a crash.
            for line in (r.stdout or "").splitlines():
                if line.startswith("password=") and line[9:].strip():
                    return line[9:].strip()
    except (OSError, subprocess.SubprocessError):
        pass
    gh = shutil.which("gh")
    if gh:
        try:
            r = subprocess.run([gh, "auth", "token", "-h", "github.com"], capture_output=True,
                               text=True, timeout=20, env=env, stdin=subprocess.DEVNULL)
            tok = (r.stdout or "").strip()
            if r.returncode == 0 and tok:
                return tok
        except (OSError, subprocess.SubprocessError):
            pass
    return None


# ── download ───────────────────────────────────────────────────────────────

class _StripAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    """GitHub asset downloads redirect to a signed storage URL; never forward
    our token to another host (it would leak, and the storage rejects it)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


_OPENER = urllib.request.build_opener(_StripAuthOnRedirect)


def _get(url: str, token: str, *, accept: str, dest: Optional[Path] = None, limit: int = 0) -> bytes:
    headers = {
        "Accept": accept,
        "User-Agent": "clover-update",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with _OPENER.open(req, timeout=60) as resp:
        if dest is None:
            return resp.read()
        h = hashlib.sha256()
        n = 0
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                n += len(chunk)
                if limit and n > limit:
                    raise ValueError("package larger than the manifest says")
                h.update(chunk)
                f.write(chunk)
        return h.hexdigest().encode()


def _release(ctx: SwapContext, token: str) -> dict:
    base = f"{ctx.api_base}/repos/{ctx.repo}/releases"
    if not ctx.release_tag:
        return json.loads(_get(f"{base}/latest", token, accept="application/vnd.github+json"))
    # Drafts/prereleases (release candidates) are not "latest"; list and match.
    for rel in json.loads(_get(f"{base}?per_page=50", token, accept="application/vnd.github+json")):
        if rel.get("tag_name") == ctx.release_tag:
            return rel
    raise LookupError(f"release {ctx.release_tag} not found")


def verify_manifest(manifest: bytes, sig_b64: bytes, public_key_b64: str) -> dict:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64.strip()))
    try:
        key.verify(base64.b64decode(sig_b64.strip()), manifest)
    except InvalidSignature as exc:
        raise ValueError("manifest signature does not match") from exc
    data = json.loads(manifest.decode("utf-8"))
    if data.get("schema") != 1:
        raise ValueError("unknown manifest schema")
    if data.get("appId") != APP_ID:
        raise ValueError("manifest is for another app")
    if data.get("environment") != ENVIRONMENT:
        raise ValueError("manifest environment mismatch")
    return data


# ── old app identifiers (exact, per OS) ────────────────────────────────────

def _bundle_id(app: Path) -> Optional[str]:
    try:
        return plistlib.loads((app / "Contents" / "Info.plist").read_bytes()).get("CFBundleIdentifier")
    except Exception:
        return None


def is_our_app(app: Path) -> bool:
    """True only for an installed macOS app carrying our release bundle id."""
    return _bundle_id(app) == APP_ID


def _is_old_linux_launcher(path: Path, install_dir: Path) -> bool:
    """clover.desktop written by linux_desktop_entry.py: Exec runs `clover desktop`
    (or the old build inside the install dir) and StartupWMClass=Clover."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    execs = [l[5:].strip() for l in text.splitlines() if l.startswith("Exec=")]
    if "StartupWMClass=Clover" not in text or not execs:
        return False
    ex = execs[0]
    return ex.endswith("clover desktop") or str(install_dir / "apps" / "desktop") in ex


def _powershell(script: str, env_extra: dict, **kw) -> subprocess.CompletedProcess:
    """Run a PowerShell snippet; inputs travel in environment variables
    (``powershell -Command`` does not pass trailing arguments as $args)."""
    env = dict(os.environ)
    env.update(env_extra)
    flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-Command", script], env=env, stdin=subprocess.DEVNULL,
                          creationflags=flags, **kw)


def _windows_lnk_target(path: Path, attempts: int = 3) -> Optional[str]:
    """Target of a .lnk. A PowerShell/COM start-up during a busy update can
    time out or answer empty (Windows 11 VM, 2026-12-04: the Start-menu
    shortcut read as "not ours" mid-update, then read fine in 0.3 s), so an
    empty or failed read is retried before it counts as "no target"."""
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:CLOVER_LNK);"
          "[Console]::Out.Write($s.TargetPath)")
    for i in range(attempts):
        try:
            r = _powershell(ps, {"CLOVER_LNK": str(path)}, capture_output=True, text=True, timeout=30)
            out = (r.stdout or "").strip()
            if out:
                return out
        except (OSError, subprocess.SubprocessError):
            pass
        if i + 1 < attempts:
            time.sleep(1.0)
    return None


def old_app_identifiers(
    platform_key: str,
    *,
    home: Path,
    install_dir: Path,
    xdg_data: Optional[Path] = None,
    system_applications: Path = Path("/Applications"),
    appdata: Optional[Path] = None,
    lnk_target: Callable[[Path], Optional[str]] = _windows_lnk_target,
    exclude: Optional[Path] = None,
) -> List[OldItem]:
    """Everything the old desktop app left, matched by exact identifier.

    Source of truth: RECON.md §6 (core main 5a52b0f6). Never pattern-matched
    by name alone; app data dirs are deliberately NOT listed (kept on disk).
    """
    out: List[OldItem] = []
    os_ = _os(platform_key)
    release = install_dir / "apps" / "desktop" / "release"
    if release.is_dir():
        out.append(OldItem("old-build:apps/desktop/release", release))
    if os_ == "linux":
        entry = (xdg_data or home / ".local" / "share") / "applications" / OLD_LINUX_LAUNCHER
        if entry.is_file() and _is_old_linux_launcher(entry, install_dir):
            out.append(OldItem(f"linux-launcher:{OLD_LINUX_LAUNCHER}", entry))
    elif os_ == "macos":
        for folder in (system_applications, home / "Applications"):
            # Old builds, matched by bundle id (never by name alone): the old
            # com.cloverc1.clover app and "Clover Fork.app" (ca.cloverai.desktop).
            for name in ("Clover.app", "Clover Fork.app"):
                app = folder / name
                if exclude is not None and app == exclude:
                    continue
                bid = _bundle_id(app) if app.is_dir() else None
                if bid in RETIRED_APP_IDS:
                    out.append(OldItem(f"mac-app:{bid}:{app}", app))
    elif os_ == "windows":
        appdata = appdata or home / "AppData" / "Roaming"
        old_root = str(release).lower().replace("/", "\\")
        for lnk in (appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Clover.lnk",
                    home / "Desktop" / "Clover.lnk"):
            if not lnk.is_file():
                continue
            target = (lnk_target(lnk) or "").lower().replace("/", "\\")
            if target.startswith(old_root) and target.endswith("clover.exe"):
                out.append(OldItem(f"windows-shortcut:{lnk.name}:{lnk.parent.name}", lnk))
    return out


# ── processes ──────────────────────────────────────────────────────────────

def _run(ctx: SwapContext, args: list, **kw):
    if ctx.command_log is not None:
        ctx.command_log.append(list(args))
    return subprocess.run(args, **kw)


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _norm_path(p: str) -> str:
    p = str(p).replace("\\", "/").rstrip("/")
    # Windows paths compare case-insensitively (C:\Users\... vs c:\users\...).
    return p.casefold() if (sys.platform == "win32" or re.match(r"^[A-Za-z]:/", p)) else p


def _exe_under(exe: Optional[str], root: Path) -> bool:
    """True only when ``exe`` is a file INSIDE ``root`` (exact path prefix plus
    separator; ``Clover Desktop Old`` or the old app's Clover.exe never match)."""
    if not exe:
        return False
    e = _norm_path(exe)
    roots = {_norm_path(str(root))}
    try:
        roots.add(_norm_path(str(Path(root).resolve())))
    except (OSError, RuntimeError):
        pass
    return any(e.startswith(r + "/") for r in roots if r)


def _default_process_lister(root: Optional[Path] = None) -> list:
    """Every process as (pid, exe). psutil when present; on Windows without it,
    PowerShell CIM (full ExecutablePath, so matching is by exact path, never by
    image name). Filtered to ``root`` when given."""
    out: list = []
    try:
        import psutil
        for p in psutil.process_iter(["exe", "status"]):
            try:
                # A zombie is dead (its parent has not waited on it yet): it
                # holds no files and cannot be stopped, so it is not "running".
                if p.info.get("status") == psutil.STATUS_ZOMBIE:
                    continue
                out.append((p.pid, p.info.get("exe") or ""))
            except Exception:
                pass
    except ImportError:
        if sys.platform != "win32":
            return []
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "Get-CimInstance Win32_Process | Select-Object ProcessId,ExecutablePath | ConvertTo-Json -Compress"],
                capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            data = json.loads(r.stdout or "[]")
        except (OSError, subprocess.SubprocessError, ValueError):
            return []
        for d in (data if isinstance(data, list) else [data]):
            try:
                out.append((int(d.get("ProcessId")), d.get("ExecutablePath") or ""))
            except (TypeError, ValueError, AttributeError):
                pass
    if root is not None:
        out = [(pid, exe) for pid, exe in out if _exe_under(exe, root)]
    return out


def _default_process_killer(pid: int, force: bool) -> None:
    """Stop one process by PID (never by image name)."""
    try:
        import psutil
        try:
            p = psutil.Process(pid)
            p.kill() if force else p.terminate()
        except psutil.Error:
            pass
        return
    except ImportError:
        pass
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/PID", str(pid)] + (["/F"] if force else []),
                           capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.kill(pid, 9 if force else 15)
        except OSError:
            pass


def stop_processes_under(root: Path, ctx=None) -> list:
    """Quit any running copy of the NEW app (exact exe path under root).
    Returns the (pid, exe) still running afterwards."""
    lister = getattr(ctx, "process_lister", None) or (lambda: _default_process_lister(root))
    killer = getattr(ctx, "process_killer", None) or _default_process_killer
    budget = float(getattr(ctx, "cleanup_timeout", 30.0) or 30.0)

    def scan() -> list:
        return [(pid, exe) for pid, exe in lister() if _exe_under(exe, root)]

    # Polite stop, then re-scan until none remain: helpers start late and the
    # main Electron process outlives its children (final-2.1.16 VM W5-fail).
    deadline = time.monotonic() + budget
    polite_until = time.monotonic() + min(10.0, budget / 3)
    asked: set = set()
    rounds = 0
    while True:
        left = scan()
        if not left:
            return []
        rounds += 1
        if time.monotonic() >= deadline or rounds > 400:
            return left
        force = time.monotonic() >= polite_until or rounds > 20
        for pid, _ in left:
            if force or pid not in asked:
                killer(pid, force or pid in asked)
                asked.add(pid)
        _sleep(0.25)


def _remove_tree(ctx, path: Path) -> bool:
    """Delete ``path``; True when it is gone."""
    remover = getattr(ctx, "tree_remover", None) or _rmtree_writable
    # Windows frees a file a moment after the process holding it exits: retry
    # with a short backoff (~10 s total), then check it is really gone.
    for attempt in range(8):
        try:
            if path.is_dir() and not path.is_symlink():
                remover(path)
            else:
                path.unlink(missing_ok=True)
        except OSError:
            pass
        if not os.path.lexists(path):
            return True
        _sleep(min(0.25 * (2 ** attempt), 2.0))
    return not os.path.lexists(path)


def stop_launched(procs: list) -> None:
    for p in procs:
        try:
            p.terminate()
            p.wait(timeout=10)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    procs.clear()


def _graphical_env(ctx: SwapContext) -> Optional[dict]:
    from clover_cli.windows_app_pause import app_env
    env = app_env(ctx)
    if _os(ctx) != "linux" or env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        return env
    # /update from the gateway runs as a systemd user service; the session
    # exports its display variables into the user manager.
    try:
        r = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True,
                           text=True, timeout=10, stdin=subprocess.DEVNULL)
        for line in r.stdout.splitlines():
            k, _, v = line.partition("=")
            if k in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS",
                     "XDG_RUNTIME_DIR", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP"):
                env.setdefault(k, v)
    except (OSError, subprocess.SubprocessError):
        pass
    return env if (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")) else None


def _host_answers(port: int) -> bool:
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/hello", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3):
            return True
    except urllib.error.HTTPError:
        return True  # 401 without a token still proves the host is up
    except Exception:
        return False


def _window_shown_since(ctx: SwapContext, since: float) -> bool:
    ud = user_data_dir(ctx)
    try:
        data = json.loads((ud / "last-launch.json").read_text(encoding="utf-8"))
        at = _dt.datetime.fromisoformat(str(data.get("at")).replace("Z", "+00:00")).timestamp()
        if data.get("windowShown") and at >= since - 2:
            return True
    except (OSError, ValueError, TypeError):
        pass
    try:
        return (ud / "window-size.json").stat().st_mtime >= since - 2
    except OSError:
        return False


HOST_RUN_VALUE = "CloverDesktopHost"  # HKCU Run value the app registers (CONTRACT.md v4)
HOST_SYSTEMD_UNIT = "clover-desktop-host.service"
HOST_LAUNCH_AGENT = f"{APP_ID}.host"


def _uid() -> int:
    """macOS/Linux user id (launchctl gui/<uid>); never reached on Windows."""
    return getattr(os, "getuid", lambda: 0)()


def _windows_run_value(name: str) -> Optional[str]:
    try:
        import winreg  # type: ignore
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            return str(winreg.QueryValueEx(k, name)[0])
    except (ImportError, OSError):
        return None


def _delete_windows_run_value(name: str) -> None:
    try:
        import winreg  # type: ignore
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run",
                            0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except (ImportError, OSError):
        pass


def _exec_start_under(unit_text: str, root: Path) -> bool:
    """True only when the unit's ExecStart program lives inside ``root``
    (a path prefix check, not a substring search of the whole file)."""
    for line in unit_text.splitlines():
        line = line.strip()
        if line.startswith("ExecStart="):
            cmd = line[len("ExecStart="):].lstrip("@-:+!")
            exe = _split_command(cmd)
            return bool(exe) and _exe_under(exe[0], root)
    return False


def forget_registered_host(ctx: SwapContext, root: Path) -> bool:
    """On rollback: stop and unregister the PC-side service the app set up,
    but only when its registration points INTO the removed ``root`` (a host
    installed some other way is never touched). Its data (~/.clover-desktop) stays."""
    os_ = _os(ctx)
    root_s = str(root).lower()
    if os_ == "windows":
        cmd = (ctx.registry_reader or _windows_run_value)(HOST_RUN_VALUE)
        if not cmd or root_s not in cmd.lower():
            return False
        (ctx.registry_deleter or _delete_windows_run_value)(HOST_RUN_VALUE)
        return True
    try:
        if os_ == "linux":
            unit = _xdg_config(ctx) / "systemd" / "user" / HOST_SYSTEMD_UNIT
            if not unit.is_file() or not _exec_start_under(unit.read_text(encoding="utf-8", errors="replace"), root):
                return False
            # The manager must be running the SAME unit we just read; if it
            # loaded another one (the user's real service), leave it alone.
            live = _run(ctx, ["systemctl", "--user", "cat", HOST_SYSTEMD_UNIT], capture_output=True,
                        text=True, timeout=15, stdin=subprocess.DEVNULL)
            if live.returncode != 0 or not _exec_start_under(live.stdout or "", root):
                return False
            _run(ctx, ["systemctl", "--user", "disable", "--now", HOST_SYSTEMD_UNIT],
                 capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
            unit.unlink(missing_ok=True)
            _run(ctx, ["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=30,
                 stdin=subprocess.DEVNULL)
            return True
        if os_ == "macos":
            plist = ctx.home / "Library" / "LaunchAgents" / f"{HOST_LAUNCH_AGENT}.plist"
            if not plist.is_file() or root_s not in plist.read_text(encoding="utf-8", errors="replace").lower():
                return False
            _run(ctx, ["launchctl", "bootout", f"gui/{_uid()}/{HOST_LAUNCH_AGENT}"],
                 capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
            plist.unlink(missing_ok=True)
            return True
    except (OSError, subprocess.SubprocessError):
        return False
    return False


def _write_windows_run_value(name: str, value: str) -> None:
    try:
        import winreg  # type: ignore
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run",
                            0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
    except (ImportError, OSError):
        pass


UNINSTALL_KEY = r"Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\CloverDesktop"
UNINSTALL_FLAG = "--uninstall"


def uninstall_entry(root: Path, exe: Path, version: str) -> dict:
    """What Apps & features shows and runs for the installed app. ``UninstallString`` is the app itself in uninstall
    mode (``Clover.exe --uninstall``: it asks, stops the host, removes the Run key, this entry and the install folder,
    and the data folders only when the person ticks it). Quoted: the install folder has a space."""
    return {
        "DisplayName": "Clover",
        "DisplayVersion": version.split("-")[0],
        "Publisher": "Clover",
        "InstallLocation": str(root),
        "DisplayIcon": f"{exe},0",
        "UninstallString": f'"{exe}" {UNINSTALL_FLAG}',
        "URLInfoAbout": "https://cloverai.ca",
        "NoModify": 1,
        "NoRepair": 1,
    }


def _write_uninstall_entry(values: dict) -> None:
    try:
        import winreg  # type: ignore
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY, 0, winreg.KEY_SET_VALUE) as k:
            for name, value in values.items():
                kind = winreg.REG_DWORD if isinstance(value, int) else winreg.REG_SZ
                winreg.SetValueEx(k, name, 0, kind, value)
    except (ImportError, OSError):
        pass


def _read_uninstall_entry() -> Optional[dict]:
    try:
        import winreg  # type: ignore
        out: dict = {}
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY, 0, winreg.KEY_READ) as k:
            i = 0
            while True:
                try:
                    name, value, kind = winreg.EnumValue(k, i)
                except OSError:
                    break
                if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ, winreg.REG_DWORD):
                    out[name] = value
                i += 1
        return out or None
    except (ImportError, OSError):
        return None


def _delete_uninstall_entry() -> None:
    try:
        import winreg  # type: ignore
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except (ImportError, OSError):
        pass


def write_apps_and_features_entry(ctx: SwapContext, root: Path, exe: Path, version: str) -> None:
    """Windows only; a registry that refuses (security software) never fails an install."""
    if _os(ctx) != "windows":
        return
    try:
        (ctx.uninstall_writer or _write_uninstall_entry)(uninstall_entry(root, exe, version))
    except Exception:  # noqa: BLE001 - best effort, like the Run key
        pass


def read_apps_and_features_entry(ctx: SwapContext) -> Optional[dict]:
    """The entry as it is now (None when absent or not Windows), saved before the swap rewrites it."""
    if _os(ctx) != "windows":
        return None
    try:
        return (ctx.uninstall_reader or _read_uninstall_entry)()
    except Exception:  # noqa: BLE001
        return None


def restore_apps_and_features_entry(ctx: SwapContext, previous: Optional[dict]) -> None:
    """Rollback: exactly the entry from before the swap, or none if there was none."""
    if previous:
        try:
            (ctx.uninstall_writer or _write_uninstall_entry)(dict(previous))
        except Exception:  # noqa: BLE001
            pass
    else:
        remove_apps_and_features_entry(ctx)


def remove_apps_and_features_entry(ctx: SwapContext) -> None:
    if _os(ctx) != "windows":
        return
    try:
        (ctx.uninstall_deleter or _delete_uninstall_entry)()
    except Exception:  # noqa: BLE001
        pass


def _host_registration_file(ctx: SwapContext) -> Optional[Path]:
    os_ = _os(ctx)
    if os_ == "linux":
        return _xdg_config(ctx) / "systemd" / "user" / HOST_SYSTEMD_UNIT
    if os_ == "macos":
        return ctx.home / "Library" / "LaunchAgents" / f"{HOST_LAUNCH_AGENT}.plist"
    return None


def host_data_dir(ctx: SwapContext) -> Path:
    """The PC-side service's data folder the new app creates (CONTRACT.md)."""
    return ctx.home / ".clover-desktop"


def snapshot_host_registration(ctx: SwapContext) -> dict:
    """Before the new app's first launch: what host registration and data
    folder exist, so a failed start can put back exactly this."""
    snap: dict = {"at": time.time(),
                  "data_existed": {str(p): p.exists() for p in _new_data_dirs(ctx)}}
    if _os(ctx) == "windows":
        snap["run_value"] = (ctx.registry_reader or _windows_run_value)(HOST_RUN_VALUE)
        return snap
    f = _host_registration_file(ctx)
    try:
        snap["file"] = f.read_bytes() if f is not None and f.is_file() else None
    except OSError:
        snap["file"] = None
    return snap


def _new_data_dirs(ctx: SwapContext) -> List[Path]:
    """The NEW app's data folders (host data + its window's user data); the
    old app's (e.g. %APPDATA%\\Clover) is never in this list."""
    return [host_data_dir(ctx), user_data_dir(ctx)]


def _rmtree_writable(path: Path) -> None:
    """rmtree that also removes read-only entries (git makes its object files
    read-only, and Windows refuses to delete those): make the entry and its
    folder writable, then retry once."""
    import stat

    def retry(func, p, _exc):
        try:
            os.chmod(os.path.dirname(p), stat.S_IRWXU)
            os.chmod(p, stat.S_IRWXU if os.path.isdir(p) else stat.S_IWRITE | stat.S_IREAD)
            func(p)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:  # Python 3.11 (the Windows installs): same retry through onerror
        shutil.rmtree(path, onerror=lambda f, p, e: retry(f, p, e[1]))


def _all_written_since(path: Path, since: float) -> bool:
    """True when every entry under ``path`` was written at or after ``since``
    (i.e. it is all the failed launch's own output). Anything older, or
    anything unreadable, means in doubt."""
    try:
        for p in path.rglob("*"):
            if p.lstat().st_mtime < since - 2:
                return False
        return True
    except OSError:
        return False


def undo_host_registration(ctx: SwapContext, root: Path, snap: dict) -> List[str]:
    """After a failed start: undo what the new app registered at launch.
    Only a registration that now points INTO ``root`` and differs from the
    pre-launch snapshot is touched; it goes back to exactly that snapshot
    (deleted if there was none). A new-app data folder is removed only if it
    did not exist before the launch and everything in it was written during
    the launch; otherwise it stays and is named. Returns what was left alone."""
    kept: List[str] = []
    os_ = _os(ctx)
    root_s = str(root).lower()
    try:
        if os_ == "windows":
            now = (ctx.registry_reader or _windows_run_value)(HOST_RUN_VALUE)
            before = snap.get("run_value")
            if now and now != before and root_s in now.lower():
                if before is None:
                    (ctx.registry_deleter or _delete_windows_run_value)(HOST_RUN_VALUE)
                else:
                    (ctx.registry_writer or _write_windows_run_value)(HOST_RUN_VALUE, before)
        else:
            f = _host_registration_file(ctx)
            before = snap.get("file")
            now_b = f.read_bytes() if f is not None and f.is_file() else None
            if f is not None and now_b is not None and now_b != before \
                    and root_s in now_b.decode("utf-8", "replace").lower():
                if os_ == "linux":
                    _run(ctx, ["systemctl", "--user", "disable", "--now", HOST_SYSTEMD_UNIT],
                         capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
                else:
                    _run(ctx, ["launchctl", "bootout", f"gui/{_uid()}/{HOST_LAUNCH_AGENT}"],
                         capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
                if before is None:
                    f.unlink(missing_ok=True)
                else:
                    f.write_bytes(before)
                if os_ == "linux":
                    _run(ctx, ["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=30,
                         stdin=subprocess.DEVNULL)
                    if before is not None:
                        _run(ctx, ["systemctl", "--user", "enable", "--now", HOST_SYSTEMD_UNIT],
                             capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
                elif before is not None:
                    _run(ctx, ["launchctl", "bootstrap", f"gui/{_uid()}", str(f)],
                         capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        kept.append(f"host registration: {exc}")
    existed = snap.get("data_existed") or {}
    for data in _new_data_dirs(ctx):
        if existed.get(str(data), True) or not data.is_dir() or data.is_symlink():
            continue  # it was there before the swap (or unknown): never touched
        if _all_written_since(data, snap.get("at", time.time())):
            if not _remove_tree(ctx, data):  # e.g. a file still locked on Windows: say so
                kept.append(f"{data} could not be fully removed")
        else:
            kept.append(f"{data} kept (holds files older than the launch)")
    return kept


def _split_command(cmd: str) -> List[str]:
    cmd = cmd.strip()
    if cmd.startswith('"'):
        exe, _, rest = cmd[1:].partition('"')
    else:
        exe, _, rest = cmd.partition(" ")
    return [exe, *rest.split()]


def restart_registered_host(ctx: SwapContext, root: Path) -> Optional[str]:
    """(Re)start the PC-side service the app registered earlier, but only when
    that registration points INTO ``root`` (never someone else's host)."""
    os_ = _os(ctx)
    root_s = str(root).lower()
    try:
        if os_ == "windows":
            cmd = (ctx.registry_reader or _windows_run_value)(HOST_RUN_VALUE)
            if not cmd or root_s not in cmd.lower():
                return None
            argv = _split_command(cmd)
            if ctx.command_log is not None:
                ctx.command_log.append(["start-host", *argv])
            from clover_cli.windows_app_pause import app_env
            flags = 0x00000008 | 0x00000200 | 0x08000000 if sys.platform == "win32" else 0
            subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, cwd=str(Path(argv[0]).parent), creationflags=flags,
                             env=app_env(ctx))
            return "windows-run-key"
        if os_ == "linux":
            r = _run(ctx, ["systemctl", "--user", "cat", HOST_SYSTEMD_UNIT], capture_output=True,
                     text=True, timeout=15, stdin=subprocess.DEVNULL)
            if r.returncode != 0 or root_s not in r.stdout.lower():
                return None
            _run(ctx, ["systemctl", "--user", "restart", HOST_SYSTEMD_UNIT], capture_output=True,
                 timeout=30, stdin=subprocess.DEVNULL)
            return "systemd-user"
        if os_ == "macos":
            plist = ctx.home / "Library" / "LaunchAgents" / f"{HOST_LAUNCH_AGENT}.plist"
            if not plist.is_file() or root_s not in plist.read_text(encoding="utf-8", errors="replace").lower():
                return None
            _run(ctx, ["launchctl", "kickstart", "-k", f"gui/{_uid()}/{HOST_LAUNCH_AGENT}"],
                 capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
            return "launchd"
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def launch_and_confirm(ctx: SwapContext, exe: Path) -> tuple[bool, str]:
    env = _graphical_env(ctx)
    if env is None:
        return False, "no-display"
    started = time.time()
    kw: dict = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env=env, cwd=str(exe.parent))
    if sys.platform == "win32":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    args = [str(exe)]
    if (sys.platform.startswith("linux") and env.get("INVOCATION_ID")
            and shutil.which("systemd-run")):
        # Started from a systemd service (chat /update runs inside the gateway
        # unit): give the app its own scope so a gateway restart can't kill it.
        args = ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                f"--unit=clover-desktop-{int(started)}", *args]
    if ctx.command_log is not None:
        ctx.command_log.append(args)
    proc = subprocess.Popen(args, **kw)
    if ctx.on_launch:
        ctx.on_launch(proc)
    host = window = False
    deadline = started + ctx.confirm_timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False, f"exited with code {proc.returncode}"
        host = host or _host_answers(ctx.host_port)
        window = window or _window_shown_since(ctx, started)
        if host and window and time.time() - started >= ctx.min_alive:
            return True, "up"
        time.sleep(0.25)
    try:
        proc.terminate()
    except Exception:
        pass
    return False, f"not confirmed (host={host}, window={window})"


# ── unpack / launchers ─────────────────────────────────────────────────────

def _unpack(ctx: SwapContext, archive: Path, staging: Path, top_name: Optional[str] = None) -> Path:
    os_ = _os(ctx)
    if os_ == "linux":
        with tarfile.open(archive) as tf:
            if hasattr(tarfile, "data_filter"):
                tf.extractall(staging, filter="tar")
            else:  # pragma: no cover - py<3.12
                for m in tf.getmembers():
                    if m.name.startswith("/") or ".." in Path(m.name).parts:
                        raise ValueError("unsafe path in package")
                tf.extractall(staging)
        top = staging / (top_name or "clover-desktop")
    elif os_ == "macos":
        # ditto keeps the bundle's symlinks, modes and ad-hoc signature.
        _run(ctx, ["/usr/bin/ditto", "-x", "-k", str(archive), str(staging)], check=True,
             stdin=subprocess.DEVNULL, capture_output=True)
        top = staging / (top_name or "Clover.app")
    else:
        with zipfile.ZipFile(archive) as zf:
            for n in zf.namelist():
                if n.startswith(("/", "\\")) or ".." in Path(n).parts:
                    raise ValueError("unsafe path in package")
            zf.extractall(staging)
        top = staging / (top_name or "Clover")
    if not top.is_dir():
        raise ValueError("package layout does not match the contract")
    return top


def _write_linux_launcher(ctx: SwapContext, root: Path, exe: Path) -> Path:
    apps = _xdg_data(ctx) / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    path = apps / LINUX_LAUNCHER
    icon = root / "resources" / "clover.png"
    path.write_text(
        "[Desktop Entry]\nType=Application\nName=Clover\nComment=Your Clover agent\n"
        f"Exec={exe} %U\nIcon={icon}\nTerminal=false\n"
        "Categories=Utility;\nStartupWMClass=Clover\n"
        "MimeType=x-scheme-handler/cloverapp;\n",
        encoding="utf-8",
    )
    os.chmod(path, 0o644)
    return path


def _write_windows_shortcuts(ctx: SwapContext, root: Path, exe: Path, places: List[Path]) -> List[Path]:
    if ctx.lnk_writer is not None:
        ctx.lnk_writer(exe, list(places))
        return places
    ps = ("$sh=New-Object -ComObject WScript.Shell;"
          "foreach($l in ($env:CLOVER_LNKS -split '\\|')){"
          "New-Item -ItemType Directory -Force -Path (Split-Path -Parent $l)|Out-Null;"
          "$s=$sh.CreateShortcut($l);$s.TargetPath=$env:CLOVER_EXE;$s.WorkingDirectory=$env:CLOVER_ROOT;"
          "$s.IconLocation=\"$($env:CLOVER_EXE),0\";$s.Save()}")
    if ctx.command_log is not None:
        ctx.command_log.append(["powershell-shortcuts", str(exe), *map(str, places)])
    _powershell(ps, {"CLOVER_EXE": str(exe), "CLOVER_ROOT": str(root),
                     "CLOVER_LNKS": "|".join(map(str, places))},
                check=True, capture_output=True, timeout=60)
    return places


def launcher_places(ctx: SwapContext, removed: List[dict]) -> List[Path]:
    """Every launcher file the swap is about to write (and may overwrite)."""
    os_ = _os(ctx)
    if os_ == "linux":
        return [_xdg_data(ctx) / "applications" / LINUX_LAUNCHER]
    if os_ == "windows":
        start = _appdata(ctx) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Clover.lnk"
        places = {start} | {Path(r["path"]) for r in removed if r["id"].startswith("windows-shortcut:")}
        return sorted(places)
    return []  # macOS: the .app in ~/Applications is the launcher


def backup_launchers(places: List[Path], backup: Path) -> List[dict]:
    """Copy every launcher that exists before it is overwritten, recognised as
    the old app's or not, so rollback puts back exactly what was there."""
    saved: List[dict] = []
    for i, p in enumerate(places):
        if p.is_file():
            dst = backup / "launchers" / f"{i}-{p.name}"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst)
            saved.append({"path": str(p), "backup": str(dst)})
    return saved


def _lnk_reader(ctx: SwapContext) -> Callable[[Path], Optional[str]]:
    return ctx.lnk_reader or _windows_lnk_target


def restore_launchers(places: List[Path], saved: List[dict]) -> None:
    """Put each place back as it was when ``saved`` was taken: the saved
    copy where one existed, nothing where none did."""
    have = {r["path"]: Path(r["backup"]) for r in saved}
    for p in places:
        b = have.get(str(p))
        if b is not None and b.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(b, p)
        elif b is None:
            _rm(p)


def repair_windows_shortcuts(ctx: SwapContext, places: List[Path], old_targets: dict) -> List[str]:
    """After rollback no shortcut may point at a missing app. The new
    Electron app rewrites Start Menu\\Programs\\Clover.lnk to itself (its
    toast shortcut) at launch and again later, so a restored copy can still
    be the new app's: point it back at the target recorded before the swap
    when that exists, else remove it."""
    read = _lnk_reader(ctx)
    fixed: List[str] = []
    for p in places:
        if not p.is_file():
            continue
        target = read(p) or ""
        if target and Path(target).exists():
            continue
        old = old_targets.get(str(p))
        if old and Path(old).exists():
            _write_windows_shortcuts(ctx, Path(old).parent, Path(old), [p])
            fixed.append(f"{p} -> {old}")
        else:
            _rm(p)
            fixed.append(f"{p} removed")
    return fixed


def _write_launchers(ctx: SwapContext, root: Path, removed: List[dict], exe: Path) -> List[str]:
    os_ = _os(ctx)
    if os_ == "linux":
        return [str(_write_linux_launcher(ctx, root, exe))]
    if os_ == "windows":
        return [str(p) for p in _write_windows_shortcuts(ctx, root, exe, launcher_places(ctx, removed))]
    return []


# ── swap ───────────────────────────────────────────────────────────────────

def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dst)
    except OSError:
        shutil.move(str(src), str(dst))


def _rm(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


MSG_DISABLED = "Desktop app updates are off in config.yaml (updates.desktop_app), so your desktop app stays as it is."


def swap_desktop(ctx: SwapContext) -> SwapResult:
    if not ctx.desktop_app:
        return SwapResult("disabled", MSG_DISABLED)
    if not ctx.platform_key:
        return SwapResult("kept_old", MSG_NOT_SHIPPED, "unsupported platform")
    root = install_root(ctx)
    if _os(ctx) == "macos" and root.exists() and _bundle_id(root) not in ({APP_ID} | RETIRED_APP_IDS):
        # Someone else's app sits at our path: leave it alone.
        return SwapResult("kept_old", MSG_START, f"foreign app at install path ({_bundle_id(root)})")
    if ctx.api_base.rstrip("/") == DEFAULT_API or ctx.token_provider is not None:
        # A public repo needs no sign-in; a private one is invisible (404) without it.
        token = (ctx.token_provider or git_credential_token)() or ""
    else:
        token = ""  # test feed (updates.desktop_feed_url): never send a GitHub sign-in
    pub = ctx.public_key_b64 or public_key_b64_default()
    if not pub:
        return SwapResult("kept_old", MSG_VERIFY, "public key missing from core")

    try:
        rel = _release(ctx, token)
        assets = {a["name"]: a for a in rel.get("assets", [])}
    except urllib.error.HTTPError as exc:
        if not token and exc.code in (401, 403, 404):
            return SwapResult("kept_old", MSG_NO_CREDENTIAL, f"release: {exc}")
        return SwapResult("kept_old", MSG_DOWNLOAD, f"release: {exc}")
    except Exception as exc:
        return SwapResult("kept_old", MSG_DOWNLOAD, f"release: {exc}")
    if "desktop-manifest.json" not in assets or "desktop-manifest.json.sig" not in assets:
        # A release without desktop assets (e.g. core shipped before the app
        # packages were attached): nothing to install yet, not an error.
        return SwapResult("kept_old", MSG_NOT_SHIPPED, f"no desktop assets on {rel.get('tag_name')}")
    try:
        man_b = _get(assets["desktop-manifest.json"]["url"], token, accept="application/octet-stream")
        sig_b = _get(assets["desktop-manifest.json.sig"]["url"], token, accept="application/octet-stream")
    except Exception as exc:
        return SwapResult("kept_old", MSG_DOWNLOAD, f"manifest: {exc}")
    try:
        manifest = verify_manifest(man_b, sig_b, pub)
    except Exception as exc:
        return SwapResult("kept_old", MSG_VERIFY, str(exc))
    entry = (manifest.get("assets") or {}).get(ctx.platform_key)
    if not entry:
        return SwapResult("kept_old", MSG_NOT_SHIPPED, "no asset for this OS")
    version = str(manifest["version"])
    if manifest.get("hostPort"):
        ctx.host_port = ctx.host_port if ctx.host_port != HOST_PORT else int(manifest["hostPort"])

    root = install_root(ctx)
    receipt = read_receipt(ctx)
    if receipt and receipt.get("version") == version and Path(receipt.get("exec") or app_executable(ctx, root)).exists():
        # An install from before the entry existed, or one security software removed it from: put it back.
        write_apps_and_features_entry(ctx, root, Path(receipt.get("exec") or app_executable(ctx, root)), version)
        return SwapResult("up_to_date", MSG_UP_TO_DATE)

    work = root.parent
    work.mkdir(parents=True, exist_ok=True)
    short = _space_short_mb(work, entry)
    if short:
        return SwapResult("kept_old", MSG_NO_SPACE.format(mb=short), "not enough disk space")
    tmp = Path(tempfile.mkdtemp(prefix=".clover-desktop-", dir=work))
    try:
        archive = tmp / entry["name"]
        try:
            asset = assets[entry["name"]]
            digest = _get(asset["url"], token, accept="application/octet-stream", dest=archive,
                          limit=int(entry["size"]))
        except Exception as exc:
            return SwapResult("kept_old", MSG_DOWNLOAD, f"package: {exc}")
        if archive.stat().st_size != int(entry["size"]) or digest.decode() != entry["sha256"].lower():
            return SwapResult("kept_old", MSG_VERIFY, "sha256/size mismatch")
        try:
            parts = Path(str(entry.get("exec") or "").replace("\\", "/")).parts
            top = _unpack(ctx, archive, tmp / "x", parts[0] if parts else None)
        except Exception as exc:
            return SwapResult("kept_old", MSG_VERIFY, f"unpack: {exc}")
        with _in_progress(ctx, "swap"):
            return _install_confirm_remove(ctx, top, root, version, entry)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _install_confirm_remove(ctx: SwapContext, top: Path, root: Path, version: str, entry: dict) -> SwapResult:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = state_dir(ctx) / "backup" / stamp
    previous = None  # an earlier new-app install being upgraded
    displaced = None  # an OLD app sitting at our install path (macOS ~/Applications/Clover.app)

    displaced_id = OLD_APP_ID
    if root.exists():
        _quit_mac_app(ctx, root)
        stop_processes_under(root, ctx)
        displaced_id = _bundle_id(root) or OLD_APP_ID
        if _os(ctx) == "macos" and _bundle_id(root) in RETIRED_APP_IDS:
            displaced = backup / "displaced" / root.name
            _move(root, displaced)
        else:
            previous = backup / "previous" / root.name
            _move(root, previous)
    _move(top, root)

    def undo_install() -> List[str]:
        stuck = [] if _remove_tree(ctx, root) else [str(root)]
        if previous is not None and previous.exists():
            _move(previous, root)
        if displaced is not None and displaced.exists():
            _move(displaced, root)
        return stuck

    exe = manifest_executable(ctx, root, entry)
    if not exe.exists():
        undo_install()
        return SwapResult("kept_old", MSG_VERIFY, "executable missing")

    # Identify the old app and copy every launcher the swap may replace BEFORE
    # the new app starts: on Windows the new app rewrites the Start-menu
    # Clover.lnk to itself within a second of launch (rc2 VM W5-16), so
    # anything read afterwards is already the new app's.
    old_items = old_app_identifiers(
        ctx.platform_key, home=ctx.home, install_dir=ctx.install_dir, xdg_data=_xdg_data(ctx),
        system_applications=ctx.system_applications, appdata=_appdata(ctx), exclude=root,
        lnk_target=_lnk_reader(ctx),
    )
    shortcut_items = [{"id": i.id, "path": str(i.path)} for i in old_items if i.id.startswith("windows-shortcut:")]
    places = launcher_places(ctx, shortcut_items)
    old_targets: dict = {}
    if _os(ctx) == "windows":
        for p in places:
            if p.is_file():
                old_targets[str(p)] = _lnk_reader(ctx)(p)
    previous_uninstall = read_apps_and_features_entry(ctx)  # before launch, like the launchers
    errors: List[str] = []
    replaced: List[dict] = []
    try:
        replaced = backup_launchers(places, backup)
    except Exception as exc:
        errors.append(f"launcher backup: {exc}")

    def undo_launchers() -> None:
        restore_launchers(places, replaced)
        shutil.rmtree(backup, ignore_errors=True)
    # Moving the earlier install aside stopped its PC-side service; the app
    # only starts that service when it is not registered yet, so restart the
    # registered one (it points at the same stable path, now the new files).
    # What host registration / data folder exist now: the new app registers
    # its PC-side service at launch, and a failed start must undo exactly that.
    host_snap = snapshot_host_registration(ctx)
    restart_registered_host(ctx, root)
    ok, why = launch_and_confirm(ctx, exe)
    if not ok:
        running = stop_processes_under(root, ctx)
        kept = [f"still running from {root}: pid {pid} {exe}" for pid, exe in running]
        kept += undo_host_registration(ctx, root, host_snap)
        stuck = undo_install()
        undo_launchers()
        stuck += [k.split(" could not be fully removed")[0] for k in kept if k.endswith("could not be fully removed")]
        if stuck:
            kept.append("could not remove: " + ", ".join(stuck))
            msg = MSG_START_LEFTOVERS.format(paths=", ".join(stuck))
        else:
            msg = MSG_NO_DISPLAY if why == "no-display" else MSG_START
        return SwapResult("kept_old", msg, "; ".join([why, *kept]))

    # Confirmed: now and only now retire the old app, by exact identifiers.
    # Quit whatever still runs from the old app's folder first (its window, tray
    # icon and helper processes), or it keeps competing with the new app and
    # holds its files open while they are moved.
    for item in old_items:
        if item.path.is_dir():
            for pid, exe_left in stop_processes_under(item.path, ctx):
                errors.append(f"old app {item.path} could not be quit: pid {pid} {exe_left}")
    removed: List[dict] = []
    if displaced is not None:
        removed.append({"id": f"mac-app:{displaced_id}:{root}", "path": str(root), "backup": str(displaced)})
    for item in old_items:
        dst = backup / "removed" / item.id.replace(":", "_").replace("/", "_").replace("\\", "_")
        try:
            if item.id.startswith("windows-shortcut:"):
                # Its pre-launch copy is the truth (the live file may already
                # be the new app's); it is overwritten below anyway.
                saved = next(Path(r["backup"]) for r in replaced if r["path"] == str(item.path))
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(saved, dst)
            else:
                _move(item.path, dst)
                if os.path.lexists(item.path):
                    raise OSError("old app is still in place after the move")
            removed.append({"id": item.id, "path": str(item.path), "backup": str(dst)})
        except (OSError, StopIteration) as exc:
            errors.append(f"{item.path}: {exc}")

    # From here on nothing may abort before the receipt is written: the old
    # app is already moved aside, and the receipt is what rollback reads.
    launchers: List[str] = []
    try:
        launchers = _write_launchers(ctx, root, removed, exe)
    except Exception as exc:  # a shortcut that can't be written must not strand the swap
        errors.append(f"launchers: {exc}")

    write_apps_and_features_entry(ctx, root, exe, version)

    reclaimed: List[str] = []
    nm = ctx.install_dir / "apps" / "desktop" / "node_modules"
    if nm.is_dir():
        shutil.rmtree(nm, ignore_errors=True)
        reclaimed.append(str(nm))

    rec = {
        "schema": 1,
        "version": version,
        "appId": APP_ID,
        "platform": ctx.platform_key,
        "root": str(root),
        "exec": str(exe),
        "sha256": entry["sha256"],
        "launchers": launchers,
        "replaced_launchers": replaced,
        "launcher_targets": old_targets,
        "previous_uninstall": previous_uninstall,
        "removed": removed,
        "previous": str(previous) if previous else None,
        "reclaimed": reclaimed,
        "errors": errors,
        "at": _now(),
    }
    state_dir(ctx).mkdir(parents=True, exist_ok=True)
    tmp_rec = receipt_path(ctx).with_suffix(".tmp")
    tmp_rec.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    os.replace(tmp_rec, receipt_path(ctx))
    left = [e for e in errors if e.startswith("old app ") or "still in place" in e]
    msg = MSG_DONE
    if left:
        msg += " The old desktop app could not be fully removed: " + "; ".join(left)
    return SwapResult("installed", msg, "; ".join(errors))


def rollback(ctx: SwapContext) -> SwapResult:
    rec = read_receipt(ctx)
    if not rec:
        return SwapResult("nothing_to_roll_back", "There is no desktop app change to undo.")
    gone = _backup_removed_message(ctx, rec)
    if gone:
        return SwapResult("backup_removed", gone)
    with _in_progress(ctx, "rollback"):
        return _rollback(ctx, rec)


def _rollback(ctx: SwapContext, rec: dict) -> SwapResult:
    root = Path(rec["root"])
    missing = []
    if root.exists():
        missing += [f"{exe} (still running)" for _, exe in stop_processes_under(root, ctx)]
    if not rec.get("previous"):
        forget_registered_host(ctx, root)
    if not _remove_tree(ctx, root):
        missing.append(f"{root} (could not be removed)")
    for l in rec.get("launchers", []):
        _rm(Path(l))
    # Launchers that existed before the swap (ours or not) go back exactly;
    # ones the swap created new stay deleted.
    for r in rec.get("replaced_launchers", []):
        b, p = Path(r["backup"]), Path(r["path"])
        if b.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(b, p)
        else:
            missing.append(r["path"])
    if rec.get("previous") and Path(rec["previous"]).exists():
        _move(Path(rec["previous"]), root)
    for r in rec.get("removed", []):
        b, p = Path(r["backup"]), Path(r["path"])
        if b.exists():
            _move(b, p)
        else:
            missing.append(r["path"])
    if _os(rec.get("platform") or ctx) == "windows":
        restore_apps_and_features_entry(ctx, rec.get("previous_uninstall"))
        lnks = {*rec.get("launchers", []), *(r["path"] for r in rec.get("replaced_launchers", [])),
                *(r["path"] for r in rec.get("removed", []) if r["id"].startswith("windows-shortcut:"))}
        repair_windows_shortcuts(ctx, sorted(Path(p) for p in lnks), rec.get("launcher_targets") or {})
    os.replace(receipt_path(ctx), receipt_path(ctx).with_name(f"swap-receipt.rolled-back-{int(time.time())}.json"))
    if missing:
        return SwapResult("rolled_back", "The previous desktop app is back, but some parts could not be restored.",
                          ", ".join(missing))
    return SwapResult("rolled_back", "The previous desktop app is back.")


# ── old-app backup retention ───────────────────────────────────────────────

IN_PROGRESS_NAME = "swap-in-progress"
PRUNED_NAME = "backup-pruned.json"
_STALE_IN_PROGRESS_SECONDS = 24 * 3600  # a crashed swap must not block pruning forever
DEFAULT_BACKUP_DAYS = 7
_STAMP_FORMAT = "%Y%m%d-%H%M%S"


class _in_progress:
    """Marks a swap or rollback as running so the prune leaves every backup alone."""

    def __init__(self, ctx: SwapContext, what: str):
        self.path = state_dir(ctx) / IN_PROGRESS_NAME
        self.what = what

    def __enter__(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"what": self.what, "pid": os.getpid(), "at": _now()}),
                                 encoding="utf-8")
        except OSError:
            pass
        return self

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except OSError:
            pass
        return False


def desktop_backup_days(config: Optional[dict] = None) -> int:
    """config.yaml ``updates.desktop_backup_days`` (default 7; 0 keeps backups forever)."""
    if config is None:
        try:
            from clover_cli.config import load_config
            config = load_config() or {}
        except Exception:
            config = {}
    val = ((config or {}).get("updates") or {}).get("desktop_backup_days", DEFAULT_BACKUP_DAYS)
    if isinstance(val, bool) or val is None:
        return DEFAULT_BACKUP_DAYS
    try:
        days = int(float(str(val).strip()))
    except (TypeError, ValueError):
        return DEFAULT_BACKUP_DAYS
    return days if days >= 0 else DEFAULT_BACKUP_DAYS


@dataclass
class PruneResult:
    removed: List[Path] = field(default_factory=list)
    failed: List[Path] = field(default_factory=list)
    skipped_reason: str = ""


def _backup_root(ctx: SwapContext) -> Path:
    return state_dir(ctx) / "backup"


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _prune_target_allowed(ctx: SwapContext, target: Path) -> bool:
    """True only for a real (non-link) direct child of <CLOVER_HOME>/desktop/backup
    that does not hold, and is not inside, the active install or a data folder."""
    try:
        if target.is_symlink() or not target.is_dir():
            return False
        root = _backup_root(ctx).resolve()
        real = target.resolve()
        if real.parent != root or real == root:
            return False
        protected = [Path(ctx.clover_home).resolve(), Path(ctx.install_dir).resolve()]
        rec = read_receipt(ctx) or {}
        for key in ("root", "exec"):
            if rec.get(key):
                protected.append(Path(rec[key]).resolve())
        for tail in (user_data_dir, host_data_dir, install_root):
            try:
                protected.append(Path(tail(ctx)).resolve())
            except Exception:
                pass
        for prot in protected:
            if _inside(prot, real):  # the backup holds something live
                return False
            if prot != Path(ctx.clover_home).resolve() and _inside(real, prot):
                return False
        return True
    except OSError:
        return False


def _backup_time(name: str) -> Optional[float]:
    """When the backup was made, from its own stamp (local time, as written by the swap)."""
    try:
        return time.mktime(time.strptime(name, _STAMP_FORMAT))
    except (ValueError, OverflowError):
        return None


def _swap_running(ctx: SwapContext) -> bool:
    rec = read_receipt(ctx) or {}
    if str(rec.get("status") or "") in ("in_progress", "rolling_back"):
        return True
    marker = state_dir(ctx) / IN_PROGRESS_NAME
    try:
        return time.time() - marker.stat().st_mtime < _STALE_IN_PROGRESS_SECONDS
    except OSError:
        return False


def prune_desktop_backups(ctx: SwapContext) -> PruneResult:
    """Delete old-app backups older than ``ctx.desktop_backup_days``. Never raises."""
    res = PruneResult()
    days = int(getattr(ctx, "desktop_backup_days", DEFAULT_BACKUP_DAYS) or 0)
    if days <= 0:
        res.skipped_reason = "keep forever"
        return res
    try:
        root = _backup_root(ctx)
        if root.is_symlink() or not root.is_dir():
            res.skipped_reason = "no backups"
            return res
        if _swap_running(ctx):
            res.skipped_reason = "swap or rollback in progress"
            return res
        cutoff = time.time() - days * 86400
        for entry in sorted(root.iterdir()):
            made = _backup_time(entry.name)
            if made is None or made > cutoff:
                continue  # unreadable stamp or still young: keep
            if not _prune_target_allowed(ctx, entry):
                continue
            if _remove_tree(ctx, entry):
                res.removed.append(entry)
            else:
                res.failed.append(entry)
                logger.warning("desktop backup %s could not be deleted (in use?); leaving it for next time", entry)
        if res.removed:
            _write_pruned_marker(ctx, days, res.removed)
    except Exception as exc:  # housekeeping must never break an update or the gateway
        logger.warning("desktop backup cleanup skipped: %s", exc)
    return res


def _write_pruned_marker(ctx: SwapContext, days: int, removed: List[Path]) -> None:
    try:
        path = state_dir(ctx) / PRUNED_NAME
        old: dict = {}
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        names = sorted({*(old.get("removed") or []), *(p.name for p in removed)})
        path.write_text(json.dumps({"days": days, "at": _now(), "removed": names}), encoding="utf-8")
    except OSError:
        pass


def _backup_removed_message(ctx: SwapContext, rec: dict) -> Optional[str]:
    """Plain sentence when the receipt's old-app backup was deleted by the retention prune."""
    try:
        marker = json.loads((state_dir(ctx) / PRUNED_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    wanted = [rec.get("previous")] + [r.get("backup") for r in rec.get("removed", [])]
    wanted = [Path(w) for w in wanted if w]
    if not wanted or any(w.exists() for w in wanted):
        return None
    days = marker.get("days") or getattr(ctx, "desktop_backup_days", DEFAULT_BACKUP_DAYS)
    return (f"The old desktop app backup was removed after {days} days, so it cannot be restored. "
            "Your current desktop app is unchanged. To get an older app, reinstall it from the release page.")


def prune_desktop_backups_quietly(project_root: Optional[Path] = None, *, clover_home: Optional[Path] = None,
                                  config: Optional[dict] = None) -> PruneResult:
    """Housekeeping entry point (``clover update`` start, gateway startup). Never raises."""
    try:
        from clover_constants import get_clover_home
        home = Path(clover_home) if clover_home else Path(get_clover_home())
        if config is None:
            from clover_cli.config import load_config
            config = load_config() or {}
        ctx = SwapContext(
            platform_key=detect_platform_key(), home=Path.home(), clover_home=home,
            install_dir=Path(project_root or Path(__file__).resolve().parent.parent),
            desktop_backup_days=desktop_backup_days(config),
        )
        return prune_desktop_backups(ctx)
    except Exception as exc:
        logger.warning("desktop backup cleanup skipped: %s", exc)
        return PruneResult(skipped_reason=str(exc))


def update_settings(config: Optional[dict] = None) -> tuple[Optional[str], Optional[str]]:
    """(release tag, feed url) from config.yaml ``updates.desktop_release`` /
    ``updates.desktop_feed_url``; empty = latest release / GitHub."""
    if config is None:
        try:
            from clover_cli.config import load_config
            config = load_config() or {}
        except Exception:
            config = {}
    upd = (config or {}).get("updates") or {}
    tag = str(upd.get("desktop_release") or "").strip() or None
    feed = str(upd.get("desktop_feed_url") or "").strip().rstrip("/") or None
    return tag, feed


def desktop_app_updates_enabled(config: Optional[dict] = None) -> bool:
    """config.yaml ``updates.desktop_app`` (default true)."""
    if config is None:
        try:
            from clover_cli.config import load_config
            config = load_config() or {}
        except Exception:
            config = {}
    val = ((config or {}).get("updates") or {}).get("desktop_app", True)
    if isinstance(val, str):
        return val.strip().lower() not in ("false", "no", "off", "0", "")
    return bool(val) if val is not None else True


def context_from_install(project_root: Path, *, clover_home: Optional[Path] = None,
                         release_tag: Optional[str] = None,
                         config: Optional[dict] = None) -> SwapContext:
    """Swap context for this install. An explicit ``release_tag`` (the
    ``clover desktop --release`` flag) wins over config.yaml."""
    if clover_home is None:
        from clover_constants import get_clover_home
        clover_home = get_clover_home()
    cfg_tag, feed = update_settings(config)
    ctx = SwapContext(
        platform_key=detect_platform_key(),
        home=Path.home(),
        clover_home=Path(clover_home),
        install_dir=Path(project_root),
        release_tag=release_tag or cfg_tag,
        desktop_app=desktop_app_updates_enabled(config),
        desktop_backup_days=desktop_backup_days(config),
    )
    if feed:
        ctx.api_base = feed
    return ctx


def _source_hash() -> Optional[str]:
    import hashlib
    try:
        return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    except OSError:
        return None


# Fingerprint of this file as it was when this interpreter imported it. The
# updater compares it with the file on disk to learn that a pull replaced it.
LOADED_SOURCE_HASH = _source_hash()


def code_changed_since_import() -> bool:
    now = _source_hash()
    return bool(now and LOADED_SOURCE_HASH and now != LOADED_SOURCE_HASH)


def main(argv: Optional[list] = None) -> int:
    """``python -m clover_cli.desktop_swap --from-update``: run the desktop
    step with this (fresh) code. Never fails: the update must not break."""
    import argparse
    ap = argparse.ArgumentParser(prog="clover_cli.desktop_swap")
    ap.add_argument("--from-update", action="store_true")
    ap.add_argument("--project-root", default=None)
    args = ap.parse_args(argv)
    root = Path(args.project_root) if args.project_root else Path(__file__).resolve().parent.parent
    try:
        ctx = context_from_install(root)
        result = swap_desktop(ctx)
    except Exception:  # never let the desktop step break an update
        print("  Your desktop app stays as it is for now.")
        return 0
    mark = "✓" if result.status in ("installed", "up_to_date") else "•"
    print(f"  {mark} {result.message}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
