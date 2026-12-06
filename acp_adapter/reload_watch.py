"""Let a long-running ``clover acp`` process notice that an update landed.

``/update`` replaces the code on disk, but an ACP process keeps the old code
in memory. The server records a fingerprint of its install at startup and
re-checks it (after each finished turn, and on a timer while idle). When the
fingerprint changed and no turn is running, the process exits with code 0 so
the host starts a fresh one on the new code at the next message. Session
history lives in the session DB, so nothing is lost.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

_VERSION_RE = re.compile(r"""^__version__\s*=\s*['"]([^'"]+)['"]""", re.M)


def _git_head(root: Path) -> str:
    """Resolve the install's git HEAD without spawning git ('' if not a repo)."""
    git = root / ".git"
    if git.is_file():  # worktree / submodule pointer
        m = re.match(r"gitdir:\s*(.+)", git.read_text(encoding="utf-8").strip())
        if not m:
            return ""
        git = (root / m.group(1)).resolve()
    head = git / "HEAD"
    if not head.is_file():
        return ""
    text = head.read_text(encoding="utf-8").strip()
    if not text.startswith("ref:"):
        return text
    ref = text.split(":", 1)[1].strip()
    ref_file = git / ref
    if ref_file.is_file():
        return ref_file.read_text(encoding="utf-8").strip()
    packed = git / "packed-refs"
    if packed.is_file():
        for line in packed.read_text(encoding="utf-8").splitlines():
            if line.endswith(" " + ref):
                return line.split()[0]
    return ""


def install_fingerprint(root: Path) -> str:
    """Version string on disk plus git HEAD. Raises on read errors."""
    init = Path(root) / "clover_cli" / "__init__.py"
    m = _VERSION_RE.search(init.read_text(encoding="utf-8"))
    version = m.group(1) if m else ""
    return f"{version}@{_git_head(Path(root))}"


class ReloadWatcher:
    """Decide when an idle ACP process should exit because the install changed."""

    def __init__(
        self,
        root: Path,
        is_busy: Callable[[], bool],
        wake: asyncio.Event,
        interval: float = 60.0,
        grace: float = 1.0,
    ):
        self.root = Path(root)
        self.is_busy = is_busy
        self.wake = wake
        self.interval = interval
        self.grace = grace
        self.baseline = self._safe_fingerprint()

    def _safe_fingerprint(self) -> str | None:
        try:
            return install_fingerprint(self.root)
        except Exception:
            logger.debug("install fingerprint check failed", exc_info=True)
            return None  # fail safe: unknown means "no change"

    def changed(self) -> bool:
        now = self._safe_fingerprint()
        return now is not None and self.baseline is not None and now != self.baseline

    async def wait_for_reload(self) -> None:
        """Return once the install changed and no turn is running."""
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            if self.is_busy() or not self.changed():
                continue
            # Let the just-finished reply flush to the client, then re-check.
            await asyncio.sleep(self.grace)
            if not self.is_busy() and self.changed():
                logger.info("Install changed on disk; exiting so the host restarts acp on the new code")
                return
