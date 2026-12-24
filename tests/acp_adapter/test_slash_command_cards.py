"""Tests for ACP slash command advertisement, execution, and commandCard payloads."""

from __future__ import annotations

import json
import sys
import time
from types import ModuleType, SimpleNamespace

import pytest
from acp.schema import AgentMessageChunk, TextContentBlock

from acp_adapter.command_cards import (
    CARD_KINDS,
    COMMAND_CARD_VERSION,
    parse_diff_files,
)
from acp_adapter.server import CloverACPAgent
from acp_adapter.session import SessionManager

ADDED_COMMANDS = {
    "agents",
    "bg",
    "blueprint",
    "bundles",
    "busy",
    "codex-runtime",
    "council",
    "curator",
    "debug",
    "diff",
    "egress",
    "goal",
    "heartbeat",
    "init",
    "insights",
    "kanban",
    "learn",
    "loop",
    "memory",
    "moa",
    "pause",
    "plan",
    "profile",
    "refine",
    "reload-mcp",
    "results",
    "review",
    "rollback",
    "save",
    "subgoal",
    "suggestions",
    "title",
    "whoami",
}


class FakeAgent:
    def __init__(self):
        self.model = "fake-model"
        self.provider = "fake-provider"
        self.enabled_toolsets = ["clover-acp"]
        self.disabled_toolsets = []
        self.tools = []
        self.valid_tool_names = {"skill_manage"}
        self._supports_active_turn_redirect = True
        self._cached_system_prompt = "sys"
        self.session_total_tokens = 1234
        self.context_compressor = SimpleNamespace(
            context_length=100_000,
            threshold_tokens=80_000,
        )
        self.compression_enabled = True
        self.steers = []
        self.redirects = []
        self.runs = []
        self.spawned_reviews = []

    def steer(self, text):
        self.steers.append(text)
        return True

    def redirect(self, text):
        self.redirects.append(text)
        return True

    def _compress_context(self, history, system_prompt, *, approx_tokens, task_id, force):
        return history[:1], {}

    def _spawn_background_review(self, **kwargs):
        self.spawned_reviews.append(kwargs)

    def run_conversation(self, *, user_message, conversation_history, task_id, **kwargs):
        self.runs.append(user_message)
        messages = list(conversation_history or [])
        messages.append({"role": "user", "content": user_message})
        final = f"ran: {user_message}"
        messages.append({"role": "assistant", "content": final})
        return {"final_response": final, "messages": messages}


class CaptureConn:
    def __init__(self):
        self.updates = []

    async def session_update(self, *args, **kwargs):
        if kwargs:
            self.updates.append((kwargs.get("session_id"), kwargs.get("update")))
        else:
            self.updates.append((args[0], args[1]))

    async def request_permission(self, *args, **kwargs):
        return SimpleNamespace(outcome="allow")


class FakeDb:
    def __init__(self):
        self.titles = {}

    def get_session(self, session_id, *_args, **_kwargs):
        return {"session_id": session_id, "title": self.titles.get(session_id)}

    def create_session(self, *_args, **_kwargs):
        return None

    def update_session(self, *_args, **_kwargs):
        return None

    def replace_messages(self, *_args, **_kwargs):
        return None

    def get_session_title(self, session_id):
        return self.titles.get(session_id)

    def set_session_title(self, session_id, title):
        self.titles[session_id] = title
        return True

    def export_session(self, session_id):
        return {
            "session_id": session_id,
            "model": "fake-model",
            "messages": [{"role": "user", "content": "hello"}],
        }

    def inbox_for_owners(self, owner_ids):
        return [
            {
                "key": "inbox_1",
                "title": "Async check",
                "state": "waiting",
                "payload": "All green",
            }
        ]


def make_agent(cwd="."):
    fake = FakeAgent()
    db = FakeDb()
    manager = SessionManager(agent_factory=lambda **kwargs: fake, db=db)
    acp_agent = CloverACPAgent(session_manager=manager)
    state = manager.create_session(cwd=str(cwd))
    conn = CaptureConn()
    acp_agent.on_connect(conn)
    return acp_agent, state, fake, conn, db


def assert_valid_card(card, expected_command, expected_kind=None):
    assert isinstance(card, dict)
    assert card["version"] == COMMAND_CARD_VERSION
    assert card["command"] == expected_command
    assert card["kind"] in CARD_KINDS
    if expected_kind is not None:
        assert card["kind"] == expected_kind
    assert isinstance(card["title"], str) and card["title"]
    assert isinstance(card["data"], dict)


def _first_card_update(conn):
    for _sid, update in conn.updates:
        if isinstance(update, AgentMessageChunk) and update.field_meta:
            clover = update.field_meta.get("clover") or {}
            if "commandCard" in clover:
                return update, clover["commandCard"]
    raise AssertionError(f"No commandCard update found in {conn.updates!r}")


def _install_fake_mod(monkeypatch, name, **attrs):
    m = _fake_mod(name, **attrs)
    monkeypatch.setitem(sys.modules, name, m)
    if "." in name:
        parent_name, attr = name.rsplit(".", 1)
        parent = sys.modules.get(parent_name)
        if parent is None:
            parent = _fake_mod(parent_name, __path__=[])
            monkeypatch.setitem(sys.modules, parent_name, parent)
        monkeypatch.setattr(parent, attr, m, raising=False)
    return m


def _fake_mod(name, **attrs):
    m = ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


# ---- Advertisement & backward compatibility --------------------------------


def test_all_new_commands_registered_and_advertised():
    slash_names = set(CloverACPAgent._SLASH_COMMANDS.keys())
    advertised_names = {entry["name"] for entry in CloverACPAgent._ADVERTISED_COMMANDS}
    available_names = {cmd.name for cmd in CloverACPAgent._available_commands()}

    missing_slash = ADDED_COMMANDS - slash_names
    missing_adv = ADDED_COMMANDS - advertised_names
    missing_avail = ADDED_COMMANDS - available_names

    assert not missing_slash, f"Missing from _SLASH_COMMANDS: {sorted(missing_slash)}"
    assert not missing_adv, f"Missing from _ADVERTISED_COMMANDS: {sorted(missing_adv)}"
    assert not missing_avail, f"Missing from _available_commands(): {sorted(missing_avail)}"
    assert slash_names == advertised_names == available_names


def test_unrecognized_slash_command_returns_none():
    acp_agent, state, _fake, _conn, _db = make_agent()
    assert acp_agent._execute_slash_command("/not-a-real-command", state) is None
    assert acp_agent._handle_slash_command("/not-a-real-command", state) is None


def test_handle_slash_command_returns_plain_text_string():
    acp_agent, state, _fake, _conn, _db = make_agent()
    text = acp_agent._handle_slash_command("/status", state)
    assert isinstance(text, str)
    assert "fake-model" in text


@pytest.mark.asyncio
async def test_prompt_emits_text_and_command_card_metadata():
    acp_agent, state, _fake, conn, _db = make_agent()
    state.history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]

    response = await acp_agent.prompt(
        session_id=state.session_id,
        prompt=[TextContentBlock(type="text", text="/status")],
    )

    assert response.stop_reason == "end_turn"
    update, card = _first_card_update(conn)
    assert isinstance(update.content, TextContentBlock)
    assert "fake-model" in update.content.text
    assert_valid_card(card, "status", "gauge")
    assert card["data"]["model"] == "fake-model"
    assert card["data"]["messageCount"] == 2
    assert card["data"]["tokens"] == 1234
    assert card["data"]["running"] is False


# ---- Upgraded existing commands --------------------------------------------


def test_context_card_fields():
    acp_agent, state, _fake, _conn, _db = make_agent()
    state.history = [
        {"role": "user", "content": "Explain ACP command cards."},
        {"role": "assistant", "content": "They attach typed metadata under _meta.clover."},
    ]
    outcome = acp_agent._execute_slash_command("/context", state)
    assert_valid_card(outcome.card, "context", "gauge")
    data = outcome.card["data"]
    assert data["messageCount"] == 2
    assert data["roles"]["user"] == 1
    assert data["roles"]["assistant"] == 1
    assert data["windowSize"] == 100_000
    assert data["thresholdTokens"] == 80_000
    assert data["usedTokens"] > 0
    assert "Conversation: 2 messages" in outcome.text


def test_compress_card_before_after_counts():
    acp_agent, state, _fake, _conn, _db = make_agent()
    state.history = [
        {"role": "user", "content": "msg 1 " * 20},
        {"role": "assistant", "content": "msg 2 " * 20},
        {"role": "user", "content": "msg 3 " * 20},
    ]
    outcome = acp_agent._execute_slash_command("/compress", state)
    assert_valid_card(outcome.card, "compress", "moment")
    data = outcome.card["data"]
    assert data["compressed"] is True
    assert data["beforeMessages"] == 3
    assert data["afterMessages"] == 1
    assert data["beforeTokens"] >= data["afterTokens"]
    assert "3 -> 1 messages" in outcome.text

    state.history.clear()
    empty = acp_agent._execute_slash_command("/compress", state)
    assert_valid_card(empty.card, "compress", "moment")
    assert empty.card["data"]["compressed"] is False


def test_skills_and_memory_pending_write_cards(monkeypatch):
    pending = {
        "skills": [
            {"id": "sk1", "skill": "deploy", "action": "create", "summary": "Add deploy steps"}
        ],
        "memory": [
            {"id": "mem1", "payload": {"name": "MEMORY.md", "description": "User prefers concise replies"}}
        ],
    }

    _install_fake_mod(
        monkeypatch,
        "tools.write_approval",
        SKILLS="skills",
        MEMORY="memory",
        write_approval_enabled=lambda _sub: True,
        pending_count=lambda sub: len(pending.get(sub, [])),
        list_pending=lambda sub: pending.get(sub, []),
    )
    _install_fake_mod(
        monkeypatch,
        "clover_cli.write_approval_commands",
        handle_pending_subcommand=lambda sub, args, set_mode_fn=None: f"pending for {sub}",
    )

    acp_agent, state, _fake, _conn, _db = make_agent()

    sk = acp_agent._execute_slash_command("/skills pending", state)
    assert_valid_card(sk.card, "skills", "list")
    assert sk.card["data"]["pendingCount"] == 1
    assert sk.card["data"]["pending"][0]["id"] == "sk1"
    cmds = {a["command"] for a in sk.card["actions"]}
    assert "/skills approve sk1" in cmds
    assert "/skills reject sk1" in cmds

    mem = acp_agent._execute_slash_command("/memory pending", state)
    assert_valid_card(mem.card, "memory", "list")
    assert mem.card["data"]["pendingCount"] == 1
    assert mem.card["data"]["pending"][0]["id"] == "mem1"
    mem_cmds = {a["command"] for a in mem.card["actions"]}
    assert "/memory approve mem1" in mem_cmds
    assert "/memory reject mem1" in mem_cmds


# ---- New commands & structured card payloads -------------------------------


def test_parse_diff_files_unified_and_stat():
    diff_text = (
        "diff --git a/foo.py b/foo.py\n"
        "--- a/foo.py\n"
        "+++ b/foo.py\n"
        "@@ -1,2 +1,3 @@\n"
        "-old\n"
        "+new1\n"
        "+new2\n"
    )
    files = parse_diff_files(diff=diff_text, untracked=["new_file.txt"])
    assert files == [
        {"path": "foo.py", "additions": 2, "deletions": 1, "untracked": False},
        {"path": "new_file.txt", "additions": 0, "deletions": 0, "untracked": True},
    ]

    stat_only = " acp_adapter/server.py | 10 ++++++----\n 1 file changed, 6 insertions(+), 4 deletions(-)\n"
    stat_files = parse_diff_files(stat=stat_only)
    assert stat_files == [
        {"path": "acp_adapter/server.py", "additions": 6, "deletions": 4, "untracked": False}
    ]


def test_diff_command_card(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "tools.working_diff",
        _fake_mod(
            "tools.working_diff",
            collect_working_diff=lambda cwd, mode: {
                "success": True,
                "stat": " a.py | 3 ++-\n",
                "diff": "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n-x\n+y\n+z\n",
                "untracked": ["u.py"],
                "empty": False,
            },
        ),
    )
    acp_agent, state, _fake, _conn, _db = make_agent()
    outcome = acp_agent._execute_slash_command("/diff", state)
    assert_valid_card(outcome.card, "diff", "list")
    data = outcome.card["data"]
    assert data["additions"] == 2
    assert data["deletions"] == 1
    assert [f["path"] for f in data["files"]] == ["a.py", "u.py"]


def test_agents_bg_and_results_cards(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "tools.process_registry",
        _fake_mod(
            "tools.process_registry",
            process_registry=SimpleNamespace(
                list_sessions=lambda: [
                    {"session_id": "p1", "command": "pytest -q", "status": "running", "uptime_seconds": 12}
                ]
            ),
        ),
    )
    acp_agent, state, _fake, _conn, _db = make_agent()

    bg = acp_agent._execute_slash_command("/bg summarize logs", state)
    assert_valid_card(bg.card, "bg", "moment")
    task_id = bg.card["data"]["taskId"]
    assert task_id and task_id.startswith("bg_")

    # Wait briefly for daemon thread completion
    deadline = time.time() + 2.0
    while time.time() < deadline:
        with acp_agent._bg_lock:
            if acp_agent._bg_tasks[task_id]["state"] != "running":
                break
        time.sleep(0.02)

    agents = acp_agent._execute_slash_command("/agents", state)
    assert_valid_card(agents.card, "agents", "list")
    kinds = {item["kind"] for item in agents.card["data"]["items"]}
    assert {"session", "background", "process"} <= kinds

    results = acp_agent._execute_slash_command("/results", state)
    assert_valid_card(results.card, "results", "list")
    result_ids = {item["id"] for item in results.card["data"]["items"]}
    assert {task_id, "inbox_1"} <= result_ids


def test_rollback_list_and_restore(monkeypatch):
    cps = [
        {
            "hash": "abcdef1234567890",
            "short_hash": "abcdef12",
            "timestamp": "2026-12-23T12:00:00Z",
            "reason": "before edit",
            "files_changed": 3,
        }
    ]

    init_kwargs = []
    restore_calls = []

    class FakeCP:
        def __init__(self, enabled=True, max_snapshots=20, max_total_size_mb=500, max_file_size_mb=10):
            init_kwargs.append({
                "enabled": enabled,
                "max_snapshots": max_snapshots,
                "max_total_size_mb": max_total_size_mb,
                "max_file_size_mb": max_file_size_mb,
            })
            self.enabled = enabled

        def list_checkpoints(self, _cwd):
            return cps

        def restore(self, _cwd, commit_hash, safe=True):
            restore_calls.append({"hash": commit_hash, "safe": safe})
            return {
                "success": True,
                "hash": commit_hash,
                "safe": safe,
                "skipped_user_edits": ["notes.md"],
                "skipped_oversize": ["big.bin"],
                "failed_deletes": ["locked.tmp"],
            }

    monkeypatch.setitem(
        sys.modules,
        "clover_cli.config",
        _fake_mod(
            "clover_cli.config",
            load_config=lambda: {
                "checkpoints": {
                    "enabled": True,
                    "max_snapshots": 7,
                    "max_total_size_mb": 123,
                    "max_file_size_mb": 4,
                }
            },
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "tools.checkpoint_manager",
        _fake_mod(
            "tools.checkpoint_manager",
            CheckpointManager=FakeCP,
            format_checkpoint_list=lambda items, cwd: f"{len(items)} checkpoints in {cwd}",
        ),
    )

    acp_agent, state, _fake, _conn, _db = make_agent()
    listed = acp_agent._execute_slash_command("/rollback", state)
    assert_valid_card(listed.card, "rollback", "list")
    assert listed.card["data"]["checkpoints"][0]["id"] == "abcdef12"
    assert listed.card["data"]["checkpoints"][0]["filesChanged"] == 3
    assert listed.card["actions"][0]["requiresConfirm"] is True
    assert listed.card["actions"][0]["command"] == "/rollback abcdef12"
    assert init_kwargs[-1] == {
        "enabled": True,
        "max_snapshots": 7,
        "max_total_size_mb": 123,
        "max_file_size_mb": 4,
    }

    # Without --confirm, /rollback <id> must NOT restore — it returns a confirm card.
    preview = acp_agent._execute_slash_command("/rollback 1", state)
    assert_valid_card(preview.card, "rollback", "list")
    assert preview.card["data"]["status"] == "confirm"
    assert preview.card["data"]["requiresConfirm"] is True
    assert preview.card["data"]["restored"] is False
    assert restore_calls == []
    assert any(a["command"] == "/rollback abcdef12 --confirm" for a in preview.card["actions"])

    # With --confirm, restore proceeds and surfaces kept/failed paths.
    restored = acp_agent._execute_slash_command("/rollback 1 --confirm", state)
    assert_valid_card(restored.card, "rollback", "list")
    assert restored.card["data"]["status"] == "done"
    assert restored.card["data"]["restored"] is True
    assert restored.card["data"]["restoredId"] == "abcdef12"
    assert restored.card["data"]["skipped_user_edits"] == ["notes.md"]
    assert restored.card["data"]["skipped_oversize"] == ["big.bin"]
    assert restored.card["data"]["failed_deletes"] == ["locked.tmp"]
    assert "notes.md" in restored.text
    assert "big.bin" in restored.text
    assert "locked.tmp" in restored.text
    assert restore_calls == [{"hash": "abcdef1234567890", "safe": True}]


@pytest.mark.parametrize(
    ("restored_files", "headline", "restored"),
    [([], "Nothing was restored from checkpoint", False), (["a"], "Restored checkpoint", True)],
)
def test_rollback_headline_is_true_when_everything_was_kept(
    monkeypatch, tmp_path, restored_files, headline, restored,
):
    """Real checkpoint manager: the first line must match what happened."""
    import tools.checkpoint_manager as cm
    from clover_cli import config

    monkeypatch.setattr(cm, "CHECKPOINT_BASE", tmp_path / "store")
    monkeypatch.setattr(config, "load_config", lambda: {"checkpoints": {"enabled": True}})
    work = tmp_path / "work"
    work.mkdir()
    (work / "a").write_text("v1")
    (work / "x").write_text("checkpointed")
    mgr = cm.CheckpointManager(enabled=True)
    assert mgr._take(str(work), "one") is True
    # Now ignored: the safety backup cannot hold it, so it must be kept.
    (work / "x").unlink()
    (work / "x").mkdir()
    (work / "x" / "secret.log").write_text("USER")
    (work / ".gitignore").write_text("*.log\n")
    if restored_files:
        (work / "a").write_text("v2")

    acp_agent, state, _fake, _conn, _db = make_agent()
    state.cwd = str(work)
    out = acp_agent._execute_slash_command("/rollback 1 --all --confirm", state)
    assert out.text.splitlines()[0].startswith(headline)
    assert "Kept unbacked files (not in safety backup): x" in out.text
    assert out.card["data"]["restored"] is restored
    assert (out.card["data"]["restoredId"] is not None) is restored
    assert out.card["data"]["restored_files"] == restored_files
    assert (work / "x" / "secret.log").read_text() == "USER"


@pytest.mark.parametrize("flag", ["", " --all"])
@pytest.mark.parametrize("main_changed", [False, True])
def test_rollback_names_nested_repos_it_does_not_cover(
    monkeypatch, tmp_path, flag, main_changed,
):
    """Real checkpoint manager and repos: an edit inside ``sub`` is not undone."""
    import subprocess

    import tools.checkpoint_manager as cm
    from clover_cli import config

    monkeypatch.setattr(cm, "CHECKPOINT_BASE", tmp_path / "store")
    monkeypatch.setattr(config, "load_config", lambda: {"checkpoints": {"enabled": True}})
    work = tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    (work / "a").write_text("v1")
    (work / "sub" / "f").write_text("v1")
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "c"]):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=work / "sub", check=True, capture_output=True,
        )
    mgr = cm.CheckpointManager(enabled=True)
    assert mgr._take(str(work), "one") is True
    (work / "sub" / "f").write_text("CHARM EDIT")
    if main_changed:
        (work / "a").write_text("v2")
    mgr.record_agent_write(str(work / "a"))

    acp_agent, state, _fake, _conn, _db = make_agent()
    state.cwd = str(work)
    note = "Not restorable (nested git repos, checkpoints do not store them): sub"
    preview = acp_agent._execute_slash_command(f"/rollback 1{flag}", state)
    assert note in preview.text
    assert preview.card["data"]["not_restorable"] == ["sub"]

    out = acp_agent._execute_slash_command(f"/rollback 1{flag} --confirm", state)
    assert note in out.text
    assert "already match" not in out.text
    assert out.text.startswith("Restored" if main_changed else "Nothing was restored")
    assert out.card["data"]["not_restorable"] == ["sub"]
    assert out.card["data"]["restored"] is main_changed
    assert (work / "sub" / "f").read_text() == "CHARM EDIT"
    assert (work / "a").read_text() == "v1"


@pytest.mark.asyncio
async def test_busy_mode_picker_and_queue_behavior():
    acp_agent, state, fake, _conn, _db = make_agent()
    outcome = acp_agent._execute_slash_command("/busy queue", state)
    assert_valid_card(outcome.card, "busy", "picker")
    assert outcome.card["data"]["current"] == "queue"
    assert state.busy_mode == "queue"

    state.is_running = True
    res = await acp_agent.prompt(
        session_id=state.session_id,
        prompt=[TextContentBlock(type="text", text="wait for next turn")],
    )
    assert res.stop_reason == "end_turn"
    assert fake.redirects == []
    assert state.queued_prompts == ["wait for next turn"]


def test_goal_subgoal_heartbeat_loop_cards(monkeypatch):
    class FakeHeartbeatManager:
        _store = {}

        def __init__(self, session_id):
            self.session_id = session_id
            self.state = self._store.get(session_id)

        def set(self, prompt, interval_seconds):
            self.state = SimpleNamespace(
                prompt=prompt, interval_seconds=interval_seconds, status="active",
                created_at=time.time(), last_fired_at=0.0, fire_count=0,
            )
            self._store[self.session_id] = self.state
            return self.state

        def pause(self):
            return self.state

        def resume(self):
            return self.state

        def clear(self):
            return bool(self._store.pop(self.session_id, None))

        def status_line(self):
            return "Heartbeat active" if self.state else "No heartbeat"

    class FakeLoopManager:
        def __init__(self, session_id):
            self.state = SimpleNamespace(
                prompt="check CI", mode="interval", interval_seconds=300.0,
                current_delay=300.0, next_due_at=time.time() + 300,
                status="active", ticks_fired=2, max_ticks=10,
            )

        def status_line(self):
            return "Loop active"

    monkeypatch.setitem(
        sys.modules,
        "clover_cli.heartbeat",
        _fake_mod(
            "clover_cli.heartbeat",
            MIN_INTERVAL_SECONDS=60,
            HeartbeatManager=FakeHeartbeatManager,
            parse_interval=lambda s: 600 if s == "10m" else None,
            format_interval=lambda s: f"{int(s)}s",
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "clover_cli.loops",
        _fake_mod(
            "clover_cli.loops",
            LoopManager=FakeLoopManager,
            format_interval=lambda s: f"{int(s)}s",
            dispatch_loop_command=lambda mgr, args, route=None: {"output": mgr.status_line(), "created": False},
        ),
    )

    acp_agent, state, _fake, _conn, _db = make_agent()

    g = acp_agent._execute_slash_command("/goal ship tests", state)
    assert_valid_card(g.card, "goal", "picker")
    assert g.card["data"]["goal"] == "ship tests"
    assert g.card["data"]["turnsUsed"] == 0
    assert g.follow_up_prompt == "ship tests"
    assert state.session_id in acp_agent._goal_sessions

    sg = acp_agent._execute_slash_command("/subgoal pass pytest", state)
    assert_valid_card(sg.card, "subgoal", "list")
    assert sg.card["data"]["criteria"] == [{"index": 1, "text": "pass pytest"}]

    hb = acp_agent._execute_slash_command("/heartbeat 10m ping", state)
    assert_valid_card(hb.card, "heartbeat", "picker")
    assert hb.card["data"]["prompt"] == "ping"
    assert hb.card["data"]["intervalSeconds"] == 600
    assert hb.card["data"]["nextRunAt"] is not None

    lp = acp_agent._execute_slash_command("/loop status", state)
    assert_valid_card(lp.card, "loop", "picker")
    assert lp.card["data"]["prompt"] == "check CI"
    assert lp.card["data"]["intervalSeconds"] == 300.0
    assert lp.card["data"]["nextRunAt"] is not None


def test_misc_info_and_control_cards(monkeypatch, tmp_path):
    paused_state = {"value": None}
    monkeypatch.setitem(
        sys.modules,
        "agent.estop",
        _fake_mod(
            "agent.estop",
            get_state=lambda: paused_state["value"],
            engage=lambda reason=None: paused_state.__setitem__("value", {"reason": reason}),
            disengage=lambda: paused_state.__setitem__("value", None) is None,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "agent.curator",
        _fake_mod(
            "agent.curator",
            load_state=lambda: {"paused": False, "run_count": 3, "last_run_at": "2026-12-23", "last_run_summary": "ok"},
            is_enabled=lambda: True,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "tools.skill_usage",
        _fake_mod("tools.skill_usage", list_archived_skill_names=lambda: ["old-skill"]),
    )
    monkeypatch.setitem(
        sys.modules,
        "clover_cli.slash_exec",
        _fake_mod(
            "clover_cli.slash_exec",
            CommandContext=lambda **kw: SimpleNamespace(**kw),
            execute_command=lambda name, ctx: SimpleNamespace(
                text=f"{name} output: running",
                data=(
                    {"bundles": [{"slug": "web", "name": "Web", "description": "Web tools", "skills": ["a", "b"]}], "dir": "/b"}
                    if name == "bundles"
                    else {"profile": "default", "home": "~/.clover"}
                ),
            ),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "clover_cli.codex_runtime_switch",
        _fake_mod(
            "clover_cli.codex_runtime_switch",
            parse_args=lambda a: ("codex_app_server" if a == "on" else None, []),
            get_current_runtime=lambda cfg: "auto",
            apply=lambda cfg, val, persist_callback=None: SimpleNamespace(
                new_value=val or "auto",
                message="Codex runtime updated",
                requires_new_session=True,
                codex_binary_ok=True,
                codex_version="1.2.3",
            ),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "clover_cli.config",
        _fake_mod("clover_cli.config", load_config=lambda: {}, save_config=lambda _c: None),
    )
    monkeypatch.setitem(
        sys.modules,
        "agent.insights",
        _fake_mod(
            "agent.insights",
            InsightsEngine=lambda _db: SimpleNamespace(
                generate=lambda days=30, source=None: {
                    "overview": {"sessions": 5},
                    "models": [{"model": "m1", "tokens": 500}],
                    "activity": {"daily": [{"date": "2026-12-23", "tokens": 500}]},
                },
                format_gateway=lambda r: "Insights summary",
            ),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "clover_cli.kanban",
        _fake_mod("clover_cli.kanban", run_slash=lambda _a: "Board: main"),
    )
    _install_fake_mod(
        monkeypatch,
        "clover_cli.kanban_db",
        list_boards=lambda include_archived=False: [{"name": "main"}],
        get_current_board=lambda: "main",
        connect=lambda: SimpleNamespace(close=lambda: None),
        list_tasks=lambda conn, **kw: [SimpleNamespace(id="t1", title="Fix bug", status="todo", assignee=None)],
    )
    _install_fake_mod(
        monkeypatch,
        "clover_cli.suggestions_cmd",
        handle_suggestions_command=lambda args, **kw: "1 suggestion",
    )
    _install_fake_mod(
        monkeypatch,
        "cron.suggestions",
        list_pending=lambda: [{"id": "s1", "name": "Daily brief", "schedule_display": "9am"}],
    )
    _install_fake_mod(
        monkeypatch,
        "clover_cli.blueprint_cmd",
        handle_blueprint_command=lambda args, **kw: SimpleNamespace(text="Blueprints list", agent_seed=None),
    )
    _install_fake_mod(
        monkeypatch,
        "cron.blueprint_catalog",
        CATALOG=[SimpleNamespace(key="morning-brief", title="Morning brief", description="Daily summary", default_schedule="0 8 * * *")],
        blueprint_form_schema=lambda bp: {"fields": [{"name": "time", "description": "Hour", "required": True}]},
    )
    monkeypatch.setitem(
        sys.modules,
        "clover_cli.debug",
        _fake_mod(
            "clover_cli.debug",
            _GATEWAY_PRIVACY_NOTICE="notice",
            _best_effort_sweep_expired_pastes=lambda: None,
            _capture_dump=lambda: "dump",
            _schedule_auto_delete=lambda urls: None,
            collect_debug_report=lambda log_lines=200, dump_text="": "report",
            upload_to_pastebin=lambda r: "https://paste.example/abc",
        ),
    )
    monkeypatch.setattr("clover_constants.get_clover_home", lambda: tmp_path)

    acp_agent, state, _fake, _conn, _db = make_agent(cwd=tmp_path)

    p = acp_agent._execute_slash_command("/pause maintenance", state)
    assert_valid_card(p.card, "pause", "moment")
    assert p.card["data"]["paused"] is True
    assert p.card["data"]["reason"] == "maintenance"

    cur = acp_agent._execute_slash_command("/curator", state)
    assert_valid_card(cur.card, "curator", "list")
    assert cur.card["data"]["archivedSkills"] == ["old-skill"]

    eg = acp_agent._execute_slash_command("/egress", state)
    assert_valid_card(eg.card, "egress", "list")
    assert eg.card["data"]["proxyState"] == "running"

    bun = acp_agent._execute_slash_command("/bundles", state)
    assert_valid_card(bun.card, "bundles", "list")
    assert bun.card["data"]["bundles"][0]["slug"] == "web"

    prof = acp_agent._execute_slash_command("/profile", state)
    assert_valid_card(prof.card, "profile", "plain")
    assert prof.card["data"]["profile"] == "default"

    who = acp_agent._execute_slash_command("/whoami", state)
    assert_valid_card(who.card, "whoami", "plain")
    assert who.card["data"]["accessLevel"] == "owner"

    cr = acp_agent._execute_slash_command("/codex-runtime on", state)
    assert_valid_card(cr.card, "codex-runtime", "picker")
    assert cr.card["data"]["enabled"] is True

    ins = acp_agent._execute_slash_command("/insights 7", state)
    assert_valid_card(ins.card, "insights", "gauge")
    assert ins.card["data"]["days"] == 7
    assert ins.card["data"]["byModel"][0]["model"] == "m1"

    kb = acp_agent._execute_slash_command("/kanban list", state)
    assert_valid_card(kb.card, "kanban", "list")
    assert kb.card["data"]["tasks"][0]["id"] == "t1"

    sug = acp_agent._execute_slash_command("/suggestions", state)
    assert_valid_card(sug.card, "suggestions", "list")
    assert sug.card["data"]["items"][0]["id"] == "s1"

    bp = acp_agent._execute_slash_command("/blueprint", state)
    assert_valid_card(bp.card, "blueprint", "list")
    assert bp.card["data"]["templates"][0]["id"] == "morning-brief"

    dbg = acp_agent._execute_slash_command("/debug", state)
    assert_valid_card(dbg.card, "debug", "plain")
    assert dbg.card["data"]["uploaded"] is True
    assert dbg.card["data"]["links"][0]["url"] == "https://paste.example/abc"

    saved = acp_agent._execute_slash_command("/save json", state)
    assert_valid_card(saved.card, "save", "plain")
    saved_path = saved.card["data"]["attachment"]["path"]
    assert saved_path.endswith(".json")
    assert json.loads(open(saved_path, encoding="utf-8").read())["session_id"] == state.session_id


@pytest.mark.asyncio
async def test_title_updates_db_and_emits_session_info_update():
    acp_agent, state, _fake, conn, db = make_agent()
    res = await acp_agent.prompt(
        session_id=state.session_id,
        prompt=[TextContentBlock(type="text", text="/title My Test Chat")],
    )
    assert res.stop_reason == "end_turn"
    assert db.titles[state.session_id] == "My Test Chat"
    _update, card = _first_card_update(conn)
    assert_valid_card(card, "title", "plain")
    assert card["data"]["title"] == "My Test Chat"
    assert card["data"]["updated"] is True
    assert any(
        getattr(u, "session_update", None) == "session_info_update" and getattr(u, "title", None) == "My Test Chat"
        for _sid, u in conn.updates
    )


def test_model_turn_commands_and_refine_review_council_reload_mcp(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "agent.review_engine",
        _fake_mod(
            "agent.review_engine",
            start_review=lambda agent, snap, args: {"task_id": "rev1"},
            format_dispatch_note=lambda res: "Review started (rev1)",
        ),
    )
    acp_agent, state, fake, _conn, _db = make_agent()
    state.history = [{"role": "user", "content": "check this"}]

    plan = acp_agent._execute_slash_command("/plan build auth", state)
    assert_valid_card(plan.card, "plan", "plain")
    assert plan.follow_up_prompt

    learn = acp_agent._execute_slash_command("/learn deployment", state)
    assert_valid_card(learn.card, "learn", "plain")
    assert learn.follow_up_prompt

    init = acp_agent._execute_slash_command("/init focus on tests", state)
    assert_valid_card(init.card, "init", "plain")
    assert init.follow_up_prompt

    moa = acp_agent._execute_slash_command("/moa compare options", state)
    assert_valid_card(moa.card, "moa", "plain")
    assert moa.follow_up_prompt

    council = acp_agent._execute_slash_command("/council tabs vs spaces", state)
    assert_valid_card(council.card, "council", "plain")

    refine = acp_agent._execute_slash_command("/refine focus on style", state)
    assert_valid_card(refine.card, "refine", "plain")
    assert refine.card["data"]["state"] == "started"
    assert len(fake.spawned_reviews) == 1

    review = acp_agent._execute_slash_command("/review check edge cases", state)
    assert_valid_card(review.card, "review", "plain")
    assert review.card["data"]["state"] == "running"

    rmcp = acp_agent._execute_slash_command("/reload-mcp", state)
    assert_valid_card(rmcp.card, "reload-mcp", "plain")
    assert rmcp.card["data"]["reloaded"] is True


def test_rollback_refuses_while_running_and_defaults_disabled(monkeypatch):
    acp_agent, state, _fake, _conn, _db = make_agent()

    # Refuses while a turn is running.
    state.is_running = True
    busy = acp_agent._execute_slash_command("/rollback 1 --confirm", state)
    assert_valid_card(busy.card, "rollback", "list")
    assert busy.card["data"]["status"] == "error"
    assert busy.card["data"]["busy"] is True
    assert busy.card["data"]["restored"] is False
    assert "running turn" in busy.text.lower()

    # Defaults to disabled when checkpoints config is absent.
    state.is_running = False
    monkeypatch.setitem(
        sys.modules,
        "clover_cli.config",
        _fake_mod("clover_cli.config", load_config=lambda: {}),
    )
    disabled = acp_agent._execute_slash_command("/rollback", state)
    assert_valid_card(disabled.card, "rollback", "list")
    assert disabled.card["data"]["enabled"] is False
    assert disabled.card["data"]["status"] == "error"


def test_rollback_backup_failure_card(monkeypatch):
    cps = [{"hash": "abcdef1234567890", "short_hash": "abcdef12", "timestamp": "2026-12-23T00:00:00Z", "reason": "one", "files_changed": 1}]

    class FailingCP:
        def __init__(self, **_kwargs):
            pass

        def list_checkpoints(self, _cwd):
            return cps

        def restore(self, _cwd, _commit_hash, safe=True):
            return {
                "success": False,
                "backup_failed": True,
                "error": "Pre-rollback backup failed (too many files); restore aborted so no files were overwritten.",
            }

    monkeypatch.setitem(
        sys.modules,
        "clover_cli.config",
        _fake_mod("clover_cli.config", load_config=lambda: {"checkpoints": {"enabled": True}}),
    )
    monkeypatch.setitem(
        sys.modules,
        "tools.checkpoint_manager",
        _fake_mod(
            "tools.checkpoint_manager",
            CheckpointManager=FailingCP,
            format_checkpoint_list=lambda items, cwd: "1 checkpoint",
        ),
    )

    acp_agent, state, _fake, _conn, _db = make_agent()
    res = acp_agent._execute_slash_command("/rollback 1 --confirm", state)
    assert_valid_card(res.card, "rollback", "list")
    assert res.card["data"]["status"] == "error"
    assert res.card["data"]["restored"] is False
    assert res.card["data"]["backupFailed"] is True
    assert "aborted" in res.text.lower()


@pytest.mark.asyncio
async def test_undo_emits_structured_command_card():
    acp_agent, state, _fake, conn, _db = make_agent()

    # Empty history -> noop
    noop = acp_agent._execute_slash_command("/undo", state)
    assert_valid_card(noop.card, "undo", "moment")
    assert noop.card["data"]["status"] == "noop"
    assert noop.card["data"]["undoneCount"] == 0
    assert noop.card["data"]["undoneTurns"] == 0

    # Invalid count -> error
    bad = acp_agent._execute_slash_command("/undo nope", state)
    assert_valid_card(bad.card, "undo", "moment")
    assert bad.card["data"]["status"] == "error"
    assert bad.card["data"]["undoneCount"] == 0

    # Real exchange containing the word "error" -> status must be "done", count 1
    state.history = [
        {"role": "user", "content": "fix this error"},
        {"role": "assistant", "content": "ok"},
    ]
    await acp_agent.prompt(
        session_id=state.session_id,
        prompt=[TextContentBlock(type="text", text="/undo")],
    )
    update = conn.updates[-2][1]
    card = update.field_meta["clover"]["commandCard"]
    assert_valid_card(card, "undo", "moment")
    assert card["data"]["status"] == "done"
    assert card["data"]["undoneCount"] == 1
    assert card["data"]["undoneTurns"] == 1
    assert card["data"]["removedMessages"] == 2
    assert state.history == []

    # Running turn -> error with busy flag
    state.history = [{"role": "user", "content": "hello"}]
    state.is_running = True
    busy = acp_agent._execute_slash_command("/undo", state)
    assert_valid_card(busy.card, "undo", "moment")
    assert busy.card["data"]["status"] == "error"
    assert busy.card["data"]["busy"] is True
    assert busy.card["data"]["undoneCount"] == 0
    assert len(state.history) == 1


@pytest.mark.asyncio
async def test_non_acp_sessions_filtered_and_rejected_with_request_error(tmp_path):
    import acp
    from acp_adapter.server import CloverACPAgent
    from acp_adapter.session import SessionManager
    from clover_state import SessionDB

    db = SessionDB(tmp_path / "state.db")

    def _mk(**kwargs):
        a = FakeAgent()
        a.session_id = kwargs.get("session_id")
        return a

    sm = SessionManager(agent_factory=lambda **k: _mk(**k), db=db)
    srv = CloverACPAgent(session_manager=sm)

    db.create_session("tg1", "telegram")
    db.append_message("tg1", "user", "hello from telegram")

    acp_state = sm.create_session(cwd=str(tmp_path))
    acp_state.history.append({"role": "user", "content": "hello from acp"})
    sm.save_session(acp_state.session_id)

    listed = await srv.list_sessions()
    ids = [s.session_id for s in listed.sessions]
    assert acp_state.session_id in ids
    assert "tg1" not in ids

    with pytest.raises(acp.RequestError) as exc_load:
        await srv.load_session(cwd=str(tmp_path), session_id="tg1")
    assert exc_load.value.code == -32002

    with pytest.raises(acp.RequestError) as exc_resume:
        await srv.resume_session(cwd=str(tmp_path), session_id="tg1")
    assert exc_resume.value.code == -32002

    with pytest.raises(acp.RequestError) as exc_missing:
        await srv.load_session(cwd=str(tmp_path), session_id="does-not-exist")
    assert exc_missing.value.code == -32002

    with pytest.raises(acp.RequestError) as exc_missing_resume:
        await srv.resume_session(cwd=str(tmp_path), session_id="does-not-exist")
    assert exc_missing_resume.value.code == -32002


def test_rollback_all_digit_id_and_empty_ledger_confirm_text(monkeypatch):
    cps = [
        {"hash": "1111abcd" + "0" * 32, "short_hash": "1111abcd", "timestamp": "2026-12-23T00:01:00Z", "reason": "first", "files_changed": 1},
        {"hash": "98484625" + "a" * 32, "short_hash": "98484625", "timestamp": "2026-12-23T00:00:00Z", "reason": "digit-id", "files_changed": 1},
    ]
    restored_hashes = []

    class FakeCP:
        def __init__(self, **_kwargs):
            pass

        def list_checkpoints(self, _cwd):
            return cps

        def safe_restore_plan(self, _cwd, _commit_hash):
            return {"success": True, "restore": [], "skipped": [], "ledger_empty": True}

        def restore(self, _cwd, commit_hash, safe=True):
            restored_hashes.append((commit_hash, safe))
            return {"success": True, "restored_to": commit_hash[:8]}

    _install_fake_mod(
        monkeypatch,
        "clover_cli.config",
        load_config=lambda: {"checkpoints": {"enabled": True}},
    )
    _install_fake_mod(
        monkeypatch,
        "tools.checkpoint_manager",
        CheckpointManager=FakeCP,
        format_checkpoint_list=lambda items, cwd: "2 checkpoints",
    )

    acp_agent, state, _fake, _conn, _db = make_agent()

    # Empty ledger confirm must NOT promise safe restore preserving user edits.
    confirm = acp_agent._execute_slash_command("/rollback 98484625", state)
    assert_valid_card(confirm.card, "rollback", "list")
    assert confirm.card["data"]["status"] == "confirm"
    assert confirm.card["data"]["targetId"] == "98484625"
    assert confirm.card["data"]["ledgerEmpty"] is True
    assert "preserves user-edited files" not in confirm.text.lower()
    assert "full restore" in confirm.text.lower()
    assert "no agent-edit ledger" in confirm.text.lower()

    # 8-char all-digit checkpoint ID must resolve as hash, not list index #98484625.
    done = acp_agent._execute_slash_command("/rollback 98484625 --confirm", state)
    assert_valid_card(done.card, "rollback", "list")
    assert done.card["data"]["status"] == "done"
    assert done.card["data"]["restoredId"] == "98484625"
    assert restored_hashes == [(cps[1]["hash"], True)]

    # Single-digit "1" still selects list index 0 even when hash starts with "1".
    idx_confirm = acp_agent._execute_slash_command("/rollback 1", state)
    assert idx_confirm.card["data"]["targetId"] == "1111abcd"


def test_rollback_refuses_when_other_session_running_in_same_cwd(monkeypatch, tmp_path):
    cps = [{"hash": "abcdef1234567890", "short_hash": "abcdef12", "timestamp": "2026-12-23T00:00:00Z", "reason": "one", "files_changed": 1}]

    class FakeCP:
        def __init__(self, **_kwargs):
            pass

        def list_checkpoints(self, _cwd):
            return cps

        def restore(self, _cwd, commit_hash, safe=True):
            return {"success": True, "restored_to": commit_hash[:8]}

    _install_fake_mod(
        monkeypatch,
        "clover_cli.config",
        load_config=lambda: {"checkpoints": {"enabled": True}},
    )
    _install_fake_mod(
        monkeypatch,
        "tools.checkpoint_manager",
        CheckpointManager=FakeCP,
        format_checkpoint_list=lambda items, cwd: "1 checkpoint",
    )

    proj = tmp_path / "proj"
    other = tmp_path / "other"
    proj.mkdir()
    other.mkdir()

    acp_agent, sess_a, _fake, _conn, _db = make_agent()
    sess_a.cwd = str(proj)
    sess_a.is_running = True

    sess_b = acp_agent.session_manager.create_session(cwd=str(proj))
    sess_c = acp_agent.session_manager.create_session(cwd=str(other))

    blocked = acp_agent._execute_slash_command("/rollback 1 --confirm", sess_b)
    assert_valid_card(blocked.card, "rollback", "list")
    assert blocked.card["data"]["status"] == "error"
    assert blocked.card["data"]["busy"] is True

    allowed = acp_agent._execute_slash_command("/rollback 1 --confirm", sess_c)
    assert allowed.card["data"]["status"] == "done"


def test_undo_returns_error_card_when_db_save_fails(tmp_path):
    from acp_adapter.server import CloverACPAgent
    from acp_adapter.session import SessionManager
    from clover_state import SessionDB

    db = SessionDB(tmp_path / "state.db")
    sm = SessionManager(agent_factory=lambda **_k: FakeAgent(), db=db)
    acp_agent = CloverACPAgent(session_manager=sm)
    state = sm.create_session(cwd=str(tmp_path))
    state.history[:] = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a"},
    ]
    db.replace_messages(state.session_id, state.history)

    orig = db.replace_messages

    def fail_save(*_a, **_kw):
        raise RuntimeError("database is locked")

    db.replace_messages = fail_save
    try:
        outcome = acp_agent._execute_slash_command("/undo", state)
    finally:
        db.replace_messages = orig

    assert_valid_card(outcome.card, "undo", "moment")
    assert outcome.card["data"]["status"] == "error"
    assert outcome.card["data"]["undoneCount"] == 0
    assert "database is locked" in outcome.text
    assert [m["content"] for m in state.history] == ["q", "a"]
    assert [m["content"] for m in db.get_messages_as_conversation(state.session_id)] == ["q", "a"]


@pytest.mark.asyncio
async def test_load_session_returns_internal_error_when_agent_fails_to_start(tmp_path):
    import acp
    from acp_adapter.server import CloverACPAgent
    from acp_adapter.session import SessionManager
    from clover_state import SessionDB

    db = SessionDB(tmp_path / "state.db")
    should_fail = {"on": False}

    def _mk(**kwargs):
        if should_fail["on"]:
            raise RuntimeError("no credentials")
        a = FakeAgent()
        a.session_id = kwargs.get("session_id")
        return a

    sm = SessionManager(agent_factory=lambda **k: _mk(**k), db=db)
    srv = CloverACPAgent(session_manager=sm)

    acp_state = sm.create_session(cwd=str(tmp_path))
    acp_state.history.append({"role": "user", "content": "hello"})
    sm.save_session(acp_state.session_id)
    sid = acp_state.session_id

    sm._sessions.pop(sid, None)
    should_fail["on"] = True

    with pytest.raises(acp.RequestError) as exc_load:
        await srv.load_session(cwd=str(tmp_path), session_id=sid)
    assert exc_load.value.code == -32603
    assert "failed to start agent" in str(exc_load.value).lower()
    assert "no credentials" in str(exc_load.value)
    assert "resource not found" not in str(exc_load.value).lower()

    with pytest.raises(acp.RequestError) as exc_resume:
        await srv.resume_session(cwd=str(tmp_path), session_id=sid)
    assert exc_resume.value.code == -32603
    assert "failed to start agent" in str(exc_resume.value).lower()


def test_rollback_blocked_when_other_session_running_in_parent_or_child_cwd(monkeypatch, tmp_path):
    """Regression for N4: running turns in parent or child folders must block /rollback."""
    class FakeCP:
        def __init__(self, **_kwargs):
            pass

        def list_checkpoints(self, _cwd):
            return [
                {
                    "hash": "abcdef1234567890",
                    "short_hash": "abcdef12",
                    "timestamp": "2026-12-23 12:00",
                    "reason": "snap",
                    "files_changed": 1,
                }
            ]

        def restore(self, _cwd, _h, safe=True):
            return {"success": True, "restored_to": "abcdef12"}

    _install_fake_mod(
        monkeypatch,
        "clover_cli.config",
        load_config=lambda: {"checkpoints": {"enabled": True}},
        DEFAULT_CONFIG={"checkpoints": {"enabled": False}},
    )
    _install_fake_mod(
        monkeypatch,
        "tools.checkpoint_manager",
        CheckpointManager=FakeCP,
        format_checkpoint_list=lambda items, cwd: "1 checkpoint",
    )

    parent = tmp_path / "proj"
    child = parent / "sub"
    sibling = tmp_path / "proj2"
    child.mkdir(parents=True)
    sibling.mkdir()

    acp_agent, sess_parent, _fake, _conn, _db = make_agent()
    sess_parent.cwd = str(parent)
    sess_child = acp_agent.session_manager.create_session(cwd=str(child))
    sess_sibling = acp_agent.session_manager.create_session(cwd=str(sibling))

    # Child running blocks parent.
    sess_child.is_running = True
    blocked_parent = acp_agent._execute_slash_command("/rollback 1 --confirm", sess_parent)
    assert blocked_parent.card["data"]["status"] == "error"
    assert blocked_parent.card["data"]["busy"] is True
    # Sibling with shared string prefix ("proj" vs "proj2") is NOT blocked.
    allowed_sibling = acp_agent._execute_slash_command("/rollback 1 --confirm", sess_sibling)
    assert allowed_sibling.card["data"]["status"] == "done"
    sess_child.is_running = False

    # Parent running blocks child.
    sess_parent.is_running = True
    blocked_child = acp_agent._execute_slash_command("/rollback 1 --confirm", sess_child)
    assert blocked_child.card["data"]["status"] == "error"
    assert blocked_child.card["data"]["busy"] is True


@pytest.mark.asyncio
async def test_retry_reports_db_save_error_instead_of_no_previous(tmp_path):
    """Regression for N8: /retry must surface DB save errors cleanly."""
    from acp_adapter.server import CloverACPAgent
    from acp_adapter.session import SessionManager
    from clover_state import SessionDB

    db = SessionDB(tmp_path / "state.db")
    sm = SessionManager(agent_factory=lambda **_k: FakeAgent(), db=db)
    acp_agent = CloverACPAgent(session_manager=sm)
    conn = CaptureConn()
    acp_agent.on_connect(conn)
    state = sm.create_session(cwd=str(tmp_path))
    state.history[:] = [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
    ]
    db.replace_messages(state.session_id, state.history)

    orig = db.replace_messages

    def fail_save(*_a, **_kw):
        raise RuntimeError("database is locked")

    db.replace_messages = fail_save
    try:
        res = await acp_agent.prompt(
            session_id=state.session_id,
            prompt=[TextContentBlock(type="text", text="/retry")],
        )
    finally:
        db.replace_messages = orig

    assert res.stop_reason == "end_turn"
    sent_texts = [
        getattr(getattr(u, "content", None), "text", "")
        for _sid, u in conn.updates
    ]
    joined = "\n".join(sent_texts)
    assert "database is locked" in joined
    assert "no previous" not in joined.lower()
    assert [m["content"] for m in state.history] == ["first question", "first answer"]


def test_undo_card_includes_undone_user_texts_in_chronological_order(tmp_path):
    from acp_adapter.server import CloverACPAgent
    from acp_adapter.session import SessionManager
    from clover_state import SessionDB

    db = SessionDB(tmp_path / "state.db")
    sm = SessionManager(agent_factory=lambda **_k: FakeAgent(), db=db)
    acp_agent = CloverACPAgent(session_manager=sm)
    state = sm.create_session(cwd=str(tmp_path))
    state.history[:] = [
        {"role": "user", "content": "turn one"},
        {"role": "assistant", "content": "reply one"},
        {"role": "user", "content": "turn two"},
        {"role": "assistant", "content": "reply two"},
        {"role": "user", "content": [{"type": "text", "text": "turn three"}]},
        {"role": "assistant", "content": "reply three"},
    ]
    db.replace_messages(state.session_id, state.history)

    out2 = acp_agent._execute_slash_command("/undo 2", state)
    assert_valid_card(out2.card, "undo", "moment")
    assert out2.card["data"]["status"] == "done"
    assert out2.card["data"]["undoneUserTexts"] == ["turn two", "turn three"]

    out1 = acp_agent._execute_slash_command("/undo", state)
    assert out1.card["data"]["status"] == "done"
    assert out1.card["data"]["undoneUserTexts"] == ["turn one"]

    noop = acp_agent._execute_slash_command("/undo", state)
    assert noop.card["data"]["status"] == "noop"
    assert "undoneUserTexts" not in noop.card["data"]


def test_undo_reports_what_the_user_typed_not_the_expanded_prompt(tmp_path):
    """A client matches chat bubbles by this text; retry still needs the prompt."""
    import asyncio

    from acp.schema import TextContentBlock

    from acp_adapter.server import CloverACPAgent
    from acp_adapter.session import SessionManager
    from clover_state import SessionDB

    db = SessionDB(tmp_path / "state.db")
    sm = SessionManager(agent_factory=lambda **_k: FakeAgent(), db=db)
    acp_agent = CloverACPAgent(session_manager=sm)
    state = sm.create_session(cwd=str(tmp_path))
    asyncio.run(acp_agent.prompt(
        prompt=[TextContentBlock(type="text", text="/learn how I deploy")],
        session_id=state.session_id,
    ))
    assert state.history[0]["role"] == "user"
    assert state.history[0]["content"].startswith("[/learn]")

    out = acp_agent._execute_slash_command("/undo", state)
    assert out.card["data"]["undoneUserTexts"] == ["/learn how I deploy"]


def test_rollback_same_checkpoint_twice_with_full_history(tmp_path, monkeypatch):
    import tools.checkpoint_manager as cm
    from acp_adapter import extra_commands
    from acp_adapter.server import CloverACPAgent
    from acp_adapter.session import SessionManager
    from clover_state import SessionDB

    monkeypatch.setattr(cm, "CHECKPOINT_BASE", tmp_path / "checkpoints")
    monkeypatch.setattr(extra_commands, "_load_checkpoint_settings", lambda: {
        "enabled": True, "max_snapshots": 3, "max_total_size_mb": 500, "max_file_size_mb": 10,
    })
    project = tmp_path / "project"
    project.mkdir()
    mgr = cm.CheckpointManager(enabled=True, max_snapshots=3)
    for i in range(3):
        (project / "a.txt").write_text(f"v{i}")
        assert mgr._take(str(project), f"s{i}")
    oldest = mgr.list_checkpoints(str(project))[-1]["short_hash"]
    sm = SessionManager(agent_factory=lambda **_k: FakeAgent(), db=SessionDB(tmp_path / "state.db"))
    acp_agent = CloverACPAgent(session_manager=sm)
    state = sm.create_session(cwd=str(project))
    for text in ("first", "second"):
        (project / "a.txt").write_text(text)
        out = acp_agent._execute_slash_command(f"/rollback {oldest} --all --confirm", state)
        assert out.card["data"]["status"] == "done", out.text
        assert (project / "a.txt").read_text() == "v0"
