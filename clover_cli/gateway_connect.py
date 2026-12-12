"""``clover gateway connect <platform> [--json]`` - machine-readable connect flows.

A platform opts in by defining ``connect_flow(ctx)`` (a generator) in its
adapter module (``plugins/platforms/<name>/adapter.py``, or
``gateway/platforms/<name>.py`` for built-in adapters).  The generator yields
step dicts; this dispatcher prints each one as a JSON line (``--json``) or as
friendly text.  See docs/connect-flow-contract.md.

Steps:
  {"step":"qr","data":"...","hint":"..."}
  {"step":"open_url","url":"...","hint":"..."}
  {"step":"ask","field":"token","label":"...","secret":true}
  {"step":"waiting","text":"..."}
  {"step":"done","account":"..."}
  {"step":"error","text":"..."}

After an ``ask`` step the generator is resumed with the answer string
(``gen.send(value)``); in --json mode the app supplies it on stdin as one JSON
line ``{"field":...,"value":...}``.
"""
from __future__ import annotations

import importlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

PLATFORM_LABELS = {
    "whatsapp": "WhatsApp", "signal": "Signal", "telegram": "Telegram",
    "slack": "Slack", "teams": "Teams",
}
TERMINAL_STEPS = {"done", "error"}


@dataclass
class ConnectContext:
    """What a flow needs: the Clover home to write settings into, and a way to
    ask for typed input."""
    home: Path
    json_mode: bool = False
    stdin: Any = None
    extra: dict = field(default_factory=dict)

    def save_env(self, key: str, value: str) -> None:
        """Write a setting where the setup wizard does (<home>/.env)."""
        from clover_cli.config import save_env_value
        save_env_value(key, value)


def _label(platform: str) -> str:
    return PLATFORM_LABELS.get(platform, platform.capitalize())


def find_connect_flow(platform: str) -> Optional[Callable]:
    name = platform.strip().lower().replace("-", "_")
    if not name.isidentifier():
        return None
    for modname in (
        f"plugins.platforms.{name}.adapter",
        f"plugins.platforms.{name}.connect",
        f"gateway.platforms.{name}",
    ):
        try:
            mod = importlib.import_module(modname)
        except Exception:
            continue
        fn = getattr(mod, "connect_flow", None)
        if fn is not None:
            return fn
    return None


def _render_text(step: dict) -> str:
    kind = step.get("step")
    if kind == "qr":
        return f"Scan this code. {step.get('hint', '')}\n{step.get('data', '')}"
    if kind == "open_url":
        return f"Open this link: {step.get('url')}  {step.get('hint', '')}"
    if kind == "ask":
        return f"{step.get('label') or step.get('field')}: "
    if kind == "waiting":
        return step.get("text", "Waiting...")
    if kind == "done":
        return f"Connected: {step.get('account', '')}"
    if kind == "error":
        return f"Error: {step.get('text', '')}"
    return json.dumps(step)


def _read_answer(ctx: ConnectContext, field_name: str) -> str:
    stream = ctx.stdin or sys.stdin
    if ctx.json_mode:
        line = stream.readline()
        if not line:
            raise EOFError("no answer received")
        payload = json.loads(line)
        return str(payload.get("value", ""))
    import getpass
    return getpass.getpass("") if stream is sys.stdin else stream.readline().strip()


def run_connect(platform: str, *, json_mode: bool = False, home: Optional[Path] = None,
                out=None, stdin=None, extra: Optional[dict] = None) -> int:
    """Run a flow, emitting steps to ``out``. Returns a process exit code."""
    out = out or sys.stdout
    if home is None:
        from clover_constants import get_clover_home
        home = get_clover_home()
    ctx = ConnectContext(home=Path(home), json_mode=json_mode, stdin=stdin,
                         extra=dict(extra or {}))

    def emit(step: dict) -> None:
        out.write((json.dumps(step) if json_mode else _render_text(step)) + "\n")
        out.flush()

    flow = find_connect_flow(platform)
    if flow is None:
        emit({"step": "error", "text": f"{_label(platform)} can't be connected from the app yet"})
        return 1
    last = None
    try:
        gen: Iterator[dict] = flow(ctx)
        answer = None
        while True:
            try:
                step = gen.send(answer) if answer is not None else next(gen)
            except StopIteration:
                break
            answer = None
            last = step
            emit(step)
            if step.get("step") == "ask":
                answer = _read_answer(ctx, step.get("field", ""))
            if step.get("step") in TERMINAL_STEPS:
                gen.close()
                break
    except KeyboardInterrupt:
        emit({"step": "error", "text": "Cancelled"})
        return 130
    except Exception as exc:  # a flow bug must still give the app a clean line
        emit({"step": "error", "text": f"{_label(platform)} connect failed: {exc}"})
        return 1
    if last is None or last.get("step") != "done":
        if last is None or last.get("step") != "error":
            emit({"step": "error", "text": f"{_label(platform)} connect ended before finishing"})
        return 1
    return 0


def cmd_gateway_connect(args) -> int:
    return run_connect(args.platform, json_mode=bool(getattr(args, "json", False)))
