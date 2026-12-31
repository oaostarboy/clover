"""ACP agent server — exposes Clover via the Agent Client Protocol."""

from __future__ import annotations

from tools.no_tools import CannotStart, OwnToolsError, error_data, no_tools_mode
import asyncio
from datetime import datetime, timezone
import base64
import contextvars
import json
import logging
import os
import threading
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Deque, Optional
from urllib.parse import unquote, urlparse

import acp
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    AgentThoughtChunk,
    AuthenticateResponse,
    AvailableCommand,
    AvailableCommandsUpdate,
    BlobResourceContents,
    ClientCapabilities,
    EmbeddedResourceContentBlock,
    ForkSessionResponse,
    ImageContentBlock,
    AudioContentBlock,
    Implementation,
    InitializeResponse,
    ListSessionsResponse,
    LoadSessionResponse,
    McpServerHttp,
    McpServerSse,
    McpServerStdio,
    ModelInfo,
    NewSessionResponse,
    PromptCapabilities,
    PromptResponse,
    ResumeSessionResponse,
    SetSessionConfigOptionResponse,
    SetSessionModelResponse,
    SetSessionModeResponse,
    ResourceContentBlock,
    SessionCapabilities,
    SessionForkCapabilities,
    SessionInfoUpdate,
    SessionListCapabilities,
    SessionMode,
    SessionModeState,
    SessionModelState,
    SessionResumeCapabilities,
    SessionInfo,
    TextContentBlock,
    TextResourceContents,
    UnstructuredCommandInput,
    Usage,
    UsageUpdate,
    UserMessageChunk,
)

from acp_adapter.auth import TERMINAL_SETUP_AUTH_METHOD_ID, build_auth_methods, detect_provider
from acp_adapter.command_cards import (
    CommandOutcome,
    build_compress_card,
    build_context_card,
    build_goal_notice_card,
    build_pending_writes_card,
    build_status_card,
    build_undo_card,
    extract_pending_write_items,
    goal_on_hold_text,
    make_command_update,
)
from acp_adapter.extra_commands import EXTRA_COMMAND_HANDLERS
from acp_adapter.silence import SilentStreamFilter, filter_final_text
from acp_adapter.events import (
    _build_plan_update_from_todo_result,
    make_message_cb,
    make_step_cb,
    make_thinking_cb,
    make_tool_progress_cb,
)
from acp_adapter.permissions import make_approval_callback
from acp_adapter.provenance import session_provenance_meta
from acp_adapter.steering import STEER_METHOD, steer_turn, take_unread
from acp_adapter.stop_helper import STOP_HELPER_METHOD, stop_helper
from acp_adapter.session import SessionManager, SessionState, _expand_acp_enabled_toolsets
from acp_adapter.tools import build_tool_complete, build_tool_start
from agent.context_compressor import (
    COMPRESSED_SUMMARY_METADATA_KEY,
    ContextCompressor,
)
from agent.i18n import t
from agent.interrupt_compat import request_hard_interrupt
from tools.approval import (
    reset_clover_interactive_context,
    set_clover_interactive_context,
)

logger = logging.getLogger(__name__)


def _named_custom_provider_catalogs() -> list[tuple[str, str, list[tuple[str, str]]]]:
    """Return ``(slug, label, [(model_id, description), ...])`` for named endpoints.

    Covers both the v12 ``providers:`` mapping and the legacy
    ``custom_providers:`` list.  These endpoints never appear in canonical
    provider enumeration, so without this the ACP model selector hides every
    named endpoint that the TUI ``/model`` picker already renders (#47039
    implemented named-endpoint rows for the TUI surface only).

    Model lists come from the entry's declared models (``default_model`` +
    ``models``), refreshed from the endpoint's live ``/models`` listing when a
    credential is available and ``discover_models`` is not disabled.  Declared
    models are kept even when live discovery fails — some OpenAI-compatible
    endpoints (e.g. Bedrock Mantle Responses) expose no ``/models`` route at
    all yet serve the declared models fine.

    Slugs use the ``custom:<name>`` shape that ``parse_model_input`` and
    ``resolve_runtime_provider`` already resolve, so encoded choice ids
    (``custom:<name>:<model>``) round-trip through ``set_session_model``
    unchanged.
    """
    try:
        from clover_cli.config import (
            get_compatible_custom_providers,
            is_provider_enabled,
            load_config,
        )
        from clover_cli.model_switch import (
            _NativePickerModelList,
            _declared_model_ids,
            _entry_models_discovered,
            _fetch_picker_live_models,
            _models_config_is_allowlist,
        )
        from clover_cli.models import should_use_ollama_native_catalog
        from clover_cli.providers import custom_provider_slug
    except ImportError:
        return []

    try:
        cfg = load_config()
        entries = get_compatible_custom_providers(cfg)
    except Exception:
        logger.debug("Could not load named custom providers", exc_info=True)
        return []

    # ``get_compatible_custom_providers`` drops the ``enabled`` flag during
    # normalization, so collect explicitly disabled provider keys from the
    # raw config and skip their entries below.
    disabled_keys: set[str] = set()
    raw_providers = cfg.get("providers") if isinstance(cfg, dict) else None
    if isinstance(raw_providers, dict):
        for raw_key, raw_entry in raw_providers.items():
            if isinstance(raw_entry, dict) and not is_provider_enabled(raw_entry):
                disabled_keys.add(str(raw_key).strip().lower())

    catalogs: list[tuple[str, str, list[tuple[str, str]]]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        provider_key = str(entry.get("provider_key", "") or "").strip()
        if provider_key.lower() in disabled_keys:
            continue
        name = str(entry.get("name", "") or "").strip()
        base_url = str(entry.get("base_url", "") or "").strip()
        if not name or not base_url:
            continue
        slug = custom_provider_slug(name, provider_key)

        api_key = str(entry.get("api_key", "") or "").strip()
        if not api_key:
            key_env = str(
                entry.get("key_env") or entry.get("api_key_env") or ""
            ).strip()
            api_key = os.environ.get(key_env, "").strip() if key_env else ""

        declared: list[str] = []
        default_model = str(entry.get("model", "") or "").strip()
        if default_model:
            declared.append(default_model)
        models_cfg = entry.get("models")
        for mid in _declared_model_ids(models_cfg):
            if mid not in declared:
                declared.append(mid)

        native_headers = entry.get("extra_headers") or None
        native_catalog_provider = (
            provider_key
            if provider_key.lower() in {"ollama", "custom:ollama"}
            else "custom"
        )
        is_native_ollama = should_use_ollama_native_catalog(
            native_catalog_provider, base_url, headers=native_headers
        )
        explicit_catalog = _models_config_is_allowlist(
            models_cfg, _entry_models_discovered(entry)
        )
        if not api_key and not declared and not is_native_ollama:
            # No credential to discover with and nothing declared:
            # not addressable from the selector.
            continue

        model_ids = list(declared)
        discover = entry.get("discover_models", True)
        if isinstance(discover, str):
            discover = discover.lower() not in {"false", "no", "0"}
        native_catalog_provider = native_catalog_provider if is_native_ollama else "custom"
        live = None
        if discover and (api_key or is_native_ollama):
            try:
                live = _fetch_picker_live_models(
                    api_key,
                    base_url,
                    native_catalog_provider,
                    explicit_catalog,
                    headers=native_headers,
                    timeout=1.5,
                    api_mode=entry.get("api_mode"),
                )
            except Exception:
                live = None
            if live is not None:
                if isinstance(live, _NativePickerModelList):
                    model_ids = list(live)
                else:
                    model_ids = declared + [m for m in live if m not in declared]

        if not model_ids:
            if isinstance(live if "live" in locals() else None, _NativePickerModelList):
                catalogs.append((slug, name, []))
            continue
        catalogs.append((slug, name, [(mid, "") for mid in model_ids]))

    return catalogs

try:
    from clover_cli import __version__ as CLOVER_VERSION
except Exception:
    CLOVER_VERSION = "0.0.0"

# Thread pool for running AIAgent (synchronous) in parallel.
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="acp-agent")

# Server-side page size for list_sessions. The ACP ListSessionsRequest schema
# does not expose a client-side limit, so this is a fixed cap that clients
# paginate against using `cursor` / `next_cursor`.
_LIST_SESSIONS_PAGE_SIZE = 50
# Per-provider cap for the ACP model selector. ACP clients (Zed, Buzz) render
# the whole `availableModels` array in one dropdown, so an unbounded
# cross-provider catalog degrades the picker. Mirrors the cap the MoA picker
# already uses (`clover_cli/moa_cmd.py`). This bounds each provider's row, not
# the total; aggregator providers stay intentionally uncapped inside the shared
# inventory, and the current model is always kept via the fallback insert below.
ACP_MAX_MODELS_PER_PROVIDER = 200
_MAX_ACP_RESOURCE_BYTES = 512 * 1024
_TEXT_RESOURCE_MIME_PREFIXES = ("text/",)
_TEXT_RESOURCE_MIME_TYPES = {
    "application/json",
    "application/javascript",
    "application/typescript",
    "application/xml",
    "application/x-yaml",
    "application/yaml",
    "application/toml",
    "application/sql",
}


def _resource_display_name(uri: str, name: str | None = None, title: str | None = None) -> str:
    """Human-readable attachment name for prompt context."""
    raw_name = (name or "").strip()
    raw_title = (title or "").strip()
    if raw_title and raw_name and raw_title != raw_name:
        return f"{raw_title} ({raw_name})"
    if raw_title:
        return raw_title
    if raw_name:
        return raw_name
    parsed = urlparse(uri)
    candidate = parsed.path if parsed.scheme else uri
    return Path(unquote(candidate)).name or uri or "resource"


def _is_text_resource(mime_type: str | None) -> bool:
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if not mime:
        return False
    return mime.startswith(_TEXT_RESOURCE_MIME_PREFIXES) or mime in _TEXT_RESOURCE_MIME_TYPES


def _is_image_resource(mime_type: str | None) -> bool:
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    return mime.startswith("image/")


def _guess_image_mime_from_path(path: Path) -> str | None:
    suffix = path.suffix.lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
        ".svg": "image/svg+xml",
    }.get(suffix)


def _image_data_url(data: bytes, mime_type: str) -> str:
    return f"data:{mime_type};base64,{base64.b64encode(data).decode('ascii')}"


def _path_from_file_uri(uri: str) -> Path | None:
    """Convert local file URIs/paths from ACP clients into a readable Path.

    Zed may send POSIX file URIs from Linux/WSL workspaces or Windows-ish paths
    when launched through wsl.exe. Translate the common Windows drive form to
    /mnt/<drive>/... so Clover running in WSL can read it.
    """
    raw = (uri or "").strip()
    if not raw:
        return None

    parsed = urlparse(raw)
    if parsed.scheme and parsed.scheme != "file":
        return None

    if parsed.scheme == "file":
        if parsed.netloc and parsed.netloc not in {"", "localhost"}:
            return None
        path_text = unquote(parsed.path or "")
    else:
        path_text = unquote(raw)

    # file:///C:/Users/... or C:\Users\...
    if len(path_text) >= 3 and path_text[0] == "/" and path_text[2] == ":" and path_text[1].isalpha():
        drive = path_text[1].lower()
        rest = path_text[3:].lstrip("/\\").replace("\\", "/")
        return Path("/mnt") / drive / rest
    if len(path_text) >= 2 and path_text[1] == ":" and path_text[0].isalpha():
        drive = path_text[0].lower()
        rest = path_text[2:].lstrip("/\\").replace("\\", "/")
        return Path("/mnt") / drive / rest

    return Path(path_text)


def _decode_text_bytes(data: bytes, mime_type: str | None) -> str | None:
    """Decode resource bytes if they are probably text; return None for binary."""
    if b"\x00" in data and not _is_text_resource(mime_type):
        return None
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _format_resource_text(
    *,
    uri: str,
    body: str,
    name: str | None = None,
    title: str | None = None,
    note: str | None = None,
) -> str:
    display = _resource_display_name(uri, name=name, title=title)
    header = f"[Attached file: {display}]"
    if note:
        header += f" ({note})"
    return f"{header}\nURI: {uri}\n\n{body}"


def _resource_link_to_parts(block: ResourceContentBlock) -> list[dict[str, Any]]:
    """Convert an ACP resource_link block to OpenAI content parts.

    Returns a list of {"type": "text", ...} and/or {"type": "image_url", ...}
    parts. Image resources produce an image_url part with a small text header
    so the model knows which attachment it is. Non-image resources return a
    single text part with the inlined file body (or a binary-omit note).
    """
    uri = str(getattr(block, "uri", "") or "").strip()
    if not uri:
        return []

    name = str(getattr(block, "name", "") or "").strip() or None
    title = str(getattr(block, "title", "") or "").strip() or None
    mime_type = str(getattr(block, "mime_type", "") or "").strip() or None
    path = _path_from_file_uri(uri)

    if path is None:
        return [{
            "type": "text",
            "text": _format_resource_text(
                uri=uri,
                name=name,
                title=title,
                body="[Resource link only; Clover cannot read non-file ACP resource URIs directly.]",
            ),
        }]

    # Image files: emit a short text header + image_url data URL so vision
    # models can see the attachment instead of a "binary omitted" note.
    image_mime = mime_type if _is_image_resource(mime_type) else _guess_image_mime_from_path(path)
    if image_mime and _is_image_resource(image_mime):
        try:
            size = path.stat().st_size
            if size > _MAX_ACP_RESOURCE_BYTES:
                return [{
                    "type": "text",
                    "text": _format_resource_text(
                        uri=uri,
                        name=name,
                        title=title,
                        body=f"[Image too large to inline: {size} bytes, cap={_MAX_ACP_RESOURCE_BYTES}]",
                    ),
                }]
            with path.open("rb") as fh:
                data = fh.read()
        except OSError as exc:
            logger.warning("ACP image resource read failed: %s", uri, exc_info=True)
            return [{
                "type": "text",
                "text": _format_resource_text(
                    uri=uri,
                    name=name,
                    title=title,
                    body=f"[Could not read attached image: {exc}]",
                ),
            }]
        display = _resource_display_name(uri, name=name, title=title)
        return [
            {"type": "text", "text": f"[Attached image: {display}]\nURI: {uri}"},
            {"type": "image_url", "image_url": {"url": _image_data_url(data, image_mime)}},
        ]

    try:
        size = path.stat().st_size
        read_size = min(size, _MAX_ACP_RESOURCE_BYTES)
        with path.open("rb") as fh:
            data = fh.read(read_size)
        text = _decode_text_bytes(data, mime_type)
        if text is None:
            return [{
                "type": "text",
                "text": _format_resource_text(
                    uri=uri,
                    name=name,
                    title=title,
                    body=f"[Binary file omitted: {size} bytes, mime={mime_type or 'unknown'}]",
                ),
            }]
        note = None
        if size > _MAX_ACP_RESOURCE_BYTES:
            note = f"truncated to {_MAX_ACP_RESOURCE_BYTES} of {size} bytes"
        return [{
            "type": "text",
            "text": _format_resource_text(uri=uri, name=name, title=title, body=text, note=note),
        }]
    except OSError as exc:
        logger.warning("ACP resource read failed: %s", uri, exc_info=True)
        return [{
            "type": "text",
            "text": _format_resource_text(
                uri=uri,
                name=name,
                title=title,
                body=f"[Could not read attached file: {exc}]",
            ),
        }]


def _embedded_resource_to_parts(block: EmbeddedResourceContentBlock) -> list[dict[str, Any]]:
    resource = getattr(block, "resource", None)
    if resource is None:
        return []

    uri = str(getattr(resource, "uri", "") or "").strip()
    mime_type = str(getattr(resource, "mime_type", "") or "").strip() or None

    if isinstance(resource, TextResourceContents):
        return [{"type": "text", "text": _format_resource_text(uri=uri, body=resource.text)}]

    if isinstance(resource, BlobResourceContents):
        blob = resource.blob or ""
        try:
            data = base64.b64decode(blob, validate=True)
        except Exception:
            data = blob.encode("utf-8", errors="replace")

        # Image blobs go through as image_url so vision models can see them.
        if _is_image_resource(mime_type):
            if len(data) > _MAX_ACP_RESOURCE_BYTES:
                return [{
                    "type": "text",
                    "text": _format_resource_text(
                        uri=uri,
                        body=f"[Embedded image too large to inline: {len(data)} bytes, cap={_MAX_ACP_RESOURCE_BYTES}]",
                    ),
                }]
            display = _resource_display_name(uri)
            return [
                {"type": "text", "text": f"[Attached image: {display}]" + (f"\nURI: {uri}" if uri else "")},
                {"type": "image_url", "image_url": {"url": _image_data_url(data, mime_type or "image/png")}},
            ]

        text = _decode_text_bytes(data[:_MAX_ACP_RESOURCE_BYTES], mime_type)
        if text is None:
            body = f"[Binary embedded file omitted: {len(data)} bytes, mime={mime_type or 'unknown'}]"
        else:
            body = text
            if len(data) > _MAX_ACP_RESOURCE_BYTES:
                body += f"\n\n[Truncated to {_MAX_ACP_RESOURCE_BYTES} of {len(data)} bytes]"
        return [{"type": "text", "text": _format_resource_text(uri=uri, body=body)}]

    text = getattr(resource, "text", None)
    if text:
        return [{"type": "text", "text": _format_resource_text(uri=uri, body=str(text))}]
    return []


def _extract_text(
    prompt: list[
        TextContentBlock
        | ImageContentBlock
        | AudioContentBlock
        | ResourceContentBlock
        | EmbeddedResourceContentBlock
    ],
) -> str:
    """Extract plain text from ACP content blocks for display/commands."""
    parts: list[str] = []
    for block in prompt:
        if isinstance(block, TextContentBlock):
            parts.append(block.text)
        elif hasattr(block, "text"):
            parts.append(str(block.text))
    return "\n".join(parts)


def _image_block_to_openai_part(block: ImageContentBlock) -> dict[str, Any] | None:
    """Convert an ACP image content block to OpenAI-style multimodal content."""
    data = str(getattr(block, "data", "") or "").strip()
    uri = str(getattr(block, "uri", "") or "").strip()
    mime_type = str(getattr(block, "mime_type", "") or "image/png").strip() or "image/png"

    if data:
        url = data if data.startswith("data:") else f"data:{mime_type};base64,{data}"
    elif uri:
        url = uri
    else:
        return None

    return {"type": "image_url", "image_url": {"url": url}}


def _content_blocks_to_openai_user_content(
    prompt: list[
        TextContentBlock
        | ImageContentBlock
        | AudioContentBlock
        | ResourceContentBlock
        | EmbeddedResourceContentBlock
    ],
) -> str | list[dict[str, Any]]:
    """Convert ACP prompt blocks into a Clover/OpenAI-compatible user content payload."""
    parts: list[dict[str, Any]] = []
    text_parts: list[str] = []

    for block in prompt:
        if isinstance(block, TextContentBlock):
            if block.text:
                parts.append({"type": "text", "text": block.text})
                text_parts.append(block.text)
            continue
        if isinstance(block, ImageContentBlock):
            image_part = _image_block_to_openai_part(block)
            if image_part is not None:
                parts.append(image_part)
            continue
        if isinstance(block, ResourceContentBlock):
            resource_parts = _resource_link_to_parts(block)
            for part in resource_parts:
                parts.append(part)
                if part.get("type") == "text":
                    text_parts.append(part["text"])
            continue
        if isinstance(block, EmbeddedResourceContentBlock):
            resource_parts = _embedded_resource_to_parts(block)
            for part in resource_parts:
                parts.append(part)
                if part.get("type") == "text":
                    text_parts.append(part["text"])
            continue

    if not parts:
        return _extract_text(prompt)

    # Keep pure text prompts as strings so slash-command handling and text-only
    # providers keep the exact legacy path. Switch to structured content only
    # when an actual non-text block is present.
    if all(part.get("type") == "text" for part in parts):
        return "\n".join(text_parts)

    return parts


class CloverACPAgent(acp.Agent):
    """ACP Agent implementation wrapping Clover AIAgent."""

    _SLASH_COMMANDS = {
        "help": "Show available commands",
        "model": "Show or change current model",
        "tools": "List available tools",
        "context": "Show conversation context info",
        "reset": "Clear conversation history",
        "compress": "Compress conversation context",
        "steer": "Inject guidance into the currently running agent turn",
        "queue": "Queue a prompt to run after the current turn finishes",
        "version": "Show Clover version",
        "status": "Show session, model and context info",
        "usage": "Show token usage and account limits",
        "stop": "Stop the running turn",
        "retry": "Send your last message again",
        "undo": "Back up N turns (default 1)",
        "personality": "List or set a personality",
        "reasoning": "Show or set reasoning effort",
        "skills": "Review pending skill changes",
        "reload-skills": "Look for newly added or removed skills",
        "proactive": "Turn proactive features on or off",
        "cron": "List scheduled jobs",
        "pair": "Get a link that adds this assistant to the Clover app",
        "connect": "Connect Gmail, Outlook, calendars, Slack, Notion and more",
        "update": "Update Clover to the latest version",
        "repair": "Check and fix a broken install",
        "agents": "List active agents and running tasks",
        "bg": "Run a prompt in a separate background session",
        "blueprint": "List or run automation blueprints",
        "bundles": "List installed skill bundles",
        "busy": "Set how messages behave while a turn is running",
        "codex-runtime": "Show or toggle the Codex app-server runtime",
        "council": "Run a multi-perspective council review",
        "curator": "Show skill curator status and archived skills",
        "debug": "Collect a debug report and shareable links",
        "diff": "Show working directory or session git changes",
        "egress": "Show Docker egress proxy status",
        "goal": "Show or manage the active session goal",
        "heartbeat": "Show or manage the session heartbeat timer",
        "init": "Generate or update AGENTS.md from a repo scan",
        "insights": "Show usage insights and analytics",
        "kanban": "List or manage kanban boards and tasks",
        "learn": "Learn a reusable skill from your request",
        "loop": "Show or manage a recurring session loop",
        "memory": "Review pending memory writes",
        "moa": "Run a prompt through Mixture of Agents",
        "pause": "Pause or resume new work globally",
        "plan": "Draft a saved implementation plan without executing",
        "profile": "Show the active profile name and home directory",
        "refine": "Run a memory and skill refinement review",
        "reload-mcp": "Reconnect MCP servers and refresh tools",
        "results": "List or view background task results",
        "review": "Spawn an independent reviewer subagent",
        "rollback": "List or restore filesystem checkpoints",
        "save": "Export the current session to a file",
        "subgoal": "Show or edit criteria on the active goal",
        "suggestions": "Review pending automation suggestions",
        "title": "Show or set the current session title",
        "whoami": "Show your access level and scope",
    }

    _ADVERTISED_COMMANDS = (
        {
            "name": "help",
            "description": "List available commands",
        },
        {
            "name": "model",
            "description": "Show current model and provider, or switch models",
            "input_hint": "model name to switch to",
        },
        {
            "name": "tools",
            "description": "List available tools with descriptions",
        },
        {
            "name": "context",
            "description": "Show conversation message counts by role",
        },
        {
            "name": "reset",
            "description": "Clear conversation history",
        },
        {
            "name": "compress",
            "description": "Compress conversation context",
        },
        {
            "name": "steer",
            "description": "Inject guidance into the currently running agent turn",
            "input_hint": "guidance for the active turn",
        },
        {
            "name": "queue",
            "description": "Queue a prompt to run after the current turn finishes",
            "input_hint": "prompt to run next",
        },
        {
            "name": "version",
            "description": "Show Clover version",
        },
        {"name": "status", "description": "Show session, model and context info"},
        {"name": "usage", "description": "Show token usage and account limits"},
        {"name": "stop", "description": "Stop the running turn"},
        {"name": "retry", "description": "Send your last message again"},
        {"name": "undo", "description": "Back up N turns (default 1)", "input_hint": "number of turns"},
        {"name": "personality", "description": "List or set a personality", "input_hint": "personality name or none"},
        {"name": "reasoning", "description": "Show or set reasoning effort", "input_hint": "low, medium, high or --global"},
        {"name": "skills", "description": "Review pending skill changes", "input_hint": "pending, approve <id>, reject <id>"},
        {"name": "reload-skills", "description": "Look for newly added or removed skills"},
        {"name": "proactive", "description": "Turn proactive features on or off", "input_hint": "on, off or status"},
        {"name": "cron", "description": "List scheduled jobs"},
        {"name": "pair", "description": "Get a link that adds this assistant to the Clover app"},
        {"name": "connect", "description": "Connect Gmail, Outlook, calendars, Slack, Notion and more", "input_hint": "gmail, outlook, or your email address"},
        {"name": "update", "description": "Update Clover to the latest version", "input_hint": "check to only run the pre-check"},
        {"name": "repair", "description": "Check and fix a broken install"},
        {"name": "agents", "description": "List active agents and running tasks"},
        {"name": "bg", "description": "Run a prompt in a separate background session", "input_hint": "prompt to run in background"},
        {"name": "blueprint", "description": "List or run automation blueprints", "input_hint": "blueprint name and options"},
        {"name": "bundles", "description": "List installed skill bundles"},
        {"name": "busy", "description": "Set how messages behave while a turn is running", "input_hint": "queue, steer, or interrupt"},
        {"name": "codex-runtime", "description": "Show or toggle the Codex app-server runtime", "input_hint": "auto, codex_app_server, on, or off"},
        {"name": "council", "description": "Run a multi-perspective council review", "input_hint": "question for the council"},
        {"name": "curator", "description": "Show skill curator status and archived skills"},
        {"name": "debug", "description": "Collect a debug report and shareable links"},
        {"name": "diff", "description": "Show working directory or session git changes", "input_hint": "staged, all, session, or --stat"},
        {"name": "egress", "description": "Show Docker egress proxy status"},
        {"name": "goal", "description": "Show or manage the active session goal", "input_hint": "goal text, status, pause, resume, or clear"},
        {"name": "heartbeat", "description": "Show or manage the session heartbeat timer", "input_hint": "<interval> <prompt>, status, pause, resume, or clear"},
        {"name": "init", "description": "Generate or update AGENTS.md from a repo scan", "input_hint": "optional instructions"},
        {"name": "insights", "description": "Show usage insights and analytics", "input_hint": "number of days (default 30)"},
        {"name": "kanban", "description": "List or manage kanban boards and tasks", "input_hint": "list, create, show, or subcommand"},
        {"name": "learn", "description": "Learn a reusable skill from your request", "input_hint": "what to learn"},
        {"name": "loop", "description": "Show or manage a recurring session loop", "input_hint": "<interval> <prompt>, status, pause, resume, or clear"},
        {"name": "memory", "description": "Review pending memory writes", "input_hint": "pending, approve <id>, reject <id>, or approval on|off"},
        {"name": "moa", "description": "Run a prompt through Mixture of Agents", "input_hint": "prompt to run"},
        {"name": "pause", "description": "Pause or resume new work globally", "input_hint": "optional reason, or off to resume"},
        {"name": "plan", "description": "Draft a saved implementation plan without executing", "input_hint": "task to plan"},
        {"name": "profile", "description": "Show the active profile name and home directory"},
        {"name": "refine", "description": "Run a memory and skill refinement review", "input_hint": "optional focus"},
        {"name": "reload-mcp", "description": "Reconnect MCP servers and refresh tools"},
        {"name": "results", "description": "List or view background task results", "input_hint": "optional result id"},
        {"name": "review", "description": "Spawn an independent reviewer subagent", "input_hint": "optional review instructions"},
        {"name": "rollback", "description": "List or restore filesystem checkpoints", "input_hint": "checkpoint number or hash"},
        {"name": "save", "description": "Export the current session to a file", "input_hint": "json, md, or html [filename] [redact]"},
        {"name": "subgoal", "description": "Show or edit criteria on the active goal", "input_hint": "criterion, list, remove <n>, or clear"},
        {"name": "suggestions", "description": "Review pending automation suggestions", "input_hint": "accept <id> or dismiss <id>"},
        {"name": "title", "description": "Show or set the current session title", "input_hint": "new session title"},
        {"name": "whoami", "description": "Show your access level and scope"},
    )

    # Aliases typed in chat that map onto an advertised command.
    _COMMAND_ALIASES = {
        "reload_skills": "reload-skills",
        "ctx": "context",
        "compact": "compress",
        "q": "queue",
        "v": "version",
    }

    _EDIT_APPROVAL_POLICY_CONFIG_ID = "edit_approval_policy"
    _EDIT_APPROVAL_POLICY_DEFAULT = "ask"
    _MODE_DEFAULT = "default"
    _MODE_ACCEPT_EDITS = "accept_edits"
    _MODE_DONT_ASK = "dont_ask"
    _MODE_TO_EDIT_APPROVAL_POLICY = {
        _MODE_DEFAULT: "ask",
        _MODE_ACCEPT_EDITS: "workspace_session",
        _MODE_DONT_ASK: "session",
    }
    _EDIT_APPROVAL_POLICY_TO_MODE = {
        value: key for key, value in _MODE_TO_EDIT_APPROVAL_POLICY.items()
    }

    def __init__(self, session_manager: SessionManager | None = None):
        super().__init__()
        self.session_manager = session_manager or SessionManager()
        self._conn: Optional[acp.Client] = None
        # Background helper completions (opt-in: _meta.clover.helperJobs).
        self._helper_jobs = False
        # The client shows command cards sent on their own (_meta.clover.commandCards).
        self._command_cards = False
        self._completion_broker = None
        self._completion_watcher: Optional[asyncio.Task] = None
        # Turn accounting for the post-update reload watcher (reload_watch.py).
        self._active_turns = 0
        self.reload_wake: Optional[asyncio.Event] = None
        # In-process background tasks started via ACP /bg.
        self._bg_tasks: dict[str, dict[str, Any]] = {}
        self._bg_lock = threading.Lock()
        # Sessions with an active /goal loop (avoids DB lookups on normal turns).
        self._goal_sessions: set[str] = set()
        # The wait (its start time) each session's user was already told about.
        self._goal_waits_told: dict[str, float] = {}
        # Turns started per session: tells a turn whether a newer one began.
        self._turns_started: dict[str, int] = {}

    def _restore_goal_session(self, session_id: str) -> None:
        """Pick up a saved active goal, e.g. after an engine restart."""
        try:
            from clover_cli.goals import GoalManager

            if GoalManager(session_id).is_active():
                self._goal_sessions.add(session_id)
        except Exception:
            logger.debug("Could not restore the goal of %s", session_id, exc_info=True)

    def _is_goal_text(self, state: SessionState, text: str) -> bool:
        """Whether *text* is a first goal turn, i.e. came from ``/goal <text>``."""
        typed = state.typed_commands.get(text.strip(), "")
        return typed.startswith("/") and self._slash_name(typed) == "goal"

    def _drop_goal_continuations(self, state: SessionState, *, first_turn: bool = True) -> None:
        """Forget goal turns the engine queued itself; the user's prompts stay.

        ``first_turn=False`` keeps a queued first turn of a newly set goal.
        """
        from clover_cli.goals import GOAL_CONTINUATION_PREFIX

        with state.runtime_lock:
            state.queued_prompts[:] = [
                text for text in state.queued_prompts
                if not text.startswith(GOAL_CONTINUATION_PREFIX)
                and not (first_turn and self._is_goal_text(state, text))
            ]
            # A stopped goal turn must not come back with the next message.
            stopped = state.interrupted_prompt_text
            if stopped.startswith(GOAL_CONTINUATION_PREFIX) or self._is_goal_text(state, stopped):
                state.interrupted_prompt_text = ""

    @staticmethod
    def _after_stop(state: SessionState, stopped: str, text: str) -> str:
        """*text* as the message to answer, with the *stopped* request as background.

        The request is cancelled: a correction ("not that file") must find its
        target, but nothing of it may run again by itself. The history mostly
        has it already; it is quoted only when it does not (a queued message
        stopped before its turn, for example).
        """
        said = [m.get("content") for m in state.history if m.get("role") == "user"]
        # Two user messages in a row are joined with an empty line between them.
        known = any(f"\n\n{content}".endswith(f"\n\n{stopped}") for content in said)
        quote = "" if known else f"\n<stopped_request>\n{stopped}\n</stopped_request>"
        return (
            f"[The user stopped the previous request before it finished.{quote}\n"
            "That request is cancelled and is background only. Do not continue it, repeat it or run any "
            "part of it again (no commands, no subagents), unless the new message asks for that or corrects it.\n"
            f"Answer the new message below.]\n\n{text}"
        )

    def _is_stale_goal_turn(self, session_id: str, text: str) -> bool:
        """A goal turn that was picked up just before the goal was paused or done."""
        from clover_cli.goals import GOAL_CONTINUATION_PREFIX

        return text.startswith(GOAL_CONTINUATION_PREFIX) and session_id not in self._goal_sessions

    @staticmethod
    def _forget_interrupt(state: SessionState) -> None:
        """Between turns: take back a Stop, or it would stop the NEXT message.

        A new turn keeps a pending interrupt on purpose. Hold ``runtime_lock``,
        so that no turn can start in between and lose a Stop meant for it.
        """
        agent = state.agent
        # The worker thread of the last turn may serve another chat by now.
        agent._execution_thread_id = None
        # Codex keeps a stop signal of its own, with the same effect.
        codex_stop = getattr(getattr(agent, "_codex_session", None), "_interrupt_event", None)
        if codex_stop is not None:
            codex_stop.clear()
        # Only if one is pending: this also drops a waiting /steer.
        if getattr(agent, "_interrupt_requested", False):
            agent.clear_interrupt()

    def _pause_goal_on_stop(self, state: SessionState) -> bool:
        """Stop means stop: pause an active goal. True if one was paused."""
        try:
            from clover_cli.goals import GoalManager

            self._goal_sessions.discard(state.session_id)
            self._drop_goal_continuations(state)
            goal_mgr = GoalManager(state.session_id)
            if goal_mgr.is_active():
                goal_mgr.pause(reason="stopped by the user")
                return True
        except Exception:
            logger.debug("Could not pause the goal of %s", state.session_id, exc_info=True)
        return False

    async def _send_goal_notice(self, goal_mgr: Any, title: str, text: str) -> None:
        """Tell the user how the goal loop ended, apart from the charm's reply."""
        session_id = goal_mgr.session_id
        # The SDK validates update kinds and has no public call for our own.
        wire = getattr(self._conn, "_conn", None)
        if not self._command_cards or wire is None:
            # Older hosts and other ACP clients only know reply text; they join text chunks.
            await self._conn.session_update(
                session_id, acp.update_agent_message_text(f"\n\n{text}")
            )
            return
        # The Clover app hides reply text once the charm answered with
        # send_message or a reaction. A card sent on its own is always shown.
        await wire.send_notification(
            "session/update",
            {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "command_card",
                    "commandCard": build_goal_notice_card(goal_mgr, title, text),
                    "text": text,
                },
            },
        )

    async def _tell_goal_failed(self, session_id: str, what: str) -> None:
        """A failure ends the goal loop for now: say so. Not after a Stop."""
        if self._conn is None or session_id not in self._goal_sessions:
            return
        try:
            from clover_cli.goals import GoalManager

            goal_mgr = GoalManager(session_id)
            if goal_mgr.is_active():
                await self._send_goal_notice(
                    goal_mgr,
                    "Goal on hold",
                    f"⚠ Goal on hold: {what} failed.\n"
                    "Write a message or send /goal resume to go on.",
                )
        except Exception:
            logger.warning("Could not report the failed goal of %s", session_id, exc_info=True)

    def turn_started(self) -> None:
        self._active_turns += 1

    def turn_finished(self) -> None:
        self._active_turns = max(0, self._active_turns - 1)
        if self.reload_wake is not None:
            self.reload_wake.set()

    def is_busy(self) -> bool:
        return self._active_turns > 0

    # ---- Connection lifecycle -----------------------------------------------

    def on_connect(self, conn: acp.Client) -> None:
        """Store the client connection for sending session updates."""
        self._conn = conn
        logger.info("ACP client connected")


    def _session_modes(self, state: SessionState) -> SessionModeState:
        """Return ACP session modes while preserving Zed's separate model picker.

        Zed renders ``config_options`` in the prominent selector slot where the
        model picker was visible. Claude/Codex expose policy-like controls as ACP
        modes, which coexist with the model picker, so Clover maps edit approval
        policy onto modes instead of advertising config options.
        """

        current = str(getattr(state, "mode", "") or self._MODE_DEFAULT)
        if current not in self._MODE_TO_EDIT_APPROVAL_POLICY:
            current = self._MODE_DEFAULT
        return SessionModeState(
            current_mode_id=current,
            available_modes=[
                SessionMode(
                    id=self._MODE_DEFAULT,
                    name="Default",
                    description="Ask before edits.",
                ),
                SessionMode(
                    id=self._MODE_ACCEPT_EDITS,
                    name="Accept Edits",
                    description="Auto-allow workspace and /tmp edits; still asks for sensitive paths.",
                ),
                SessionMode(
                    id=self._MODE_DONT_ASK,
                    name="Don't Ask",
                    description="Auto-allow file edits for this session except sensitive paths.",
                ),
            ],
        )

    def _edit_approval_policy_for_state(self, state: SessionState) -> tuple[str, str | None]:
        mode = str(getattr(state, "mode", "") or self._MODE_DEFAULT)
        policy = self._MODE_TO_EDIT_APPROVAL_POLICY.get(mode, self._EDIT_APPROVAL_POLICY_DEFAULT)
        return policy, state.cwd

    @staticmethod
    def _encode_model_choice(provider: str | None, model: str | None) -> str:
        """Encode a model selection so ACP clients can keep provider context."""
        raw_model = str(model or "").strip()
        if not raw_model:
            return ""
        raw_provider = str(provider or "").strip().lower()
        if not raw_provider:
            return raw_model
        return f"{raw_provider}:{raw_model}"

    def _build_model_state(self, state: SessionState) -> SessionModelState | None:
        """Return authenticated providers and their models for ACP clients.

        The shared Clover inventory is also used by ``clover model``, the TUI,
        and the dashboard. Keeping ACP on that substrate prevents its selector
        from silently collapsing to the current provider's curated list.
        """
        model = str(state.model or getattr(state.agent, "model", "") or "").strip()
        provider = getattr(state.agent, "provider", None) or detect_provider() or "openrouter"

        try:
            from clover_cli.inventory import build_models_payload, load_picker_context
            from clover_cli.models import normalize_provider, provider_label

            normalized_provider = normalize_provider(provider)
            context = load_picker_context().with_overrides(
                current_provider=normalized_provider,
                current_model=model,
                current_base_url=str(getattr(state.agent, "base_url", "") or ""),
            )
            payload = build_models_payload(
                context,
                explicit_only=True,
                include_unconfigured=False,
                picker_hints=False,
                canonical_order=True,
                pricing=False,
                capabilities=False,
                refresh=False,
                probe_custom_providers=False,
                probe_current_custom_provider=False,
                max_models=ACP_MAX_MODELS_PER_PROVIDER,
            )

            available_models: list[ModelInfo] = []
            seen_ids: set[str] = set()
            current_choice_provider = str(provider or "").strip().lower()
            if current_choice_provider == "ollama":
                current_choice_provider = "custom:ollama"
            current_base_url = str(
                getattr(state.agent, "base_url", "") or ""
            ).strip().rstrip("/").lower()

            def semantic_provider(provider_id: str) -> str:
                raw = str(provider_id or "").strip().lower()
                if raw in {"ollama", "custom:ollama"}:
                    return "ollama"
                if raw.startswith("custom:"):
                    return raw
                return normalize_provider(raw)

            seen_semantic_ids: set[str] = set()
            native_empty_rows: set[str] = set()
            current_identity_resolved = current_choice_provider not in {"", "custom"}
            for row in payload.get("providers") or []:
                raw_row_provider = str(row.get("slug") or "").strip().lower()
                row_provider = normalize_provider(raw_row_provider)
                row_base_url = str(row.get("api_url") or "").strip().rstrip("/").lower()
                if row.get("native_catalog_empty"):
                    native_empty_rows.add(raw_row_provider)
                if (
                    not current_identity_resolved
                    and raw_row_provider in {"ollama", "custom:ollama"}
                    and current_base_url
                    and row_base_url == current_base_url
                ):
                    current_choice_provider = "custom:ollama"
                    current_identity_resolved = True
                if not row_provider:
                    continue
                provider_name = str(row.get("name") or "").strip() or provider_label(
                    row_provider
                )
                row_models = row.get("models")
                if not isinstance(row_models, (list, tuple)):
                    continue
                for model_entry in row_models:
                    if isinstance(model_entry, dict):
                        rendered_model = str(
                            model_entry.get("id")
                            or model_entry.get("model")
                            or model_entry.get("name")
                            or ""
                        ).strip()
                    else:
                        rendered_model = str(model_entry or "").strip()
                    if not rendered_model:
                        continue
                    encoded_provider = (
                        "custom:ollama"
                        if raw_row_provider == "ollama"
                        else raw_row_provider
                        if raw_row_provider == "custom:ollama"
                        else raw_row_provider
                        if raw_row_provider.startswith("custom:")
                        else row_provider
                    )
                    choice_id = self._encode_model_choice(
                        encoded_provider, rendered_model
                    )
                    semantic_id = f"{semantic_provider(encoded_provider)}:{rendered_model}"
                    if choice_id in seen_ids or semantic_id in seen_semantic_ids:
                        continue
                    is_current = (
                        semantic_provider(encoded_provider)
                        == semantic_provider(current_choice_provider)
                        and rendered_model == model
                    )
                    description = f"Provider: {provider_name}"
                    if is_current:
                        description += " • current"
                    available_models.append(
                        ModelInfo(
                            model_id=choice_id,
                            name=f"{provider_name} · {rendered_model}",
                            description=description,
                        )
                    )
                    seen_ids.add(choice_id)
                    seen_semantic_ids.add(semantic_id)

            # Named user-defined endpoints (providers: / custom_providers:)
            # are invisible to canonical provider enumeration — append them
            # so editor clients can select them like the TUI /model picker.
            named_empty_authoritative: set[str] = set(native_empty_rows)
            for named_slug, named_label, named_catalog in _named_custom_provider_catalogs():
                if not named_catalog:
                    named_empty_authoritative.add(str(named_slug).strip().lower())
                    continue
                for named_model, named_desc in named_catalog:
                    named_choice = self._encode_model_choice(named_slug, named_model)
                    named_semantic_id = (
                        f"{semantic_provider(named_slug)}:{named_model}"
                    )
                    if (
                        not named_choice
                        or named_choice in seen_ids
                        or named_semantic_id in seen_semantic_ids
                    ):
                        continue
                    named_parts = [f"Provider: {named_label}"]
                    if named_desc:
                        named_parts.append(str(named_desc).strip())
                    if named_slug == normalized_provider and named_model == model:
                        named_parts.append("current")
                    available_models.append(
                        ModelInfo(
                            model_id=named_choice,
                            name=named_model,
                            description=" • ".join(part for part in named_parts if part),
                        )
                    )
                    seen_ids.add(named_choice)
                    seen_semantic_ids.add(named_semantic_id)

            def empty_catalog_applies(provider_id: str) -> bool:
                raw = str(provider_id or "").strip().lower()
                normalized = normalize_provider(raw)
                if normalized == "custom":
                    return any(
                        candidate == raw
                        or f"custom:{candidate}" == raw
                        or (raw == "custom" and candidate == "custom")
                        for candidate in named_empty_authoritative
                    )
                return any(
                    candidate == raw
                    or candidate == f"custom:{normalized}"
                    or candidate == f"custom:{raw}"
                    or normalize_provider(candidate) == normalized
                    for candidate in named_empty_authoritative
                )

            def choice_provider(model_id: str) -> str:
                parts = model_id.split(":")
                if parts[:1] == ["custom"] and len(parts) > 1:
                    from clover_cli.models import _configured_custom_provider_ids

                    lowered = model_id.lower()
                    for candidate in sorted(
                        (
                            provider_id
                            for provider_id in _configured_custom_provider_ids()
                            if provider_id.startswith("custom:")
                        ),
                        key=len,
                        reverse=True,
                    ):
                        if lowered.startswith(candidate + ":"):
                            return candidate
                    return "custom"
                return parts[0]

            if named_empty_authoritative:
                available_models = [
                    item
                    for item in available_models
                    if not empty_catalog_applies(choice_provider(item.model_id))
                ]
                seen_ids = {item.model_id for item in available_models}

            current_is_empty = empty_catalog_applies(current_choice_provider)
            if current_is_empty:
                available_models = [
                    item
                    for item in available_models
                    if " • current" not in str(item.description or "")
                ]
                seen_ids = {item.model_id for item in available_models}
            current_model_id = (
                "" if current_is_empty else self._encode_model_choice(current_choice_provider, model)
            )
            if (
                current_model_id
                and current_model_id not in seen_ids
                and not current_is_empty
            ):
                provider_name = provider_label(normalized_provider)
                available_models.insert(
                    0,
                    ModelInfo(
                        model_id=current_model_id,
                        name=f"{provider_name} · {model}",
                        description=f"Provider: {provider_name} • current",
                    ),
                )

            if not available_models and current_is_empty:
                return SessionModelState(available_models=[], current_model_id="")
            if available_models:
                return SessionModelState(
                    available_models=available_models,
                    current_model_id=current_model_id
                    if current_model_id or current_is_empty
                    else available_models[0].model_id,
                )
        except Exception:
            logger.debug("Could not build ACP model state", exc_info=True)

        if not model:
            return None

        fallback_choice = self._encode_model_choice(provider, model)
        return SessionModelState(
            available_models=[ModelInfo(model_id=fallback_choice, name=model)],
            current_model_id=fallback_choice,
        )

    @staticmethod
    def _resolve_model_selection(raw_model: str, current_provider: str) -> tuple[str, str]:
        """Resolve ``provider:model`` input into the provider and normalized model id."""
        target_provider = current_provider
        new_model = raw_model.strip()

        try:
            from clover_cli.models import detect_provider_for_model, parse_model_input

            target_provider, new_model = parse_model_input(new_model, current_provider)
            if target_provider == current_provider:
                detected = detect_provider_for_model(new_model, current_provider)
                if detected:
                    target_provider, new_model = detected
        except Exception:
            logger.debug("Provider detection failed, using model as-is", exc_info=True)

        return target_provider, new_model

    @staticmethod
    def _build_usage_update(state: SessionState) -> UsageUpdate | None:
        """Build ACP native context-usage data for clients like Zed.

        Zed's circular context indicator is driven by ACP ``usage_update``
        session updates: ``size`` is the model context window and ``used`` is
        the current request pressure.  Clover estimates ``used`` from the same
        buckets it sends to providers: system prompt, conversation history, and
        tool schemas.
        """
        agent = state.agent
        compressor = getattr(agent, "context_compressor", None)
        size = int(getattr(compressor, "context_length", 0) or 0)
        if size <= 0:
            return None

        try:
            from agent.model_metadata import estimate_request_tokens_rough

            used = estimate_request_tokens_rough(
                state.history,
                system_prompt=getattr(agent, "_cached_system_prompt", "") or "",
                tools=getattr(agent, "tools", None) or None,
            )
        except Exception:
            logger.debug("Could not estimate ACP native context usage", exc_info=True)
            used = int(getattr(compressor, "last_prompt_tokens", 0) or 0)

        return UsageUpdate(
            session_update="usage_update",
            size=max(size, 0),
            used=max(used, 0),
        )

    async def _send_usage_update(self, state: SessionState) -> None:
        """Send ACP native context usage to the connected client."""
        if not self._conn:
            return
        update = self._build_usage_update(state)
        if update is None:
            return
        try:
            await self._conn.session_update(
                session_id=state.session_id,
                update=update,
            )
        except Exception:
            logger.warning(
                "Failed to send ACP usage update for session %s",
                state.session_id,
                exc_info=True,
            )

    def _provenance_meta(
        self,
        acp_session_id: str,
        current_clover_session_id: str,
        previous_clover_session_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Best-effort ``_meta.clover.sessionProvenance`` for an ACP session."""
        try:
            return session_provenance_meta(
                self.session_manager._get_db(),
                acp_session_id,
                current_clover_session_id,
                previous_clover_session_id=previous_clover_session_id,
            )
        except Exception:
            logger.debug(
                "Could not build ACP session provenance for %s", acp_session_id, exc_info=True
            )
            return None

    async def _send_session_info_update(
        self,
        session_id: str,
        *,
        current_clover_session_id: Optional[str] = None,
        previous_clover_session_id: Optional[str] = None,
    ) -> None:
        """Send ACP native session metadata after Clover changes it.

        When the internal Clover head rotated (e.g. compression-driven session
        split during a turn), pass ``previous_clover_session_id`` so the
        attached ``_meta.clover.sessionProvenance`` flags the rotation reason.
        """
        if not self._conn:
            return
        try:
            row = self.session_manager._get_db().get_session(session_id)
        except Exception:
            logger.debug("Could not read ACP session info for %s", session_id, exc_info=True)
            return
        if not row:
            return

        title = row.get("title")
        # The `sessions` table does not have an `updated_at` column (see
        # clover_state.py schema — only started_at/ended_at). Use "now" as
        # the updated_at since we're emitting this notification precisely
        # because the title was just refreshed.
        updated_at = datetime.now(timezone.utc).isoformat()
        meta = self._provenance_meta(
            session_id,
            current_clover_session_id or session_id,
            previous_clover_session_id,
        )
        update = SessionInfoUpdate(
            session_update="session_info_update",
            title=title if isinstance(title, str) and title.strip() else None,
            updated_at=updated_at,
            field_meta=meta,
        )
        try:
            await self._conn.session_update(
                session_id=session_id,
                update=update,
            )
        except Exception:
            logger.debug("Could not send ACP session info update for %s", session_id, exc_info=True)

    def _schedule_usage_update(self, state: SessionState) -> None:
        """Schedule native context indicator refresh after ACP responses."""
        if not self._conn:
            return
        loop = asyncio.get_running_loop()
        loop.call_soon(asyncio.create_task, self._send_usage_update(state))

    async def _register_session_mcp_servers(
        self,
        state: SessionState,
        mcp_servers: list[McpServerStdio | McpServerHttp | McpServerSse] | None,
    ) -> None:
        """Register ACP-provided MCP servers and refresh the agent tool surface."""
        if not mcp_servers or no_tools_mode():
            return

        try:
            from tools.mcp_tool import register_mcp_servers

            config_map: dict[str, dict] = {}
            for server in mcp_servers:
                name = server.name
                if isinstance(server, McpServerStdio):
                    config = {
                        "command": server.command,
                        "args": list(server.args),
                        "env": {item.name: item.value for item in server.env},
                    }
                else:
                    config = {
                        "url": server.url,
                        "headers": {item.name: item.value for item in server.headers},
                    }
                config_map[name] = config

            await asyncio.to_thread(register_mcp_servers, config_map)
        except Exception:
            logger.warning(
                "Session %s: failed to register ACP MCP servers",
                state.session_id,
                exc_info=True,
            )
            return

        # Remember the client's servers: a model switch rebuilds the agent from
        # config alone (``_make_agent``), and must put them back.
        names = list(getattr(state, "acp_mcp_server_names", None) or [])
        for server in mcp_servers:
            if server.name not in names:
                names.append(server.name)
        state.acp_mcp_server_names = names
        self._apply_session_mcp_toolsets(state, reason="ACP MCP registration")

    def _apply_session_mcp_toolsets(self, state: SessionState, *, reason: str) -> None:
        """Enable the session's ACP-provided MCP toolsets on its current agent."""
        names = list(getattr(state, "acp_mcp_server_names", None) or [])
        if not names:
            return
        try:
            from model_tools import get_tool_definitions
            from agent.memory_manager import inject_memory_provider_tools

            from acp_adapter.session import ROOM_TOOLSET, acp_room_mode

            base_toolsets = getattr(state.agent, "enabled_toolsets", None) or (
                [ROOM_TOOLSET] if acp_room_mode() else ["clover-acp"]
            )
            enabled_toolsets = _expand_acp_enabled_toolsets(
                base_toolsets,
                mcp_server_names=names,
            )
            state.agent.enabled_toolsets = enabled_toolsets
            disabled_toolsets = getattr(state.agent, "disabled_toolsets", None)
            state.agent.tools = get_tool_definitions(
                enabled_toolsets=enabled_toolsets,
                disabled_toolsets=disabled_toolsets,
                quiet_mode=True,
            )
            state.agent.valid_tool_names = {
                tool["function"]["name"] for tool in state.agent.tools or []
            }
            inject_memory_provider_tools(state.agent)
            invalidate = getattr(state.agent, "_invalidate_system_prompt", None)
            if callable(invalidate):
                invalidate()
            logger.info(
                "Session %s: refreshed tool surface after %s (%d tools)",
                state.session_id,
                reason,
                len(state.agent.tools or []),
            )
        except Exception:
            logger.warning(
                "Session %s: failed to refresh tool surface after %s",
                state.session_id,
                reason,
                exc_info=True,
            )

    def _schedule_mcp_late_refresh(self, state: SessionState) -> None:
        """Refresh the agent's tool snapshot when background MCP discovery lands late.

        ACP entry.py starts MCP tool discovery in a background daemon thread so a
        slow/dead configured server can't block ``asyncio.run()``.  ``_make_agent``
        briefly joins that thread (``wait_for_mcp_discovery``, bounded ~1.5s) so
        already-spawning fast servers land in the snapshot — but a server slower
        than the bound lands *after* the agent is built, leaving its tools absent
        for the whole session.

        This schedules an off-critical-path daemon that waits for discovery to
        finish (bounded 30s), then rebuilds the snapshot via the shared
        ``refresh_agent_mcp_tools`` helper — the same rebuild ``/reload-mcp``
        performs, but automatic.  Mirrors the TUI late-refresh (PR #48403).

        Cache safety: the rebuild only runs while the session is still
        pre-first-turn (no API call made yet → nothing cached to invalidate).
        Once the user has sent a message we leave the snapshot frozen rather
        than break the cached prompt prefix mid-conversation; servers that land
        later are picked up cache-safely by the between-turns prologue refresh
        (``agent/turn_context.py``) at the next turn boundary.  The marginal
        value of this pre-first-turn daemon is therefore freshness in the
        window [session created → first message] — e.g. the "Available tools"
        listing a client may request before the first prompt.
        No-op when discovery already finished, when the join times out, when the
        registry was unchanged, or when the session was closed while waiting.
        """
        try:
            from clover_cli.mcp_startup import mcp_discovery_in_flight
        except Exception:
            return
        if not mcp_discovery_in_flight():
            return

        import threading

        agent = state.agent
        session_id = state.session_id

        def _wait_then_refresh() -> None:
            try:
                from clover_cli.mcp_startup import join_mcp_discovery

                if not join_mcp_discovery(timeout=30.0):
                    return

                # Session may have been closed while we waited.  In-memory-only
                # lookup on purpose: ``get_session()`` falls through to a DB
                # restore that builds a whole new AIAgent as a side effect just
                # to decide "no-op" here (the TUI equivalent also checks its
                # in-memory dict only).
                with self.session_manager._lock:
                    current = self.session_manager._sessions.get(session_id)
                if current is None or current.agent is not agent:
                    return

                # Cache safety: never rebuild the tool list once the conversation
                # has started — that would invalidate the cached prompt prefix.
                # Serialized with turn start: ``prompt()`` flips ``is_running``
                # under ``runtime_lock`` before dispatching, so holding it here
                # (and bailing when a turn is already running) closes the window
                # where the guard passes but the first prompt starts before the
                # refresh publishes — which would swap ``tools=`` mid-turn and
                # break the just-created cache prefix.
                with current.runtime_lock:
                    if current.is_running:
                        return
                    if (
                        int(getattr(agent, "_user_turn_count", 0) or 0) > 0
                        or int(getattr(agent, "_api_call_count", 0) or 0) > 0
                    ):
                        return

                    from tools.mcp_tool import refresh_agent_mcp_tools

                    added = refresh_agent_mcp_tools(agent, quiet_mode=True)
                if added:
                    logger.info(
                        "Session %s: late MCP refresh added %d tools: %s",
                        session_id,
                        len(added),
                        ", ".join(sorted(added)),
                    )
            except Exception:
                logger.debug(
                    "Session %s: late MCP refresh failed",
                    session_id,
                    exc_info=True,
                )

        threading.Thread(
            target=_wait_then_refresh,
            name=f"acp-mcp-late-refresh-{session_id}",
            daemon=True,
        ).start()

    # ---- ACP lifecycle ------------------------------------------------------

    async def initialize(
        self,
        protocol_version: int | None = None,
        client_capabilities: ClientCapabilities | None = None,
        client_info: Implementation | None = None,
        **kwargs: Any,
    ) -> InitializeResponse:
        resolved_protocol_version = (
            protocol_version if isinstance(protocol_version, int) else acp.PROTOCOL_VERSION
        )
        auth_methods = build_auth_methods()

        client_name = client_info.name if client_info else "unknown"
        logger.info(
            "Initialize from %s (protocol v%s)",
            client_name,
            resolved_protocol_version,
        )

        from acp_adapter.completions import knows_command_cards, wants_helper_jobs

        self._command_cards = knows_command_cards(client_capabilities)
        self._helper_jobs = wants_helper_jobs(client_capabilities)
        if self._helper_jobs:
            self._start_completion_watcher()

        from acp_adapter.session import acp_room_mode

        clover_meta: dict = {}
        if self._helper_jobs:
            clover_meta.update(helperJobs=1, stopHelper=1)
        if no_tools_mode():
            # Confirms to the host that this process can't act on what it reads.
            clover_meta["noTools"] = True
            # This session takes pictures, saves nothing and fails with a category (Windwaker needs all three).
            clover_meta["noToolsPictures"] = True
            # ``session/new`` takes the client's rules in ``_meta.clover.systemPrompt``, apart from the prompt.
            clover_meta["noToolsRules"] = True
        if acp_room_mode():
            # Confirms room mode to the host: it refuses a room charm whose
            # agent doesn't name the one folder it is locked to.
            clover_meta["room"] = os.getcwd()

        return InitializeResponse(
            protocol_version=acp.PROTOCOL_VERSION,
            agent_info=Implementation(name="clover-c1", version=CLOVER_VERSION),
            agent_capabilities=AgentCapabilities(
                field_meta={"clover": clover_meta} if clover_meta else None,
                load_session=True,
                prompt_capabilities=PromptCapabilities(image=True),
                session_capabilities=SessionCapabilities(
                    fork=SessionForkCapabilities(),
                    list=SessionListCapabilities(),
                    resume=SessionResumeCapabilities(),
                ),
            ),
            auth_methods=auth_methods,
            # A message can join the running turn (``acp_adapter.steering``).
            field_meta=None if no_tools_mode() else {"steering": {"supported": True}},
        )

    def _start_completion_watcher(self) -> None:
        """Tell an opted-in client when background helpers of its sessions finish."""
        if self._completion_watcher is not None and not self._completion_watcher.done():
            return
        from acp_adapter.completions import (
            COMPLETION_READY_METHOD,
            CompletionBroker,
            run_watcher,
        )

        def _owned() -> set:
            return set(self.session_manager._sessions.keys())

        def _idle(session_id: str) -> bool:
            state = self.session_manager._sessions.get(session_id)
            return state is not None and not state.is_running

        self._completion_broker = CompletionBroker(_owned, _idle)

        async def _send(params: dict) -> None:
            if self._conn is not None:
                await self._conn.ext_notification(COMPLETION_READY_METHOD, params)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._completion_watcher = loop.create_task(run_watcher(self._completion_broker, _send))

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Extension requests; ``clover/stop_helper`` arrives as ``_clover/stop_helper``."""
        if method == STEER_METHOD and not no_tools_mode():
            session_id = params.get("sessionId")
            running = self.session_manager._sessions.get(session_id) if isinstance(session_id, str) else None
            return steer_turn(running, params)
        if method != STOP_HELPER_METHOD:
            raise acp.RequestError.method_not_found(f"_{method}")
        session_id, subagent_id = params.get("sessionId"), params.get("subagentId")
        state = self.session_manager._sessions.get(session_id) if isinstance(session_id, str) else None
        if state is None or not isinstance(subagent_id, str) or not subagent_id:
            return {"stopped": False}
        # Revoking the helper's follow-through writes to the database: off the loop.
        return {"stopped": await asyncio.to_thread(stop_helper, subagent_id, state.agent)}

    async def authenticate(self, method_id: str, **kwargs: Any) -> AuthenticateResponse | None:
        # Only accept authenticate() calls whose method_id matches the
        # provider we advertised in initialize(). Without this check,
        # authenticate() would acknowledge any method_id as long as the
        # server has provider credentials configured — harmless under
        # Clover' threat model (ACP is stdio-only, local-trust), but poor
        # API hygiene and confusing if ACP ever grows multi-method auth.
        if not isinstance(method_id, str):
            return None
        normalized_method = method_id.strip().lower()
        provider = detect_provider()

        if normalized_method == TERMINAL_SETUP_AUTH_METHOD_ID:
            # Terminal auth launches Clover setup/model selection out-of-band.
            # Only report success once that flow has produced usable runtime
            # credentials for the normal ACP session.
            return AuthenticateResponse() if provider else None

        if not provider or normalized_method != provider:
            return None
        return AuthenticateResponse()

    # ---- Session management -------------------------------------------------

    @staticmethod
    def _flatten_history_text(value: Any) -> str:
        """Normalize a persisted text-or-text-parts value into a single string.

        OpenAI-style assistant content (and provider reasoning fields) can arrive
        as either a scalar string or a list of ``{"text": ...}`` /
        ``{"type": "text", "content": ...}`` parts. Whitespace-only inputs
        collapse to an empty string so callers can treat ``""`` as "nothing to
        emit".
        """
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, list):
            parts: list[str] = []
            for item in value:
                if isinstance(item, dict):
                    text = item.get("text")
                    if isinstance(text, str):
                        parts.append(text)
                    elif item.get("type") == "text" and isinstance(item.get("content"), str):
                        parts.append(item["content"])
                elif isinstance(item, str):
                    parts.append(item)
            return "\n".join(part.strip() for part in parts if part and part.strip()).strip()
        return ""

    @classmethod
    def _history_message_text(cls, message: dict[str, Any]) -> str:
        """Extract displayable text from a persisted OpenAI-style message."""
        return cls._flatten_history_text(message.get("content"))

    @classmethod
    def _history_reasoning_text(cls, message: dict[str, Any]) -> str:
        """Extract displayable reasoning/thought text from a persisted assistant message.

        Returns the first non-empty value among ``reasoning_content`` (the
        canonical field used by DeepSeek / Moonshot and the post-#16892
        chat-completions normalizer) and ``reasoning`` (used by the codex
        event projector and several other transports). Both keys are
        actively written by live code paths, so neither branch is
        deprecated — they cover different transports rather than old vs.
        new sessions.
        """
        for key in ("reasoning_content", "reasoning"):
            text = cls._flatten_history_text(message.get(key))
            if text:
                return text
        return ""

    @staticmethod
    def _history_summary_meta(message: dict[str, Any], text: str) -> dict[str, Any] | None:
        """Build the ``_meta`` payload for a replayed compaction summary.

        Compaction summaries are persisted as ordinary history messages —
        standalone handoffs under ``role="user"`` OR ``role="assistant"``
        (the compressor picks whichever role keeps alternation valid), and
        merge-into-tail messages where the summary is appended after the
        first preserved tail message's real content. Without a wire flag,
        ACP frontends render all of these as ordinary turns.

        Two distinct keys under ``_meta.clover`` (ACP's extensibility
        channel), so clients cannot accidentally hide real content:

        * ``compactionSummary: true`` — the entire chunk is the handoff
          summary. Safe to restyle or collapse wholesale.
        * ``containsCompactionSummary: true`` — a merged-tail message: real
          preserved turn content followed by the summary. Clients may style
          it, but collapsing the whole chunk would hide the preserved
          content, hence the separate key.

        Detection honors the in-process ``_compressed_summary`` flag and
        falls back to content classification, so it also works for a
        DB-reloaded session that lost the in-memory flag.
        """
        kind = ContextCompressor.classify_summary_content(text)
        if kind is None and message.get(COMPRESSED_SUMMARY_METADATA_KEY):
            # Flagged in-process but content didn't classify (e.g. future
            # prefix drift): treat as a standalone summary — the flag is only
            # ever set on summary-bearing messages.
            kind = "standalone"
        if kind == "standalone":
            return {"clover": {"compactionSummary": True}}
        if kind == "merged":
            return {"clover": {"containsCompactionSummary": True}}
        return None

    @staticmethod
    def _history_message_update(
        *,
        role: str,
        text: str,
        field_meta: dict[str, Any] | None = None,
    ) -> UserMessageChunk | AgentMessageChunk | None:
        """Build an ACP history replay update for a user/assistant message."""
        block = TextContentBlock(type="text", text=text)
        if role == "user":
            return UserMessageChunk(
                session_update="user_message_chunk",
                content=block,
                field_meta=field_meta,
            )
        if role == "assistant":
            return AgentMessageChunk(
                session_update="agent_message_chunk",
                content=block,
                field_meta=field_meta,
            )
        return None

    @staticmethod
    def _history_thought_update(text: str) -> AgentThoughtChunk:
        """Build an ACP history replay update for an assistant thought."""
        return acp.update_agent_thought_text(text)

    @staticmethod
    def _history_tool_call_name_args(tool_call: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Extract function name/arguments from an OpenAI-style tool_call."""
        function = tool_call.get("function") if isinstance(tool_call.get("function"), dict) else {}
        name = str(function.get("name") or tool_call.get("name") or "unknown_tool")
        raw_args = function.get("arguments") or tool_call.get("arguments") or tool_call.get("args") or {}
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except Exception:
                parsed = {"raw": raw_args}
            raw_args = parsed
        if not isinstance(raw_args, dict):
            raw_args = {}
        return name, raw_args

    @staticmethod
    def _history_tool_call_id(tool_call: dict[str, Any]) -> str:
        """Return the stable provider tool call id for ACP history replay."""
        return str(
            tool_call.get("id")
            or tool_call.get("call_id")
            or tool_call.get("tool_call_id")
            or ""
        ).strip()

    async def _replay_session_history(self, state: SessionState) -> None:
        """Replay persisted user/assistant history during session/load or session/resume.

        Invoked inline (``await``) from both ``load_session`` and
        ``resume_session`` so that spec-compliant ACP clients receive the
        full transcript within the request's lifetime — see the comment at
        the call sites for the rationale and prior-art citations.

        Replays the conversation as user/assistant chunks, thinking-mode
        thought chunks, plus reconstructed tool-call start/completion
        notifications. Merely restoring server-side state makes Clover
        remember context, but leaves the editor looking like a clean thread.
        """
        if not self._conn or not state.history:
            return

        active_tool_calls: dict[str, tuple[str, dict[str, Any]]] = {}

        async def _send(update: Any) -> bool:
            try:
                await self._conn.session_update(session_id=state.session_id, update=update)
                return True
            except Exception:
                logger.warning(
                    "Failed to replay ACP history for session %s",
                    state.session_id,
                    exc_info=True,
                )
                return False

        for message in state.history:
            role = str(message.get("role") or "")

            if role == "user":
                text = self._history_message_text(message)
                if text:
                    update = self._history_message_update(
                        role=role,
                        text=text,
                        field_meta=self._history_summary_meta(message, text),
                    )
                    if update is not None and not await _send(update):
                        return
                continue

            if role == "assistant":
                thought = self._history_reasoning_text(message)
                if thought and not await _send(self._history_thought_update(thought)):
                    return

                text = self._history_message_text(message)
                if text:
                    update = self._history_message_update(
                        role=role,
                        text=text,
                        field_meta=self._history_summary_meta(message, text),
                    )
                    if update is not None and not await _send(update):
                        return

                tool_calls = message.get("tool_calls")
                if isinstance(tool_calls, list):
                    for tool_call in tool_calls:
                        if not isinstance(tool_call, dict):
                            continue
                        tool_call_id = self._history_tool_call_id(tool_call)
                        if not tool_call_id:
                            continue
                        tool_name, args = self._history_tool_call_name_args(tool_call)
                        active_tool_calls[tool_call_id] = (tool_name, args)
                        if not await _send(build_tool_start(tool_call_id, tool_name, args)):
                            return
                continue

            if role == "tool":
                tool_call_id = str(message.get("tool_call_id") or "").strip()
                tool_name = str(message.get("tool_name") or "").strip()
                function_args: dict[str, Any] | None = None
                if tool_call_id in active_tool_calls:
                    tool_name, function_args = active_tool_calls.pop(tool_call_id)
                if not tool_call_id or not tool_name:
                    continue
                result = message.get("content")
                result_text = result if isinstance(result, str) else None
                if not await _send(
                    build_tool_complete(
                        tool_call_id,
                        tool_name,
                        result=result_text,
                        function_args=function_args,
                    )
                ):
                    return
                if tool_name == "todo":
                    plan_update = _build_plan_update_from_todo_result(result_text)
                    if plan_update is not None and not await _send(plan_update):
                        return

    async def new_session(
        self,
        cwd: str,
        mcp_servers: list | None = None,
        **kwargs: Any,
    ) -> NewSessionResponse:
        try:
            state = self.session_manager.create_session(cwd=cwd)
        except OwnToolsError as exc:
            raise acp.RequestError(-32602, str(exc), {"errorKind": "own_tools"}) from exc
        except CannotStart as exc:
            raise acp.RequestError(-32603, str(exc), error_data(exc.reason)) from exc
        # The router spreads ``_meta`` into the arguments.
        rules = (kwargs.get("clover") or {}).get("systemPrompt")
        if no_tools_mode() and isinstance(rules, str):
            state.agent.ephemeral_system_prompt = rules
        await self._register_session_mcp_servers(state, mcp_servers)
        self._schedule_mcp_late_refresh(state)
        logger.info("New session %s (cwd=%s)", state.session_id, cwd)
        self._schedule_available_commands_update(state.session_id)
        self._schedule_usage_update(state)
        return NewSessionResponse(
            session_id=state.session_id,
            models=self._build_model_state(state),
            modes=self._session_modes(state),
            field_meta=self._provenance_meta(
                state.session_id, getattr(state.agent, "session_id", state.session_id)
            ),
        )

    def _session_not_loadable_error(self, session_id: str) -> acp.RequestError:
        """Build a JSON-RPC error when a session is missing, non-ACP, or failed to start."""
        db = self.session_manager._get_db()
        source = None
        if db is not None:
            try:
                row = db.get_session(session_id)
                if isinstance(row, dict):
                    source = row.get("source")
            except Exception:
                source = None
        if source and source != "acp":
            return acp.RequestError(
                -32002,
                f"Session '{session_id}' ({source}) cannot be resumed in ACP.",
                {"sessionId": session_id, "source": source},
            )
        if source == "acp":
            get_err = getattr(self.session_manager, "get_restore_error", None)
            detail = get_err(session_id) if callable(get_err) else None
            msg = (
                f"Session '{session_id}' failed to start agent: {detail}"
                if detail
                else f"Session '{session_id}' failed to start agent."
            )
            return acp.RequestError(
                -32603,
                msg,
                {"sessionId": session_id, "source": source},
            )
        return acp.RequestError.resource_not_found(session_id)

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list | None = None,
        **kwargs: Any,
    ) -> LoadSessionResponse:
        state = self.session_manager.update_cwd(session_id, cwd)
        if state is None:
            logger.warning("load_session: session %s not found or not loadable by ACP", session_id)
            raise self._session_not_loadable_error(session_id)
        await self._register_session_mcp_servers(state, mcp_servers)
        self._schedule_mcp_late_refresh(state)
        logger.info("Loaded session %s", session_id)
        self._restore_goal_session(session_id)
        # Per ACP spec, `session/load` must stream the prior conversation back
        # to the client via `session/update` notifications BEFORE responding,
        # so the client receives the full transcript within the load request's
        # lifetime. Awaiting the replay here matches Codex / Claude Code /
        # OpenCode / Pi and the Zed client (which registers the session-update
        # routing entry before awaiting the loadSession RPC specifically so
        # in-call history replay updates can find the thread). Deferring this
        # via `loop.call_soon` (as we did briefly in May 2026) broke every
        # spec-compliant ACP client that measures notifications synchronously
        # against the load response — see #12285 follow-up.
        try:
            await self._replay_session_history(state)
        except Exception:
            # Replay is best-effort — a corrupted or unexpected message shape
            # must not turn a successful session/load into a JSON-RPC error
            # response. Per-notification failures are already caught inside
            # ``_replay_session_history``; this outer guard covers anything
            # raised by the helpers themselves before reaching ``_send``.
            logger.warning(
                "ACP history replay raised during session/load for %s — "
                "load will still succeed, partial transcript may be missing",
                session_id,
                exc_info=True,
            )
        self._schedule_available_commands_update(session_id)
        self._schedule_usage_update(state)
        return LoadSessionResponse(
            models=self._build_model_state(state),
            modes=self._session_modes(state),
            field_meta=self._provenance_meta(
                session_id, getattr(state.agent, "session_id", session_id)
            ),
        )

    async def resume_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list | None = None,
        **kwargs: Any,
    ) -> ResumeSessionResponse:
        state = self.session_manager.update_cwd(session_id, cwd)
        if state is None:
            logger.warning("resume_session: session %s not found or not loadable by ACP", session_id)
            raise self._session_not_loadable_error(session_id)
        await self._register_session_mcp_servers(state, mcp_servers)
        self._schedule_mcp_late_refresh(state)
        logger.info("Resumed session %s", state.session_id)
        self._restore_goal_session(state.session_id)
        # See `load_session` above for the spec rationale — replay must
        # complete before the response so clients receive the full transcript
        # within the request's lifetime.
        try:
            await self._replay_session_history(state)
        except Exception:
            logger.warning(
                "ACP history replay raised during session/resume for %s — "
                "resume will still succeed, partial transcript may be missing",
                state.session_id,
                exc_info=True,
            )
        self._schedule_available_commands_update(state.session_id)
        self._schedule_usage_update(state)
        return ResumeSessionResponse(
            models=self._build_model_state(state),
            modes=self._session_modes(state),
            field_meta=self._provenance_meta(
                state.session_id, getattr(state.agent, "session_id", state.session_id)
            ),
        )

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        state = self.session_manager.get_session(session_id)
        if state and state.cancel_event:
            with state.runtime_lock:
                if state.is_running and state.current_prompt_text:
                    state.interrupted_prompt_text = state.current_prompt_text
                # Publish cancellation and hard-stop the agent before another
                # prompt can acquire this lock and mistake the turn for
                # redirectable work.
                state.cancel_event.set()
                state.stops += 1
                try:
                    if getattr(state, "agent", None):
                        request_hard_interrupt(state.agent)
                        if not state.is_running:
                            self._forget_interrupt(state)
                except Exception:
                    logger.debug(
                        "Failed to interrupt ACP session %s",
                        session_id,
                        exc_info=True,
                    )
            self._pause_goal_on_stop(state)
            logger.info("Cancelled session %s", session_id)

    async def fork_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list | None = None,
        **kwargs: Any,
    ) -> ForkSessionResponse:
        state = self.session_manager.fork_session(session_id, cwd=cwd)
        new_id = state.session_id if state else ""
        if state is not None:
            await self._register_session_mcp_servers(state, mcp_servers)
        logger.info("Forked session %s -> %s", session_id, new_id)
        if new_id:
            self._schedule_available_commands_update(new_id)
        return ForkSessionResponse(
            session_id=new_id,
            models=self._build_model_state(state) if state is not None else None,
            modes=self._session_modes(state) if state is not None else None,
        )

    async def list_sessions(
        self,
        cursor: str | None = None,
        cwd: str | None = None,
        **kwargs: Any,
    ) -> ListSessionsResponse:
        """List ACP sessions with optional ``cwd`` filtering and cursor pagination.

        ``cwd`` is passed through to ``SessionManager.list_sessions`` which already
        normalizes and filters by working directory. ``cursor`` is a ``session_id``
        previously returned as ``next_cursor``; results resume after that entry.
        Server-side page size is capped at ``_LIST_SESSIONS_PAGE_SIZE``; when more
        results remain, ``next_cursor`` is set to the last returned ``session_id``.
        """
        infos = self.session_manager.list_sessions(cwd=cwd)

        if cursor:
            for idx, s in enumerate(infos):
                if s["session_id"] == cursor:
                    infos = infos[idx + 1:]
                    break
            else:
                # Unknown cursor -> empty page (do not fall back to full list).
                infos = []

        has_more = len(infos) > _LIST_SESSIONS_PAGE_SIZE
        infos = infos[:_LIST_SESSIONS_PAGE_SIZE]

        sessions = []
        for s in infos:
            updated_at = s.get("updated_at")
            if updated_at is not None and not isinstance(updated_at, str):
                updated_at = str(updated_at)
            sessions.append(
                SessionInfo(
                    session_id=s["session_id"],
                    cwd=s["cwd"],
                    title=s.get("title"),
                    updated_at=updated_at,
                )
            )

        next_cursor = sessions[-1].session_id if has_more and sessions else None
        return ListSessionsResponse(sessions=sessions, next_cursor=next_cursor)

    # ---- Prompt (core) ------------------------------------------------------

    async def prompt(self, prompt: list, session_id: str, **kwargs: Any) -> PromptResponse:
        self.turn_started()
        claimed: dict[str, Any] = {}
        try:
            return await self._prompt_turn(prompt, session_id, claimed, **kwargs)
        finally:
            self._release_turn(session_id, claimed)
            self.turn_finished()

    def _release_turn(self, session_id: str, claimed: dict[str, Any]) -> None:
        """Whatever ended the request, its turn must not leave the chat busy.

        ``claimed`` is empty when the request ran no turn (queued, a command).
        A normal turn is idle by now; this is for one that broke off.
        """
        state = claimed.get("state")
        if state is None:
            return

        def release(_run: Any = None) -> None:
            with state.runtime_lock:
                # A newer turn is not ours to end.
                if state.is_running and self._turns_started.get(session_id) == claimed["turn"]:
                    state.is_running = False
                    state.current_prompt_text = ""
                    self._forget_interrupt(state)

        run = claimed.get("run")
        if run is None:
            release()
        else:
            # A dropped request does not end its worker thread, and two turns
            # must not share one agent. Runs at once if the thread has ended.
            run.add_done_callback(release)

    async def _prompt_turn(
        self,
        prompt: list[
            TextContentBlock
            | ImageContentBlock
            | AudioContentBlock
            | ResourceContentBlock
            | EmbeddedResourceContentBlock
        ],
        session_id: str,
        claimed: dict[str, Any],
        /,
        **kwargs: Any,
    ) -> PromptResponse:
        """Run Clover on the user's prompt and stream events back to the editor."""
        in_memory = session_id in getattr(self.session_manager, "_sessions", {})
        state = self.session_manager.get_session(session_id)
        if state is not None and not in_memory:
            self._restore_goal_session(session_id)
        if state is None:
            logger.error("prompt: session %s not found", session_id)
            return PromptResponse(stop_reason="refusal")

        user_text = _extract_text(prompt).strip()
        user_content = _content_blocks_to_openai_user_content(prompt)
        text_only_prompt = all(isinstance(block, TextContentBlock) for block in prompt)
        pictures = [block for block in prompt if isinstance(block, ImageContentBlock)] if no_tools_mode() else []
        if pictures and (
            any(_image_block_to_openai_part(block) is None for block in pictures)
            or not state.agent._model_supports_vision()
        ):
            # Otherwise another model would describe the pictures, or they would be left out.
            raise acp.RequestError(-32602, "this model cannot see pictures", {"errorKind": "no_images"})

        # A completion turn the client asked for (``_clover/completion_ready``):
        # run the stored helper results as this one normal turn.
        completion = None
        from acp_adapter.completions import completion_id_from_kwargs

        completion_id = completion_id_from_kwargs(kwargs)
        if completion_id:
            broker = self._completion_broker
            completion = broker.take(completion_id, session_id) if broker else None
            if completion is None:
                return PromptResponse(stop_reason="end_turn")
            with state.runtime_lock:
                busy = state.is_running
            if busy:
                # Never join a running turn: hand it back for a later prompt.
                broker._pending[completion.id] = completion  # noqa: SLF001
                return PromptResponse(stop_reason="end_turn")
            user_text = completion.text
            user_content = completion.text
        has_content = bool(user_text) or (
            isinstance(user_content, list) and bool(user_content)
        )
        if not has_content:
            return PromptResponse(stop_reason="end_turn")

        if await self._tell_update_result(user_text, session_id):
            return PromptResponse(stop_reason="end_turn")

        # /steer on an idle session has no in-flight tool call to inject into.
        # Rewrite it so the payload runs as a normal user prompt, matching the
        # gateway's behavior (gateway/run.py ~L4898). Two sub-cases:
        #   1. A prior prompt was cancelled right before /steer arrived: run
        #      the steer text, with that prompt as background (_after_stop).
        #   2. Plain idle — no prior work to salvage; just run the steer
        #      payload as a regular prompt. Without this, _cmd_steer would
        #      silently append to state.queued_prompts and respond with
        #      "No active turn — queued for the next turn", which looks like
        #      /queue even though the user never typed /queue.
        if text_only_prompt and isinstance(user_content, str) and user_text.startswith("/steer"):
            steer_text = user_text.split(maxsplit=1)[1].strip() if len(user_text.split(maxsplit=1)) > 1 else ""
            interrupted_prompt = ""
            rewrite_idle = False
            with state.runtime_lock:
                if not state.is_running and steer_text:
                    if state.interrupted_prompt_text:
                        interrupted_prompt = state.interrupted_prompt_text
                        state.interrupted_prompt_text = ""
                    else:
                        rewrite_idle = True
            if interrupted_prompt:
                user_text = self._after_stop(state, interrupted_prompt, steer_text)
                user_content = user_text
            elif rewrite_idle:
                user_text = steer_text
                user_content = steer_text
        elif (
            text_only_prompt
            and isinstance(user_content, str)
            and not user_text.startswith("/")
        ):
            # Some ACP clients implement "stop and send" as two protocol calls:
            # cancel the active prompt, then submit plain correction text. Say
            # what was cancelled, so that deictic follow-ups ("not that file")
            # still have an explicit target.
            interrupted_prompt = ""
            with state.runtime_lock:
                if not state.is_running and state.interrupted_prompt_text:
                    interrupted_prompt = state.interrupted_prompt_text
                    state.interrupted_prompt_text = ""
            if interrupted_prompt:
                user_text = self._after_stop(state, interrupted_prompt, user_text)
                user_content = user_text

        # Intercept slash commands — handle locally without calling the LLM.
        # Slash commands are text-only; if the client included images/resources,
        # send the whole multimodal prompt to the agent instead of treating it as
        # an ACP command.
        if (
            text_only_prompt and isinstance(user_content, str) and user_text.startswith("/")
            and not no_tools_mode()
        ):
            _cmd = self._slash_name(user_text)
            if _cmd in ("update", "repair"):
                async def _send(chunk: str) -> None:
                    if self._conn:
                        await self._conn.session_update(
                            session_id, acp.update_agent_message_text(chunk)
                        )

                await self._run_update_command(user_text, state, _send)
                return PromptResponse(stop_reason="end_turn")
            if _cmd == "retry":
                stops = state.stops
                retry_text, retry_error = self._take_last_user_turn_with_error(state)
                if retry_error:
                    if self._conn:
                        await self._conn.session_update(
                            session_id,
                            acp.update_agent_message_text(retry_error),
                        )
                    return PromptResponse(stop_reason="end_turn")
                if retry_text is None:
                    if self._conn:
                        await self._conn.session_update(
                            session_id,
                            acp.update_agent_message_text(t("gateway.retry.no_previous")),
                        )
                    return PromptResponse(stop_reason="end_turn")
                # The user asks for it again, so it is not cancelled any more.
                state.interrupted_prompt_text = ""
                if self._conn:
                    await self._conn.session_update(
                        session_id, acp.update_user_message_text(retry_text)
                    )
                if state.stops != stops:
                    # As after a Stop in the turn: the next message brings it back.
                    state.interrupted_prompt_text = retry_text
                    return PromptResponse(stop_reason="end_turn")
                return await self.prompt(
                    prompt=[TextContentBlock(type="text", text=retry_text)],
                    session_id=session_id,
                )
            stops = state.stops
            outcome = self._execute_slash_command(user_text, state)
            if outcome is not None:
                if self._conn:
                    update = make_command_update(outcome.text, outcome.card)
                    await self._conn.session_update(session_id, update)
                    if outcome.session_info_changed:
                        await self._send_session_info_update(session_id)
                    await self._send_usage_update(state)
                # Stop (or a goal pause) may have come in while the card was
                # being sent. No turn ran then, so only this check holds it.
                stopped = state.stops != stops or (
                    _cmd == "goal" and session_id not in self._goal_sessions
                )
                if outcome.follow_up_prompt and not stopped:
                    state.typed_commands[outcome.follow_up_prompt.strip()] = user_text
                    return await self.prompt(
                        prompt=[TextContentBlock(type="text", text=outcome.follow_up_prompt)],
                        session_id=session_id,
                    )
                return PromptResponse(stop_reason="end_turn")

        # If the client sends another regular text prompt while this ACP session
        # is running, route it through the core active-turn redirect. Rich media
        # and older runtimes retain the proven next-turn queue fallback.
        redirected = False
        queued_depth: int | None = None
        with state.runtime_lock:
            if state.is_running:
                busy_mode = str(getattr(state, "busy_mode", "steer") or "steer")
                if busy_mode == "interrupt" and state.cancel_event:
                    try:
                        request_hard_interrupt(state.agent)
                    except Exception:
                        logger.debug(
                            "ACP busy_mode=interrupt failed for %s",
                            session_id,
                            exc_info=True,
                        )
                if (
                    busy_mode != "queue"
                    and text_only_prompt
                    and isinstance(user_content, str)
                    and getattr(
                        state.agent,
                        "_supports_active_turn_redirect",
                        False,
                    )
                    is True
                    and hasattr(state.agent, "redirect")
                ):
                    try:
                        redirected = bool(state.agent.redirect(user_content))
                    except Exception:
                        logger.debug(
                            "ACP active-turn redirect failed for %s",
                            session_id,
                            exc_info=True,
                        )
                if not redirected:
                    queued_text = user_text or "[Image attachment]"
                    state.queued_prompts.append(queued_text)
                    queued_depth = len(state.queued_prompts)
            else:
                state.is_running = True
                # Under the lock: a Stop from here on belongs to this turn.
                if state.cancel_event:
                    state.cancel_event.clear()
                turn_number = self._turns_started.get(session_id, 0) + 1
                self._turns_started[session_id] = turn_number
                claimed.update(state=state, turn=turn_number)
                state.current_prompt_text = user_text or "[Image attachment]"
                state.steers = []

        if redirected:
            if self._conn:
                update = acp.update_agent_message_text(
                    "Redirected the active turn with your correction."
                )
                await self._conn.session_update(session_id, update)
            return PromptResponse(stop_reason="end_turn")
        if queued_depth is not None:
            if self._conn:
                update = acp.update_agent_message_text(
                    f"Queued for the next turn. ({queued_depth} queued)"
                )
                await self._conn.session_update(session_id, update)
            return PromptResponse(stop_reason="end_turn")

        logger.info("Prompt on session %s: %s", session_id, "[not logged]" if no_tools_mode() else user_text[:100])

        conn = self._conn
        loop = asyncio.get_running_loop()

        tool_call_ids: dict[str, Deque[str]] = defaultdict(deque)
        tool_call_meta: dict[str, dict[str, Any]] = {}
        previous_approval_cb = None
        edit_approval_requester = None

        silent_filter: SilentStreamFilter | None = None

        if conn:
            tool_progress_cb = make_tool_progress_cb(
                conn,
                session_id,
                loop,
                tool_call_ids,
                tool_call_meta,
                edit_approval_policy_getter=lambda: self._edit_approval_policy_for_state(state),
            )
            reasoning_cb = make_thinking_cb(conn, session_id, loop)
            step_cb = make_step_cb(conn, session_id, loop, tool_call_ids, tool_call_meta)
            message_cb = make_message_cb(conn, session_id, loop)

            silent_filter = SilentStreamFilter(message_cb)

            def stream_delta_cb(text: str) -> None:
                silent_filter.feed(text)

            approval_cb = make_approval_callback(conn.request_permission, loop, session_id)
            try:
                from acp_adapter.edit_approval import make_acp_edit_approval_requester

                edit_approval_requester = make_acp_edit_approval_requester(
                    conn.request_permission,
                    loop,
                    session_id,
                    auto_approve_getter=lambda: self._edit_approval_policy_for_state(state),
                )
            except Exception:
                logger.debug("Could not create ACP edit approval requester", exc_info=True)
        else:
            tool_progress_cb = None
            reasoning_cb = None
            step_cb = None
            stream_delta_cb = None
            approval_cb = None

        agent = state.agent
        agent.tool_progress_callback = tool_progress_cb
        # ACP thought panes should not receive Clover' local kawaii waiting/status
        # updates. Route provider/model reasoning deltas instead; if the provider
        # emits no reasoning, Zed should not get a fake "thinking" accordion.
        agent.thinking_callback = None
        agent.reasoning_callback = reasoning_cb
        agent.step_callback = step_cb
        agent.stream_delta_callback = stream_delta_cb

        # Approval callback is per-thread (thread-local, GHSA-qg5c-hvr5-hjgr).
        # Set it INSIDE _run_agent so the TLS write happens in the executor
        # thread — setting it here would write to the event-loop thread's TLS,
        # not the executor's. Interactive routing uses a contextvar in
        # tools.approval (set_clover_interactive_context) rather than
        # os.environ["CLOVER_INTERACTIVE"], so concurrent executor workers can't
        # race on a process-global flag — one session's restore can't drop
        # another onto the non-interactive auto-approve path mid-run
        # (GHSA-96vc-wcxf-jjff). The contextvar write is isolated by the
        # contextvars.copy_context() wrapper around the executor call below.
        # ACP's conn.request_permission maps cleanly to the interactive
        # callback shape — not the gateway-queue CLOVER_EXEC_ASK path,
        # which requires a notify_cb registered in _gateway_notify_cbs.
        previous_approval_cb = None
        interactive_token = None
        edit_approval_token = None
        previous_session_id = None

        def _run_agent() -> dict:
            nonlocal previous_approval_cb, interactive_token, edit_approval_token, previous_session_id
            # Bind CLOVER_SESSION_KEY for this session so per-session caches
            # (e.g. the interactive sudo password cache in tools.terminal_tool)
            # scope to the ACP session rather than leaking across sessions
            # that land on the same reused executor thread. This call runs
            # inside a contextvars.copy_context() below, so the ContextVar
            # write is isolated from other concurrent ACP sessions.
            try:
                from gateway.session_context import (
                    clear_session_vars,
                    set_session_vars,
                )
                # ``cwd`` pins the logical working directory for this context,
                # which is what the system prompt's "Current working directory"
                # line reports (agent/prompt_builder.py -> resolve_agent_cwd).
                # Without it the prompt advertises the global Clover workspace
                # while the tools are rooted at the client's project, so the
                # model emits absolute paths under ~/.clover/workspace and the
                # edit silently lands outside the editor's workspace.
                # cron_session="" explicitly marks this as a non-cron context,
                # masking any leaked process-global CLOVER_CRON_SESSION (#37968).
                session_tokens = set_session_vars(
                    session_key=session_id, session_id=session_id, cwd=state.cwd,
                    cron_session="",
                )
            except Exception:
                session_tokens = None
                clear_session_vars = None  # type: ignore[assignment]
                logger.debug("Could not set ACP session context", exc_info=True)
            if approval_cb:
                try:
                    from tools import terminal_tool as _terminal_tool
                    previous_approval_cb = _terminal_tool._get_approval_callback()
                    _terminal_tool.set_approval_callback(approval_cb)
                except Exception:
                    logger.debug("Could not set ACP approval callback", exc_info=True)
            if edit_approval_requester:
                try:
                    from acp_adapter.edit_approval import set_edit_approval_requester

                    edit_approval_token = set_edit_approval_requester(edit_approval_requester)
                except Exception:
                    logger.debug("Could not set ACP edit approval requester", exc_info=True)
            # Signal to tools.approval that we have an interactive callback
            # and the non-interactive auto-approve path must not fire. Uses a
            # contextvar (not os.environ) so concurrent executor workers don't
            # race on the flag (GHSA-96vc-wcxf-jjff).
            interactive_token = set_clover_interactive_context(True)
            # Propagate the originating ACP session id to tools that want to
            # tag side-effects with it (e.g. ``kanban_create`` stamps it on
            # the new task so clients can render a per-session board). Save
            # and restore around the agent call so a re-used executor thread
            # never leaks one session's id into the next session's tools.
            previous_session_id = os.environ.get("CLOVER_SESSION_ID")
            os.environ["CLOVER_SESSION_ID"] = session_id
            # Auto-titling fires inside the turn prologue now; give the agent
            # this session's notifier so a new title reaches the client as a
            # session-info update instead of waiting for the next one.
            def _notify_title_update(_title: str, _source: str) -> None:
                if conn:
                    loop.call_soon_threadsafe(
                        asyncio.create_task,
                        self._send_session_info_update(session_id),
                    )

            agent._on_session_title = _notify_title_update
            try:
                result = agent.run_conversation(
                    user_message=user_content,
                    conversation_history=state.history,
                    task_id=session_id,
                    persist_user_message=user_text or "[Image attachment]",
                )
                return result
            except Exception as e:
                logger.exception("Agent error in session %s", session_id)
                return {"final_response": f"Error: {e}", "messages": state.history, "failed": True}
            finally:
                # Restore the interactive contextvar for this context.
                if interactive_token is not None:
                    reset_clover_interactive_context(interactive_token)
                # Restore CLOVER_SESSION_ID symmetrically.
                if previous_session_id is None:
                    os.environ.pop("CLOVER_SESSION_ID", None)
                else:
                    os.environ["CLOVER_SESSION_ID"] = previous_session_id
                if approval_cb:
                    try:
                        from tools import terminal_tool as _terminal_tool
                        _terminal_tool.set_approval_callback(previous_approval_cb)
                    except Exception:
                        logger.debug("Could not restore approval callback", exc_info=True)
                if edit_approval_token is not None:
                    try:
                        from acp_adapter.edit_approval import reset_edit_approval_requester

                        reset_edit_approval_requester(edit_approval_token)
                    except Exception:
                        logger.debug("Could not restore ACP edit approval requester", exc_info=True)
                if session_tokens is not None and clear_session_vars is not None:
                    try:
                        clear_session_vars(session_tokens)
                    except Exception:
                        logger.debug("Could not clear ACP session context", exc_info=True)

        try:
            # Snapshot the internal Clover DB session id before the turn so we
            # can detect a compression-driven session rotation afterwards. The
            # ACP `session_id` stays the stable client handle; agent.session_id
            # is the live internal head that compression may rotate.
            pre_turn_clover_id = getattr(state.agent, "session_id", None)
            # Wrap the executor call in a fresh copy of the current context so
            # concurrent ACP sessions on the shared ThreadPoolExecutor don't
            # stomp on each other's ContextVar writes (CLOVER_SESSION_KEY in
            # particular — used by the interactive sudo password cache scope).
            ctx = contextvars.copy_context()
            claimed["run"] = _executor.submit(ctx.run, _run_agent)
            result = await asyncio.wrap_future(claimed["run"])
        except Exception:
            logger.exception("Executor error for session %s", session_id)
            if completion is not None:
                from acp_adapter.completions import CompletionBroker

                CompletionBroker.settle(completion, delivered=False)
            with state.runtime_lock:
                state.is_running = False
                state.current_prompt_text = ""
                self._forget_interrupt(state)
            if no_tools_mode():
                raise acp.RequestError(-32603, "the turn failed", error_data(None))
            await self._tell_goal_failed(session_id, "the last turn")
            return PromptResponse(stop_reason="end_turn")

        if completion is not None:
            from acp_adapter.completions import CompletionBroker

            CompletionBroker.settle(completion, delivered=True)

        # A turn that broke off can say only ``partial`` or ``error``, with the engine's own sentence as the reply.
        broke_off = any(result.get(key) for key in ("failed", "partial", "error")) or result.get("completed") is False
        stopped = state.cancel_event and state.cancel_event.is_set()
        if no_tools_mode() and broke_off and not stopped:
            with state.runtime_lock:
                state.is_running = False
                state.current_prompt_text = ""
                self._forget_interrupt(state)
            raise acp.RequestError(-32603, "the turn failed", error_data(result.get("failure_reason")))

        if result.get("messages"):
            state.history = result["messages"]
            # Persist updated history so sessions survive process restarts.
            self.session_manager.save_session(session_id)

        # Detect a compression-driven internal session rotation. If the agent's
        # DB head moved during the turn, emit a session_info_update carrying
        # _meta.clover.sessionProvenance so ACP clients can render the boundary
        # and keep old/new ids in lineage. The ACP session_id is unchanged.
        post_turn_clover_id = getattr(state.agent, "session_id", None)
        if (
            conn
            and post_turn_clover_id
            and pre_turn_clover_id
            and post_turn_clover_id != pre_turn_clover_id
        ):
            try:
                await self._send_session_info_update(
                    session_id,
                    current_clover_session_id=post_turn_clover_id,
                    previous_clover_session_id=pre_turn_clover_id,
                )
            except Exception:
                logger.debug(
                    "Could not emit ACP provenance update after rotation for %s",
                    session_id,
                    exc_info=True,
                )

        # None, not a missing key, when a Stop came before any reply.
        final_response = result.get("final_response") or ""
        streamed_message = False
        if silent_filter is not None:
            silent_filter.flush()
            streamed_message = silent_filter.sent_any
        # Same rule as Telegram: a reply that is only [SILENT]/NO_REPLY is not sent.
        final_response = filter_final_text(final_response)
        cancelled = bool(state.cancel_event and state.cancel_event.is_set())
        interrupted = bool(result.get("interrupted")) or cancelled
        # Clover' local "waiting for model response" interrupt status is metadata,
        # not assistant prose — clients get cancellation from stop_reason instead.
        from agent.conversation_loop import INTERRUPT_WAITING_FOR_MODEL_PREFIX

        suppress_interrupt_response = interrupted and final_response.startswith(
            INTERRUPT_WAITING_FOR_MODEL_PREFIX
        )
        if (
            final_response
            and conn
            and not suppress_interrupt_response
            and (not streamed_message or result.get("response_transformed"))
        ):
            # Deliver the final response when streaming did not already send it,
            # or when a plugin hook transformed the response after streaming
            # finished (e.g. transform_llm_output) — otherwise the appended /
            # rewritten text never reaches the client.
            update = acp.update_agent_message_text(final_response)
            await conn.session_update(session_id, update)

        # Mark this turn idle before draining queued work so recursive prompt()
        # calls can acquire the session. Queued turns are intentionally run as
        # normal follow-up user prompts, preserving role alternation and history.
        with state.runtime_lock:
            unread_steers = take_unread(state, result)
            state.is_running = False
            state.current_prompt_text = ""
            # A Stop after the agent's own cleanup stopped this turn, not the next.
            self._forget_interrupt(state)

        # An interrupted or failed turn is no work to check; the goal stays active.
        # Turns that broke off can say only ``partial`` or ``error``.
        failed = any(result.get(key) for key in ("failed", "partial", "error"))
        if failed and not interrupted:
            await self._tell_goal_failed(session_id, "the last turn")
        elif session_id in self._goal_sessions and not interrupted:
            decision = None
            try:
                from clover_cli.goals import GoalManager

                goal_mgr = GoalManager(session_id)
                if goal_mgr.is_active():
                    decision = await asyncio.to_thread(
                        goal_mgr.evaluate_after_turn,
                        final_response or "",
                    )
                    cont_prompt = decision.get("continuation_prompt")
                    # /goal pause or Stop may have come in since the decision.
                    # If a newer turn began meanwhile, its own check decides:
                    # two checks must not both continue the goal.
                    if (
                        decision.get("should_continue")
                        and cont_prompt
                        and session_id in self._goal_sessions
                        and self._turns_started.get(session_id) == turn_number
                    ):
                        self._drop_goal_continuations(state, first_turn=False)
                        with state.runtime_lock:
                            state.queued_prompts.append(cont_prompt)
                    # Done, parked or out of turns: say so, or the goal just
                    # goes quiet. Not after a pause, clear or Stop meanwhile.
                    notice = decision.get("message")
                    waiting_since = None
                    if decision.get("verdict") in {"wait", "waiting"}:
                        # Each message during the wait ends here: say it once.
                        waiting_since = goal_mgr.state.waiting_since
                        told = self._goal_waits_told.get(session_id) == waiting_since
                        notice = "" if told else goal_on_hold_text(goal_mgr.state)
                    if (
                        conn
                        and notice
                        and not decision.get("should_continue")
                        and session_id in self._goal_sessions
                    ):
                        status = decision.get("status")
                        title = {"done": "Goal done", "paused": "Goal paused"}.get(status, "Goal on hold")
                        await self._send_goal_notice(goal_mgr, title, notice)
                        if waiting_since is not None:
                            self._goal_waits_told[session_id] = waiting_since
                # Parked or superseded goals stay; paused and done ones go.
                if not GoalManager(session_id).is_active():
                    self._goal_sessions.discard(session_id)
            except Exception:
                logger.warning("ACP goal continuation check failed for %s", session_id, exc_info=True)
                if decision is None:
                    await self._tell_goal_failed(session_id, "the goal check")

        while True:
            with state.runtime_lock:
                # A turn that started during the goal check drains the queue
                # itself; feeding it now would redirect that turn.
                if state.is_running or not state.queued_prompts:
                    break
                next_prompt = state.queued_prompts.pop(0)
                stops = state.stops
            if conn and not self._is_stale_goal_turn(session_id, next_prompt):
                await conn.session_update(
                    session_id,
                    acp.update_user_message_text(next_prompt),
                )
            if self._is_stale_goal_turn(session_id, next_prompt):
                continue
            if state.stops != stops:
                if not self._is_goal_text(state, next_prompt):
                    state.interrupted_prompt_text = next_prompt
                continue
            await self.prompt(
                prompt=[TextContentBlock(type="text", text=next_prompt)],
                session_id=session_id,
            )

        usage = None
        if any(result.get(key) is not None for key in ("prompt_tokens", "completion_tokens", "total_tokens")):
            usage = Usage(
                input_tokens=result.get("prompt_tokens", 0),
                output_tokens=result.get("completion_tokens", 0),
                total_tokens=result.get("total_tokens", 0),
                thought_tokens=result.get("reasoning_tokens"),
                cached_read_tokens=result.get("cache_read_tokens"),
            )

        await self._send_usage_update(state)

        stop_reason = "cancelled" if cancelled else "end_turn"
        # Not after a Stop: that dropped them with the turn.
        meta = {"clover": {"unreadSteers": unread_steers}} if unread_steers and not cancelled else None
        return PromptResponse(stop_reason=stop_reason, usage=usage, field_meta=meta)

    # ---- Slash commands (headless) -------------------------------------------

    @classmethod
    def _available_commands(cls) -> list[AvailableCommand]:
        commands: list[AvailableCommand] = []
        for spec in cls._ADVERTISED_COMMANDS:
            input_hint = spec.get("input_hint")
            commands.append(
                AvailableCommand(
                    name=spec["name"],
                    description=spec["description"],
                    input=UnstructuredCommandInput(hint=input_hint)
                    if input_hint
                    else None,
                )
            )
        return commands

    async def _send_available_commands_update(self, session_id: str) -> None:
        """Advertise supported slash commands to the connected ACP client."""
        if not self._conn:
            return

        try:
            await self._conn.session_update(
                session_id=session_id,
                update=AvailableCommandsUpdate(
                    session_update="available_commands_update",
                    available_commands=self._available_commands(),
                ),
            )
        except Exception:
            logger.warning(
                "Failed to advertise ACP slash commands for session %s",
                session_id,
                exc_info=True,
            )

    def _schedule_available_commands_update(self, session_id: str) -> None:
        """Send the command advertisement after the session response is queued."""
        if not self._conn:
            return
        loop = asyncio.get_running_loop()
        loop.call_soon(
            asyncio.create_task, self._send_available_commands_update(session_id)
        )

    def _execute_slash_command(self, text: str, state: SessionState) -> CommandOutcome | None:
        """Dispatch a slash command and return a :class:`CommandOutcome`.

        Returns ``None`` for unrecognized commands so they fall through
        to the LLM (the user may have typed ``/something`` as prose).
        """
        parts = text.split(maxsplit=1)
        cmd = self._slash_name(text)
        args = parts[1].strip() if len(parts) > 1 else ""

        handler = {
            "status": self._cmd_status,
            "usage": self._cmd_usage,
            "stop": self._cmd_stop,
            "undo": self._cmd_undo,
            "personality": self._cmd_personality,
            "reasoning": self._cmd_reasoning,
            "skills": self._cmd_skills,
            "reload-skills": self._cmd_reload_skills,
            "proactive": self._cmd_proactive,
            "cron": self._cmd_cron,
            "pair": self._cmd_pair,
            "connect": self._cmd_connect,
            "help": self._cmd_help,
            "model": self._cmd_model,
            "tools": self._cmd_tools,
            "context": self._cmd_context,
            "reset": self._cmd_reset,
            "compress": self._cmd_compress,
            "steer": self._cmd_steer,
            "queue": self._cmd_queue,
            "version": self._cmd_version,
        }.get(cmd)

        extra_handler = EXTRA_COMMAND_HANDLERS.get(cmd) if handler is None else None
        if handler is None and extra_handler is None:
            return None  # not a known command — let the LLM handle it

        # Slash handlers run on the event-loop thread, OUTSIDE the per-turn
        # contextvars.copy_context() that pins the session cwd for the agent
        # call. ``/compress`` and ``/model`` reach code that REBUILDS the
        # system prompt (agent._build_system_prompt -> resolve_agent_cwd), so
        # an unpinned handler bakes the Clover install tree into the session's
        # cached prompt — persisted, and therefore poisoning every later turn
        # even though the turn itself is pinned. Pin inside a fresh context so
        # the write can't leak into other concurrent ACP sessions and needs no
        # teardown.
        def _dispatch() -> CommandOutcome:
            try:
                from agent.runtime_cwd import set_session_cwd

                set_session_cwd(state.cwd)
            except Exception:
                logger.debug("Could not pin ACP session cwd for slash command", exc_info=True)
            result = extra_handler(self, args, state) if extra_handler is not None else handler(args, state)
            if isinstance(result, CommandOutcome):
                return result
            return CommandOutcome(text=str(result))

        try:
            return contextvars.copy_context().run(_dispatch)
        except Exception as e:
            logger.error("Slash command /%s error: %s", cmd, e, exc_info=True)
            return CommandOutcome(text=f"Error executing /{cmd}: {e}")

    def _handle_slash_command(self, text: str, state: SessionState) -> str | None:
        """Dispatch a slash command and return the plain-text response.

        Backward-compatible wrapper around :meth:`_execute_slash_command`.
        Returns ``None`` for unrecognized commands so they fall through
        to the LLM (the user may have typed ``/something`` as prose).
        """
        outcome = self._execute_slash_command(text, state)
        return outcome.text if outcome is not None else None

    def _cmd_help(self, args: str, state: SessionState) -> str:
        lines = ["Available commands:", ""]
        for cmd, desc in self._SLASH_COMMANDS.items():
            lines.append(f"  /{cmd:10s}  {desc}")
        lines.append("")
        lines.append("Unrecognized /commands are sent to the model as normal messages.")
        return "\n".join(lines)

    def _cmd_model(self, args: str, state: SessionState) -> str:
        if not args:
            model = state.model or getattr(state.agent, "model", "unknown")
            provider = getattr(state.agent, "provider", None) or "auto"
            return f"Current model: {model}\nProvider: {provider}"

        current_provider = getattr(state.agent, "provider", None) or "openrouter"
        target_provider, new_model = self._resolve_model_selection(args, current_provider)

        state.model = new_model
        state.agent = self.session_manager._make_agent(
            session_id=state.session_id,
            cwd=state.cwd,
            model=new_model,
            requested_provider=target_provider,
        )
        self._apply_session_mcp_toolsets(state, reason="model switch")
        self.session_manager.save_session(state.session_id)
        provider_label = getattr(state.agent, "provider", None) or target_provider or current_provider
        logger.info("Session %s: model switched to %s", state.session_id, new_model)
        return f"Model switched to: {new_model}\nProvider: {provider_label}"

    def _cmd_tools(self, args: str, state: SessionState) -> str:
        try:
            from model_tools import get_tool_definitions
            from types import SimpleNamespace
            from agent.memory_manager import inject_memory_provider_tools

            toolsets = _expand_acp_enabled_toolsets(
                getattr(state.agent, "enabled_toolsets", None) or ["clover-acp"]
            )
            tools = get_tool_definitions(enabled_toolsets=toolsets, quiet_mode=True)
            tool_view = SimpleNamespace(
                tools=list(tools or []),
                valid_tool_names={
                    tool.get("function", {}).get("name")
                    for tool in tools or []
                    if isinstance(tool, dict)
                },
                enabled_toolsets=toolsets,
                _memory_manager=getattr(state.agent, "_memory_manager", None),
            )
            inject_memory_provider_tools(tool_view)
            tools = tool_view.tools
            if not tools:
                return "No tools available."
            lines = [f"Available tools ({len(tools)}):"]
            for t in tools:
                name = (t.get("function") or {}).get("name", "?")
                desc = (t.get("function") or {}).get("description", "")
                # Truncate long descriptions
                if len(desc) > 80:
                    desc = desc[:77] + "..."
                lines.append(f"  {name}: {desc}")
            return "\n".join(lines)
        except Exception as e:
            return f"Could not list tools: {e}"

    def _cmd_context(self, args: str, state: SessionState) -> str:
        """Show ACP session context pressure and compression guidance."""
        n_messages = len(state.history)

        # Count by role.
        roles: dict[str, int] = {}
        for msg in state.history:
            role = msg.get("role", "unknown")
            roles[role] = roles.get(role, 0) + 1

        agent = state.agent
        model = state.model or getattr(agent, "model", "")
        provider = getattr(agent, "provider", None) or "auto"
        compressor = getattr(agent, "context_compressor", None)
        context_length = int(getattr(compressor, "context_length", 0) or 0)
        threshold_tokens = int(getattr(compressor, "threshold_tokens", 0) or 0)

        try:
            from agent.model_metadata import estimate_request_tokens_rough

            system_prompt = getattr(agent, "_cached_system_prompt", "") or ""
            tools = getattr(agent, "tools", None) or None
            approx_tokens = estimate_request_tokens_rough(
                state.history,
                system_prompt=system_prompt,
                tools=tools,
            )
        except Exception:
            logger.debug("Could not estimate ACP context usage", exc_info=True)
            approx_tokens = 0

        if threshold_tokens <= 0 and context_length > 0:
            threshold_tokens = int(context_length * 0.80)

        lines = [
            f"Conversation: {n_messages} messages"
            if n_messages
            else "Conversation is empty (no messages yet).",
            f"  user: {roles.get('user', 0)}, assistant: {roles.get('assistant', 0)}, "
            f"tool: {roles.get('tool', 0)}, system: {roles.get('system', 0)}",
        ]
        if model:
            lines.append(f"Model: {model}")
        lines.append(f"Provider: {provider}")

        if approx_tokens > 0:
            if context_length > 0:
                usage_pct = (approx_tokens / context_length) * 100
                lines.append(
                    f"Context usage: ~{approx_tokens:,} / {context_length:,} tokens ({usage_pct:.1f}%)"
                )
            else:
                lines.append(f"Context usage: ~{approx_tokens:,} tokens")

        if threshold_tokens > 0:
            if approx_tokens > 0:
                threshold_pct = (threshold_tokens / context_length) * 100 if context_length > 0 else 0
                remaining = max(threshold_tokens - approx_tokens, 0)
                if approx_tokens >= threshold_tokens:
                    lines.append(
                        f"Compression: due now (threshold ~{threshold_tokens:,}"
                        + (f", {threshold_pct:.0f}%" if threshold_pct else "")
                        + "). Run /compress."
                    )
                else:
                    lines.append(
                        f"Compression: ~{remaining:,} tokens until threshold "
                        f"(~{threshold_tokens:,}"
                        + (f", {threshold_pct:.0f}%" if threshold_pct else "")
                        + ")."
                    )
            else:
                lines.append(f"Compression threshold: ~{threshold_tokens:,} tokens")

        if getattr(agent, "compression_enabled", True) is False:
            lines.append(
                "Auto-compaction is disabled (compression.enabled: false); "
                "/compress still compresses manually."
            )
        else:
            lines.append("Tip: run /compress to compress manually before the threshold.")

        card = build_context_card(
            message_count=n_messages,
            roles=roles,
            model=model,
            provider=provider,
            used_tokens=approx_tokens,
            window_size=context_length,
            threshold_tokens=threshold_tokens,
            compression_enabled=getattr(agent, "compression_enabled", True) is not False,
        )
        return CommandOutcome(text="\n".join(lines), card=card)

    def _cmd_reset(self, args: str, state: SessionState) -> str:
        state.history.clear()
        reset_failed = False
        try:
            reset_session_state = getattr(state.agent, "reset_session_state", None)
            if callable(reset_session_state):
                reset_session_state()
        except Exception:
            reset_failed = True
            logger.warning("ACP session state reset failed for %s", state.session_id, exc_info=True)
        finally:
            self.session_manager.save_session(state.session_id)
        if reset_failed:
            return "Conversation history cleared. Agent session state reset failed; see logs."
        return "Conversation history cleared."

    def _cmd_compress(self, args: str, state: SessionState) -> CommandOutcome:
        if not state.history:
            return CommandOutcome(
                text="Nothing to compress — conversation is empty.",
                card=build_compress_card(
                    before_messages=0,
                    after_messages=0,
                    before_tokens=0,
                    after_tokens=0,
                    compressed=False,
                ),
            )
        try:
            agent = state.agent
            # No compression_enabled gate: the flag disables *automatic*
            # compaction only; manual /compress must keep working (matches
            # the CLI /compress and gateway handlers).
            if not hasattr(agent, "_compress_context"):
                msg = "Context compression not available for this agent."
                return CommandOutcome(
                    text=msg,
                    card=build_compress_card(
                        before_messages=len(state.history),
                        after_messages=len(state.history),
                        before_tokens=0,
                        after_tokens=0,
                        compressed=False,
                        error=msg,
                    ),
                )

            from agent.model_metadata import estimate_request_tokens_rough

            original_count = len(state.history)
            # Include system prompt + tool schemas so the figure reflects real
            # request pressure, not a transcript-only underestimate (#6217).
            _sys_prompt = getattr(agent, "_cached_system_prompt", "") or ""
            _tools = getattr(agent, "tools", None) or None
            approx_tokens = estimate_request_tokens_rough(
                state.history, system_prompt=_sys_prompt, tools=_tools
            )
            original_session_db = getattr(agent, "_session_db", None)

            try:
                # ACP sessions must keep a stable session id, so avoid the
                # SQLite session-splitting side effect inside _compress_context.
                agent._session_db = None
                compressed, _ = agent._compress_context(
                    state.history,
                    getattr(agent, "_cached_system_prompt", "") or "",
                    approx_tokens=approx_tokens,
                    task_id=state.session_id,
                    force=True,
                )
            finally:
                agent._session_db = original_session_db

            state.history = compressed
            self.session_manager.save_session(state.session_id)

            new_count = len(state.history)
            _sys_prompt_after = getattr(agent, "_cached_system_prompt", "") or _sys_prompt
            _tools_after = getattr(agent, "tools", None) or _tools
            new_tokens = estimate_request_tokens_rough(
                state.history,
                system_prompt=_sys_prompt_after,
                tools=_tools_after,
            )
            return CommandOutcome(
                text=(
                    f"Context compressed: {original_count} -> {new_count} messages\n"
                    f"~{approx_tokens:,} -> ~{new_tokens:,} tokens"
                ),
                card=build_compress_card(
                    before_messages=original_count,
                    after_messages=new_count,
                    before_tokens=approx_tokens,
                    after_tokens=new_tokens,
                    compressed=True,
                ),
            )
        except Exception as e:
            msg = f"Compression failed: {e}"
            return CommandOutcome(
                text=msg,
                card=build_compress_card(
                    before_messages=len(state.history),
                    after_messages=len(state.history),
                    before_tokens=0,
                    after_tokens=0,
                    compressed=False,
                    error=msg,
                ),
            )

    def _cmd_steer(self, args: str, state: SessionState) -> str:
        steer_text = args.strip()
        if not steer_text:
            return "Usage: /steer <guidance>"

        if state.is_running and hasattr(state.agent, "steer"):
            try:
                if state.agent.steer(steer_text):
                    preview = steer_text[:80] + ("..." if len(steer_text) > 80 else "")
                    return f"⏩ Steer queued for the active turn: {preview}"
            except Exception as exc:
                logger.warning("ACP steer failed for session %s: %s", state.session_id, exc)
                return f"⚠️ Steer failed: {exc}"

        with state.runtime_lock:
            state.queued_prompts.append(steer_text)
            depth = len(state.queued_prompts)
        return f"No active turn — queued for the next turn. ({depth} queued)"

    def _cmd_queue(self, args: str, state: SessionState) -> str | CommandOutcome:
        queued_text = args.strip()
        if not queued_text:
            return "Usage: /queue <prompt>"
        with state.runtime_lock:
            state.queued_prompts.append(queued_text)
            depth = len(state.queued_prompts)
            # Idle: nothing would ever drain the queue, so start it now. The
            # rest of the queue runs after that turn.
            first = None if state.is_running else state.queued_prompts.pop(0)
        if first is not None:
            return CommandOutcome(text="Nothing is running, so this starts now.", follow_up_prompt=first)
        return f"Queued for the next turn. ({depth} queued)"

    def _cmd_version(self, args: str, state: SessionState) -> str:
        return f"Clover v{CLOVER_VERSION}"

    # ---- Commands shared with the messaging gateway ---------------------------
    # App chats reach `clover acp` only from devices the host has paired, and
    # the host runs as the computer owner, so the person here is the owner:
    # owner-only commands (/pair, /update) run without the gateway's
    # messenger allowlist check. See clover_cli/chat_commands.py.

    @classmethod
    def _slash_name(cls, text: str) -> str:
        parts = text.split(maxsplit=1)
        cmd = parts[0].lstrip("/").lower() if parts else ""
        return cls._COMMAND_ALIASES.get(cmd, cmd)

    def _cmd_pair(self, args: str, state: SessionState) -> str:
        from clover_cli import phone_host
        from clover_constants import get_clover_home

        return phone_host.pair_reply(get_clover_home())

    def _cmd_connect(self, args: str, state: SessionState) -> str:
        from clover_cli.slash_exec import CommandContext, execute_command

        return execute_command("connect", CommandContext(surface="app", args=args)).text

    def _cmd_status(self, args: str, state: SessionState) -> CommandOutcome:
        agent = state.agent
        provider = getattr(agent, "provider", None) or "unknown"
        model = state.model or getattr(agent, "model", "") or "default"
        with state.runtime_lock:
            queued = len(state.queued_prompts)
        user_turns = sum(1 for m in state.history if m.get("role") == "user")
        lines = [
            f"Clover v{CLOVER_VERSION}",
            f"Session: {state.session_id}",
            f"Model: {model} ({provider})",
            f"Working directory: {state.cwd}",
            f"Messages: {len(state.history)} ({user_turns} from you)",
            f"Running: {'yes' if state.is_running else 'no'}; queued: {queued}",
        ]
        total = getattr(agent, "session_total_tokens", None)
        if isinstance(total, int) and total:
            lines.append(f"Tokens this session: {total:,}")
        card = build_status_card(
            version=str(CLOVER_VERSION),
            session_id=state.session_id,
            model=str(model),
            provider=str(provider),
            cwd=str(state.cwd),
            message_count=len(state.history),
            user_turns=user_turns,
            running=bool(state.is_running),
            queued=queued,
            tokens=total if isinstance(total, int) else None,
        )
        return CommandOutcome(text="\n".join(lines), card=card)

    def _cmd_usage(self, args: str, state: SessionState) -> str:
        from agent.account_usage import fetch_account_usage, render_account_usage_lines

        agent = state.agent
        lines: list[str] = []
        calls = getattr(agent, "session_api_calls", 0)
        if isinstance(calls, int) and calls > 0:
            lines.append(t("gateway.usage.header_session"))
            lines.append(t("gateway.usage.label_model", model=getattr(agent, "model", state.model)))
            lines.append(t("gateway.usage.label_input_tokens", count=f"{getattr(agent, 'session_input_tokens', 0) or 0:,}"))
            lines.append(t("gateway.usage.label_output_tokens", count=f"{getattr(agent, 'session_output_tokens', 0) or 0:,}"))
            lines.append(t("gateway.usage.label_total", count=f"{getattr(agent, 'session_total_tokens', 0) or 0:,}"))
            lines.append(t("gateway.usage.label_api_calls", count=calls))
        else:
            from agent.model_metadata import estimate_messages_tokens_rough

            msgs = [m for m in state.history if m.get("role") in {"user", "assistant"} and m.get("content")]
            lines.append(t("gateway.usage.header_session_info"))
            lines.append(t("gateway.usage.label_messages", count=len(msgs)))
            lines.append(t("gateway.usage.label_estimated_context", count=f"{estimate_messages_tokens_rough(msgs):,}"))
        provider = getattr(agent, "provider", None)
        if isinstance(provider, str) and provider:
            try:
                snapshot = fetch_account_usage(
                    provider,
                    base_url=getattr(agent, "base_url", None),
                    api_key=getattr(agent, "api_key", None),
                )
            except Exception:
                snapshot = None
            if snapshot:
                lines.append("")
                lines.extend(render_account_usage_lines(snapshot, markdown=True))
        return "\n".join(lines)

    def _cmd_stop(self, args: str, state: SessionState) -> str:
        with state.runtime_lock:
            running = state.is_running
            state.stops += 1
            state.queued_prompts.clear()
            if running and state.cancel_event:
                if state.current_prompt_text:
                    state.interrupted_prompt_text = state.current_prompt_text
                state.cancel_event.set()
                try:
                    request_hard_interrupt(state.agent)
                except Exception:
                    logger.debug("ACP /stop interrupt failed", exc_info=True)
        text = "⏹ Stopped the running turn." if running else "Nothing is running."
        if self._pause_goal_on_stop(state):
            text += "\nGoal paused. Use /goal resume to go on."
        return text

    def _rewind_history(self, state: SessionState, n: int) -> Optional[dict]:
        """Drop the last ``n`` user turns from history and the DB (active rows)."""
        user_idx = [i for i, m in enumerate(state.history) if m.get("role") == "user"]
        if not user_idx:
            return None
        n = min(max(n, 1), len(user_idx))
        cut = user_idx[-n]

        def _msg_text(raw: Any) -> str:
            val = raw or ""
            if isinstance(val, list):
                val = "\n".join(
                    p.get("text", "") for p in val if isinstance(p, dict) and p.get("type") == "text"
                )
            return str(val)

        # Chronological order from oldest-removed to newest-removed.
        sent_texts = [_msg_text(state.history[i].get("content")) for i in user_idx[-n:]]
        content = sent_texts[0] if sent_texts else ""
        undone_user_texts = [state.typed_commands.get(text.strip(), text) for text in sent_texts]
        removed = len(state.history) - cut
        prev_history = list(state.history)
        del state.history[cut:]
        db_error: Optional[str] = None
        db = self.session_manager._get_db()
        if db is not None:
            try:
                db.replace_messages(
                    state.session_id, state.history, active_only=True, archive_dropped=True
                )
            except Exception as exc:
                logger.warning("ACP rewind persist failed for %s", state.session_id, exc_info=True)
                state.history[:] = prev_history
                db_error = str(exc)
        out: dict[str, Any] = {
            "turns": n,
            "count": removed,
            "text": content,
            "undone_user_texts": undone_user_texts,
        }
        if db_error is not None:
            out["db_error"] = db_error
        return out

    def _take_last_user_turn_with_error(self, state: SessionState) -> tuple[Optional[str], Optional[str]]:
        if state.is_running:
            return None, None
        result = self._rewind_history(state, 1)
        if not result:
            return None, None
        if result.get("db_error"):
            return None, f"Failed to save retry to database: {result['db_error']}"
        return (result["text"] if result["text"].strip() else None), None

    def _take_last_user_turn(self, state: SessionState) -> Optional[str]:
        text, _err = self._take_last_user_turn_with_error(state)
        return text

    def _cmd_undo(self, args: str, state: SessionState) -> CommandOutcome:
        n = 1
        if args:
            try:
                n = int(args.split()[0])
            except ValueError:
                text = t("gateway.undo.invalid_count", arg=args.split()[0])
                return CommandOutcome(
                    text=text,
                    card=build_undo_card(status="error", error=text),
                )
        if state.is_running:
            text = "Wait for the running turn to finish, or /stop it first."
            return CommandOutcome(
                text=text,
                card=build_undo_card(status="error", error=text, busy=True),
            )
        result = self._rewind_history(state, n)
        if result is None:
            text = t("gateway.undo.nothing")
            return CommandOutcome(
                text=text,
                card=build_undo_card(status="noop"),
            )
        if result.get("db_error"):
            text = f"Failed to save undo to database: {result['db_error']}"
            return CommandOutcome(
                text=text,
                card=build_undo_card(status="error", error=text),
            )
        raw_text = result["text"]
        preview = raw_text[:200] + "..." if len(raw_text) > 200 else raw_text
        text = t("gateway.undo.removed", turns=result["turns"], count=result["count"], preview=preview)
        return CommandOutcome(
            text=text,
            card=build_undo_card(
                status="done",
                undone_count=result["turns"],
                undone_turns=result["turns"],
                removed_messages=result["count"],
                undone_user_texts=result.get("undone_user_texts"),
            ),
        )

    def _cmd_personality(self, args: str, state: SessionState) -> str:
        from clover_cli.chat_commands import PERSONALITY_UNCHANGED, personality_command
        from clover_cli.config import load_config

        try:
            config = load_config()
        except Exception:
            config = {}
        reply, new_prompt = personality_command(args, config)
        if new_prompt is not PERSONALITY_UNCHANGED:
            try:
                state.agent.ephemeral_system_prompt = new_prompt
            except Exception:
                pass
        return reply

    def _cmd_reasoning(self, args: str, state: SessionState) -> str:
        from clover_constants import parse_reasoning_effort

        words = [w for w in args.lower().split() if w]
        persist = any(w.lstrip("-–—") == "global" for w in words)
        words = [w for w in words if w.lstrip("-–—") != "global"]
        if not words:
            rc = getattr(state.agent, "reasoning_config", None)
            if not isinstance(rc, dict):
                level = "default"
            elif rc.get("enabled") is False:
                level = "none"
            else:
                level = rc.get("effort", "medium")
            return f"Reasoning effort: {level}\nUsage: /reasoning <none|low|medium|high|xhigh> [--global]"
        value = words[0]
        parsed = parse_reasoning_effort(value)
        if parsed is None:
            return t("gateway.reasoning.unknown_arg", arg=value)
        state.agent.reasoning_config = parsed
        if persist:
            from clover_cli.config import atomic_config_write, get_config_path, read_user_config_raw

            path = get_config_path()
            raw = read_user_config_raw(path)
            raw.setdefault("agent", {})["reasoning_effort"] = value
            atomic_config_write(path, raw)
            return t("gateway.reasoning.set_global", effort=value)
        return t("gateway.reasoning.set_session", effort=value)

    def _cmd_skills(self, args: str, state: SessionState) -> CommandOutcome:
        from clover_cli.chat_commands import skills_review
        from clover_cli.config import get_config_path

        text = skills_review(args, get_config_path())
        enabled, pending = extract_pending_write_items("skills")
        card = build_pending_writes_card(
            "skills",
            title="Skill changes",
            approval_enabled=enabled,
            pending=pending,
        )
        return CommandOutcome(text=text, card=card)

    def _cmd_reload_skills(self, args: str, state: SessionState) -> str:
        from clover_cli.chat_commands import reload_skills_report

        # The agent finds skills at run time (skills_list / skill_view), so the
        # gateway's one-shot next-turn note is not needed here.
        reply, _note = reload_skills_report()
        return reply

    def _cmd_proactive(self, args: str, state: SessionState) -> str:
        from clover_cli.proactive import proactive_command

        return proactive_command(args, can_change=True)

    def _cmd_cron(self, args: str, state: SessionState) -> str:
        from clover_cli.chat_commands import cron_list_text

        return cron_list_text()

    async def _run_update_command(
        self,
        text: str,
        state: SessionState,
        send,
        *,
        poll_interval: float = 2.0,
        stream_interval: float = 4.0,
        timeout: float = 1800.0,
    ) -> None:
        """/update and /repair: the gateway's pre-check and detached updater,
        with its output streamed into this reply like Telegram's.

        The updater runs detached, so it survives this `clover acp` process
        being restarted by the update (the host starts a fresh one, which then
        says how it ended: ``_tell_update_result``)."""
        from clover_cli import chat_commands, update_notice
        from clover_constants import get_clover_home

        parts = text.split(maxsplit=1)
        action = self._slash_name(text)
        args = parts[1].strip() if len(parts) > 1 else ""
        pre = await chat_commands.update_precheck(args, action)
        if pre is not None:
            await send(pre)
            return
        home = get_clover_home()
        note = None
        if action == "update":
            if await asyncio.to_thread(update_notice.already_running, home):
                await send("Clover is already updating. The chat that started it gets the result.")
                return
            update_notice.remember(home, state.session_id)
            note = update_notice.owed(home, state.session_id)
        try:
            err = await asyncio.to_thread(chat_commands.spawn_update, home, action)
        except Exception as exc:
            err = t("gateway.update.start_failed", error=exc)
        if err:
            if note is not None:
                update_notice.claim(home, note)
            await send(err)
            return
        await send(
            "Checking and safely repairing Clover…\n"
            if action == "repair"
            else t("gateway.update.starting") + "\n"
        )
        await self._follow_update(
            home, note, send, stream=True,
            poll_interval=poll_interval, stream_interval=stream_interval, timeout=timeout,
        )

    async def _tell_update_result(self, user_text: str, session_id: str) -> bool:
        """This chat asked for an update and has not heard how it ended: say so.

        True when *user_text* is only the host's request to pick up the reply
        that the update cut off. That reply was the updater's, not the model's.
        """
        from clover_cli import update_notice
        from clover_constants import get_clover_home

        home = get_clover_home()
        note = update_notice.owed(home, session_id)
        if note is None or self._conn is None:
            return False

        async def send(chunk: str) -> None:
            await self._conn.session_update(session_id, acp.update_agent_message_text(chunk))

        if update_notice.HOST_RESUME_MARK in user_text:
            await self._follow_update(home, note, send, stream=False)
            return True
        if await asyncio.to_thread(update_notice.ended_long_ago, home, note):
            await self._send_update_result(home, note, send, end="\n\n")
        return False

    @staticmethod
    async def _send_update_result(home, note: dict, send, *, end: str = "") -> None:
        """Tell the chat, unless another process already did."""
        from clover_cli import update_notice

        result = await asyncio.to_thread(update_notice.result_text, home, note)
        if not update_notice.claim(home, note):
            return
        try:
            await send(result + end)
        except Exception:
            update_notice.give_back(home, note)
            raise
        from clover_cli.chat_commands import UPDATE_EXIT_CODE

        (home / UPDATE_EXIT_CODE).unlink(missing_ok=True)

    async def _follow_update(
        self,
        home,
        note: Optional[dict],
        send,
        *,
        stream: bool,
        poll_interval: float = 2.0,
        stream_interval: float = 4.0,
        timeout: float = 1800.0,
    ) -> None:
        """Wait for the updater and say how it ended. ``stream`` also sends its
        output; ``note`` is None for /repair, which restarts nothing here."""
        from clover_cli import chat_commands, update_notice
        from tools.ansi_strip import strip_ansi

        output_path = home / chat_commands.UPDATE_OUTPUT
        exit_path = home / chat_commands.UPDATE_EXIT_CODE
        prompt_path = home / chat_commands.UPDATE_PROMPT
        ending = update_notice.Ending(home)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        offset = 0
        buffer = ""
        last_flush = loop.time()

        def _read() -> str:
            nonlocal offset
            if not stream:
                return ""
            try:
                data = output_path.read_bytes()
            except OSError:
                return ""
            if len(data) <= offset:
                return ""
            chunk = data[offset:].decode("utf-8", errors="replace")
            offset = len(data)
            return chunk

        async def _flush() -> None:
            nonlocal buffer, last_flush
            clean = strip_ansi(buffer).strip()
            buffer = ""
            last_flush = loop.time()
            if clean:
                await send(f"```\n{clean}\n```\n")

        while loop.time() < deadline:
            if note is None:
                over = exit_path.exists()
            else:
                over = await asyncio.to_thread(ending.reached)
            if over:
                buffer += _read()
                await _flush()
                if note is not None:
                    await self._send_update_result(home, note, send)
                    return
                try:
                    from clover_cli.update_contract import parse_update_exit_code

                    code = parse_update_exit_code(exit_path.read_text(encoding="utf-8"), home, ())
                except Exception:
                    code = 1
                await send("Repair finished." if code == 0 else "Repair failed. Run clover doctor.")
                exit_path.unlink(missing_ok=True)
                return
            if prompt_path.exists():
                # Nobody can answer in this reply; the updater takes its
                # default after its own timeout. Answer with the default now.
                try:
                    import json as _json

                    payload = _json.loads(prompt_path.read_text(encoding="utf-8"))
                    (home / chat_commands.UPDATE_RESPONSE).write_text(
                        str(payload.get("default", "")), encoding="utf-8"
                    )
                    if stream:
                        await send(f"(answered with the default: {payload.get('prompt', '')[:200]})\n")
                except Exception:
                    pass
            buffer += _read()
            if buffer.strip() and loop.time() - last_flush >= stream_interval:
                await _flush()
            await asyncio.sleep(poll_interval)
        await _flush()
        await send("The update is still running; ask /version in a few minutes to see the result.")

    # ---- Model switching (ACP protocol method) -------------------------------

    async def set_session_model(
        self, model_id: str, session_id: str, **kwargs: Any
    ) -> SetSessionModelResponse | None:
        """Switch the model for a session (called by ACP protocol)."""
        state = self.session_manager.get_session(session_id)
        if state:
            current_provider = getattr(state.agent, "provider", None)
            requested_provider, resolved_model = self._resolve_model_selection(
                model_id,
                current_provider or "openrouter",
            )
            state.model = resolved_model
            provider_changed = bool(current_provider and requested_provider != current_provider)
            current_base_url = None if provider_changed else getattr(state.agent, "base_url", None)
            current_api_mode = None if provider_changed else getattr(state.agent, "api_mode", None)
            rules = getattr(state.agent, "ephemeral_system_prompt", None)
            try:
                state.agent = self.session_manager._make_agent(
                    session_id=session_id,
                    cwd=state.cwd,
                    model=resolved_model,
                    requested_provider=requested_provider,
                    base_url=current_base_url,
                    api_mode=current_api_mode,
                )
            except OwnToolsError as exc:
                raise acp.RequestError(-32602, str(exc), {"errorKind": "own_tools"}) from exc
            except CannotStart as exc:
                raise acp.RequestError(-32603, str(exc), error_data(exc.reason)) from exc
            if no_tools_mode():
                state.agent.ephemeral_system_prompt = rules
            self._apply_session_mcp_toolsets(state, reason="model switch")
            self.session_manager.save_session(session_id)
            logger.info(
                "Session %s: model switched to %s via provider %s",
                session_id,
                resolved_model,
                requested_provider,
            )
            return SetSessionModelResponse()
        logger.warning("Session %s: model switch requested for missing session", session_id)
        return None

    async def set_session_mode(
        self, mode_id: str, session_id: str, **kwargs: Any
    ) -> SetSessionModeResponse | None:
        """Persist the editor-requested mode so ACP clients do not fail on mode switches."""
        state = self.session_manager.get_session(session_id)
        if state is None:
            logger.warning("Session %s: mode switch requested for missing session", session_id)
            return None
        normalized_mode = str(mode_id or "").strip()
        if normalized_mode not in self._MODE_TO_EDIT_APPROVAL_POLICY:
            normalized_mode = self._MODE_DEFAULT
        setattr(state, "mode", normalized_mode)
        self.session_manager.save_session(session_id)
        logger.info("Session %s: mode switched to %s", session_id, normalized_mode)
        return SetSessionModeResponse()

    async def set_config_option(
        self, config_id: str, session_id: str, value: str, **kwargs: Any
    ) -> SetSessionConfigOptionResponse | None:
        """Accept ACP config option updates even when Clover has no typed ACP config surface yet."""
        state = self.session_manager.get_session(session_id)
        if state is None:
            logger.warning("Session %s: config update requested for missing session", session_id)
            return None

        if str(config_id) == self._EDIT_APPROVAL_POLICY_CONFIG_ID:
            mode = self._EDIT_APPROVAL_POLICY_TO_MODE.get(str(value), self._MODE_DEFAULT)
            setattr(state, "mode", mode)
        else:
            options = getattr(state, "config_options", None)
            if not isinstance(options, dict):
                options = {}
            options[str(config_id)] = value
            setattr(state, "config_options", options)
        self.session_manager.save_session(session_id)
        logger.info("Session %s: config option %s updated", session_id, config_id)
        return SetSessionConfigOptionResponse(config_options=[])
