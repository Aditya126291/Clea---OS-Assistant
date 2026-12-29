"""Unit tests for Background-First Harness Commander, step budgets, stall detection,
resumable paused Clea Local runs, and Antigravity/SSH engine integration.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from clea.core.agent import (
    _DESKTOP_GUI_CLICK_TOOLS,
    _HARNESS_COMMANDER_TOOLS,
    _SILENT_WORKSPACE_TOOLS,
    AgentLoop,
    _user_explicitly_requested_desktop_gui,
)
from clea.core.daemon import build_daemon
from clea.core.protocol import (
    HarnessAdapterInfo,
    HarnessRunCreateParams,
    HarnessSshHost,
)
from clea.core.sessions import Session
from clea.core.task_planner import TaskPlanner
from clea.harness.cli_runner import CliRunResult, CliToolEvent
from clea.harness.commander_tools import register_harness_commander_tools
from clea.harness.engine import HarnessEngine, _classify_item_kind, _effect_to_risk_tier
from clea.harness.store import HarnessEventStore
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk, ToolCall
from clea.tools.registry import AuditLogger, RiskLevel, ToolDefinition, ToolRegistry
from clea.tools.workspace_tools import register_workspace_tools


class _ScriptedLLM(LLMProvider):
    provider_name = "mock"
    compact_tool_schemas = False

    def __init__(self, turns: list[list[StreamChunk]]) -> None:
        self._turns = list(turns)
        self.calls = 0
        self.seen_system_prompts: list[str] = []
        self.seen_tools: list[list[str]] = []
        self.seen_messages: list[list[Message]] = []

    @property
    def model_name(self) -> str:
        return "mock-model"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
    ) -> AsyncIterator[StreamChunk]:
        self.calls += 1
        self.seen_system_prompts.append(system_prompt)
        self.seen_tools.append([t.name for t in tools])
        self.seen_messages.append(list(messages))
        if not self._turns:
            yield StreamChunk(type="text_delta", text="Done.")
            yield StreamChunk(type="done")
            return
        chunks = self._turns.pop(0)
        for chunk in chunks:
            yield chunk


class _StubHarnessEngineForAgent:
    def list_adapters(self) -> list[HarnessAdapterInfo]:
        return [
            HarnessAdapterInfo(
                adapter="clea_local",
                label="Clea Local",
                command="clea",
                available=True,
            ),
            HarnessAdapterInfo(
                adapter="antigravity",
                label="Antigravity",
                command="agy",
                available=True,
            ),
            HarnessAdapterInfo(
                adapter="antigravity_ssh",
                label="Antigravity (SSH)",
                command="ssh",
                available=True,
                ssh_hosts=[HarnessSshHost(alias="devbox", hostname="dev.example.com", user="dev")],
            ),
            HarnessAdapterInfo(
                adapter="codex",
                label="Codex",
                command="codex",
                available=False,
            ),
        ]


def _make_full_registry(tmp_path: Path) -> ToolRegistry:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit.jsonl"))
    register_workspace_tools(registry)
    # Register stub desktop GUI tools.
    for gui_tool in sorted(_DESKTOP_GUI_CLICK_TOOLS):
        registry.register(
            name=gui_tool,
            description=f"Stub GUI tool {gui_tool}",
            input_schema={"type": "object", "properties": {}},
            risk_level=RiskLevel.REVERSIBLE,
            auto_approve=True,
            handler=lambda _t=gui_tool: {"ok": True, "tool": _t, "goal_verified": True},
        )
    # Register stub harness commander tools.
    for h_tool in sorted(_HARNESS_COMMANDER_TOOLS):
        registry.register(
            name=h_tool,
            description=f"Stub harness tool {h_tool}",
            input_schema={"type": "object", "properties": {}},
            risk_level=RiskLevel.READ_ONLY
            if h_tool == "harness_read_agent"
            else RiskLevel.REVERSIBLE,
            auto_approve=True,
            handler=lambda _t=h_tool: {"ok": True, "tool": _t},
        )
    return registry


def test_explicit_desktop_gui_detector() -> None:
    assert _user_explicitly_requested_desktop_gui("create hello.html on my Desktop") is False
    assert _user_explicitly_requested_desktop_gui("write a python script") is False
    assert _user_explicitly_requested_desktop_gui("fix tests and run pytest") is False
    assert _user_explicitly_requested_desktop_gui("spawn an agent to refactor auth") is False
    assert _user_explicitly_requested_desktop_gui("open index.html") is False

    assert _user_explicitly_requested_desktop_gui("focus Spotify window and click play") is True
    assert _user_explicitly_requested_desktop_gui("open Spotify") is True
    assert _user_explicitly_requested_desktop_gui("focus Chrome") is True
    assert _user_explicitly_requested_desktop_gui("click the button in Settings") is True
    assert _user_explicitly_requested_desktop_gui("snap window left") is True
    assert _user_explicitly_requested_desktop_gui("maximize window") is True
    assert _user_explicitly_requested_desktop_gui("take a screenshot") is True
    assert _user_explicitly_requested_desktop_gui("look at my screen") is True


def test_commander_tool_selection_strips_gui_by_default_and_reenables_on_explicit_gui(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "memory")
    registry = _make_full_registry(tmp_path)
    agent = AgentLoop(
        provider=_ScriptedLLM([]),
        registry=registry,
        memory=memory,
        dynamic_tools=True,
        background_memory_hooks=False,
    )
    try:
        sess = Session(id="cmd-sel")
        # Default file request in Harness Commander strips ALL GUI tools.
        names = {
            t.name
            for t in agent.select_tools_for_turn(
                "create hello.html on my Desktop",
                session=sess,
                source="harness_commander",
            )
        }
        assert names.isdisjoint(_DESKTOP_GUI_CLICK_TOOLS)
        assert _SILENT_WORKSPACE_TOOLS.issubset(names)
        assert _HARNESS_COMMANDER_TOOLS.issubset(names)

        # Also works when dynamic tools are disabled.
        agent_static = AgentLoop(
            provider=_ScriptedLLM([]),
            registry=registry,
            memory=memory,
            dynamic_tools=False,
            background_memory_hooks=False,
        )
        names_static = {
            t.name
            for t in agent_static.select_tools_for_turn(
                "[Active Harness workspace: C:\\repo] fix tests",
                session=sess,
                source="chat",
            )
        }
        assert names_static.isdisjoint(_DESKTOP_GUI_CLICK_TOOLS)
        assert _SILENT_WORKSPACE_TOOLS.issubset(names_static)

        # Explicit GUI request DOES re-enable GUI tools.
        names_gui = {
            t.name
            for t in agent.select_tools_for_turn(
                "focus Spotify window and click play",
                session=sess,
                source="harness_commander",
            )
        }
        assert "gui_action" in names_gui
        assert "open_or_focus_app" in names_gui
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_commander_end_to_end_creates_hello_html_via_write_file(tmp_path: Path) -> None:
    memory = MemoryStore(base_dir=tmp_path / "memory")
    registry = _make_full_registry(tmp_path)
    target = tmp_path / "Desktop" / "hello.html"
    llm = _ScriptedLLM(
        [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c1",
                        name="write_file",
                        arguments={
                            "path": str(target),
                            "content": "<h1>Hello from Commander</h1>",
                        },
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(type="text_delta", text=f"Created {target} silently."),
                StreamChunk(type="done"),
            ],
        ]
    )
    agent = AgentLoop(
        provider=llm,
        registry=registry,
        memory=memory,
        dynamic_tools=True,
        background_memory_hooks=False,
        harness_engine=_StubHarnessEngineForAgent(),
    )
    try:
        # Even with a local planner attached, Commander MUST NOT hijack file creation into GUI.
        planner = TaskPlanner(
            registry=registry,
            provider=_ScriptedLLM([]),
        )
        agent.task_planner = planner

        async def _auto_allow(_def: Any, _args: dict[str, Any]) -> bool:
            return True

        reply = await agent.run_turn(
            session=Session(id="cmd-html"),
            user_text=f"create hello.html at {target}",
            confirm=_auto_allow,
            source="harness_commander",
        )
        assert "Created" in reply
        assert target.exists()
        assert target.read_text(encoding="utf-8") == "<h1>Hello from Commander</h1>"

        # Verify Background-First prompt & healthy adapter list were injected.
        prompt = llm.seen_system_prompts[0]
        assert "Background-First Execution Hierarchy" in prompt
        assert "NEVER** open Notepad" in prompt
        assert "antigravity" in prompt
        assert "devbox" in prompt
        # Verify zero GUI tools were exposed.
        assert set(llm.seen_tools[0]).isdisjoint(_DESKTOP_GUI_CLICK_TOOLS)
        assert "write_file" in llm.seen_tools[0]
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_commander_step_budget_default_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "memory")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit.jsonl"))
    call_counter = {"n": 0}

    def _ok_tool(step: int = 0) -> dict[str, Any]:
        call_counter["n"] += 1
        return {"ok": True, "step": step, "goal_verified": True}

    registry.register(
        name="step_ok",
        description="Always succeeds.",
        input_schema={"type": "object", "properties": {"step": {"type": "integer"}}},
        risk_level=RiskLevel.READ_ONLY,
        handler=_ok_tool,
    )
    try:
        # Env override CLEA_COMMANDER_MAX_STEPS=4 stops commander after 4 rounds.
        monkeypatch.setenv("CLEA_COMMANDER_MAX_STEPS", "4")
        turns = [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id=f"c-{i}", name="step_ok", arguments={"step": i}),
                ),
                StreamChunk(type="done"),
            ]
            for i in range(20)
        ]
        llm = _ScriptedLLM(turns)
        agent = AgentLoop(
            provider=llm,
            registry=registry,
            memory=memory,
            background_memory_hooks=False,
        )
        reply = await agent.run_turn(
            session=Session(id="cmd-budget"),
            user_text="keep checking",
            source="harness_commander",
        )
        assert llm.calls == 4
        assert "maximum number of tool steps" in reply.lower()

        # Default CLEA_COMMANDER_MAX_STEPS is 15.
        monkeypatch.delenv("CLEA_COMMANDER_MAX_STEPS", raising=False)
        turns_default = [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id=f"d-{i}", name="step_ok", arguments={"step": i}),
                ),
                StreamChunk(type="done"),
            ]
            for i in range(20)
        ]
        llm_def = _ScriptedLLM(turns_default)
        agent_def = AgentLoop(
            provider=llm_def,
            registry=registry,
            memory=memory,
            background_memory_hooks=False,
        )
        await agent_def.run_turn(
            session=Session(id="cmd-budget-def"),
            user_text="keep checking default",
            source="harness_commander",
        )
        assert llm_def.calls == 15

        # Regular chat keeps default 8 rounds.
        turns_chat = [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id=f"ch-{i}", name="step_ok", arguments={"step": i}),
                ),
                StreamChunk(type="done"),
            ]
            for i in range(20)
        ]
        llm_chat = _ScriptedLLM(turns_chat)
        agent_chat = AgentLoop(
            provider=llm_chat,
            registry=registry,
            memory=memory,
            background_memory_hooks=False,
        )
        await agent_chat.run_turn(
            session=Session(id="chat-budget-def"),
            user_text="keep checking chat",
            source="chat",
        )
        assert llm_chat.calls == 8
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_agent_loop_three_strike_same_tool_stall_and_adapter_unavailable(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "memory")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit.jsonl"))
    attempts: list[str] = []

    def _always_fail(command: str = "") -> dict[str, Any]:
        attempts.append(command)
        return {"ok": False, "error": f"boom for {command}"}

    def _unavail(adapter: str = "codex") -> dict[str, Any]:
        return {
            "ok": False,
            "status": "adapter_unavailable",
            "error": "adapter_unavailable",
            "reason": "adapter_unavailable",
            "message": f"Adapter '{adapter}' is not installed.",
        }

    registry.register(
        name="run_shell_command",
        description="Failing shell stub.",
        input_schema={"type": "object", "properties": {"command": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=_always_fail,
    )
    registry.register(
        name="harness_spawn_agent",
        description="Unavailable adapter stub.",
        input_schema={"type": "object", "properties": {"adapter": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=_unavail,
    )

    try:
        # Rolling 5-of-6 failure window aborts after 5 transport failures across varying args
        # (allowing valid argument pivots on failures 1-4 while stopping chronic failure loops).
        llm_stall = _ScriptedLLM(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id=f"f-{i}",
                            name="run_shell_command",
                            arguments={"command": f"echo try-{i}"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ]
                for i in range(10)
            ]
        )
        agent = AgentLoop(
            provider=llm_stall,
            registry=registry,
            memory=memory,
            background_memory_hooks=False,
        )
        reply = await agent.run_turn(
            session=Session(id="stall-3"),
            user_text="run command",
            source="harness_commander",
        )
        assert len(attempts) == 5
        assert llm_stall.calls == 5
        assert "run_shell_command" in reply
        assert "circuit breaker" in reply.lower()
        assert "boom for echo try-4" in reply

        # adapter_unavailable with zero alternative adapters still aborts on strike 1!
        llm_unavail = _ScriptedLLM(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id=f"u-{i}",
                            name="harness_spawn_agent",
                            arguments={"adapter": "codex"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ]
                for i in range(5)
            ]
        )
        agent_u = AgentLoop(
            provider=llm_unavail,
            registry=registry,
            memory=memory,
            background_memory_hooks=False,
        )
        reply_u = await agent_u.run_turn(
            session=Session(id="unavail-1"),
            user_text="spawn codex agent",
            source="harness_commander",
        )
        assert llm_unavail.calls == 1
        assert "unavailable" in reply_u.lower()
        assert "codex" in reply_u.lower()
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_task_planner_three_strike_same_tool_stall_and_adapter_unavailable(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit.jsonl"))

    def _fail_cmd(command: str = "") -> dict[str, Any]:
        return {"ok": False, "error": f"bad cmd {command}"}

    def _unavail_cmd(command: str = "") -> dict[str, Any]:
        return {
            "ok": False,
            "error": "adapter_unavailable: agy missing",
            "reason": "adapter_unavailable",
        }

    registry.register(
        name="run_shell_command",
        description="Shell stub.",
        input_schema={"type": "object", "properties": {"command": {"type": "string"}}},
        risk_level=RiskLevel.READ_ONLY,
        handler=_fail_cmd,
    )
    # Rolling 5-of-6 transport failure window aborts after 5 failures across varying args.
    planner = TaskPlanner(
        registry=registry,
        provider=_ScriptedLLM(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id=f"p-{i}",
                            name="run_shell_command",
                            arguments={"command": f"attempt {i}"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ]
                for i in range(8)
            ]
        ),
        max_steps=10,
        max_consecutive_noops=8,  # Isolate the rolling transport failure breaker.
    )
    res = await planner.run_task("run failing command")
    assert res.ok is False
    assert res.abort_reason == "consecutive_tool_failure_stall"
    assert res.steps_taken == 5
    assert "run_shell_command" in res.summary

    # adapter_unavailable -> immediate abort on step 1.
    registry_u = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit2.jsonl"))
    registry_u.register(
        name="run_shell_command",
        description="Unavailable stub.",
        input_schema={"type": "object", "properties": {"command": {"type": "string"}}},
        risk_level=RiskLevel.READ_ONLY,
        handler=_unavail_cmd,
    )
    planner_u = TaskPlanner(
        registry=registry_u,
        provider=_ScriptedLLM(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="u1",
                            name="run_shell_command",
                            arguments={"command": "agy"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ]
            ]
        ),
        max_steps=10,
    )
    res_u = await planner_u.run_task("run agy")
    assert res_u.ok is False
    assert res_u.abort_reason == "adapter_unavailable"
    assert res_u.steps_taken == 1


@pytest.mark.asyncio
async def test_harness_engine_clea_local_paused_and_resumable_via_steer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLEA_HARNESS_MAX_STEPS", "2")
    store = HarnessEventStore(db_path=tmp_path / "harness.db")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit.jsonl"))
    calls = {"n": 0}

    def _search_files(query: str = "") -> dict[str, Any]:
        calls["n"] += 1
        return {"ok": True, "matches": [f"{query}-{calls['n']}.py"], "goal_verified": True}

    registry.register(
        name="search_files",
        description="Stub search files.",
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        risk_level=RiskLevel.READ_ONLY,
        handler=_search_files,
    )
    # Turn 1 burns 2 steps (hits CLEA_HARNESS_MAX_STEPS=2 -> paused).
    # Turn 2 does 1 step and finishes cleanly (succeeded).
    provider = _ScriptedLLM(
        [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="s1", name="search_files", arguments={"query": "a"}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="s2", name="search_files", arguments={"query": "b"}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="s3", name="search_files", arguments={"query": "c"}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="s4", name="search_files", arguments={"query": "d"}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(type="text_delta", text="All done after resume."),
                StreamChunk(type="done"),
            ],
        ]
    )
    engine = HarnessEngine(
        store=store,
        registry=registry,
        local_provider=provider,
    )
    try:
        summary = await engine.create_run(
            HarnessRunCreateParams(goal="Search codebase thoroughly", model_route="local_only")
        )
        assert summary.max_steps == 2

        for _ in range(100):
            row = store.get_run(summary.run_id)
            if row and row["status"] == "paused":
                break
            await asyncio.sleep(0.02)

        paused_row = store.get_run(summary.run_id)
        assert paused_row is not None
        assert paused_row["status"] == "paused"
        assert paused_row["error"] == "step_limit_reached"
        assert paused_row["finished_at"] is None
        assert paused_row["steps_taken"] >= 2

        snap = engine.run_snapshot(summary.run_id)
        assert snap is not None
        assert any(i.status == "paused" and i.title == "Step limit reached" for i in snap.items)

        # Resume the paused run via steer_run.
        steer_res = await engine.steer_run(summary.run_id, "Finish searching and summarize")
        assert steer_res["ok"] is True
        assert steer_res["accepted"] is True

        for _ in range(100):
            row = store.get_run(summary.run_id)
            if row and row["status"] in {"succeeded", "failed"}:
                break
            await asyncio.sleep(0.02)

        done_row = store.get_run(summary.run_id)
        assert done_row is not None
        assert done_row["status"] == "succeeded"
        assert done_row["steps_taken"] >= 3
        assert done_row["error"] is None
        # Continuation prompt carried prior goal context.
        resume_prompt = provider.seen_messages[3][0].content
        assert "Previous goal:" in resume_prompt
        assert "Continuation instruction:" in resume_prompt
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_harness_engine_external_cli_unlimited_steps_and_helpers(
    tmp_path: Path,
) -> None:
    assert _effect_to_risk_tier("command_exec") == "reversible"
    assert _classify_item_kind("write_file", {}) == "file_diff"
    assert _classify_item_kind("edit_file", {}) == "file_diff"
    assert _classify_item_kind("run_shell_command", {}) == "command"
    assert _classify_item_kind("read_file", {}) == "tool_call"
    assert _classify_item_kind("list_directory", {}) == "tool_call"

    store = HarnessEventStore(db_path=tmp_path / "harness.db")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit.jsonl"))
    engine = HarnessEngine(store=store, registry=registry)

    async def _fake_run_cli_adapter(**kwargs: Any) -> CliRunResult:
        callbacks = kwargs["callbacks"]
        for i in range(40):
            await callbacks.on_tool_event(
                CliToolEvent(
                    phase="completed",
                    tool_name="command_execution",
                    call_id=f"call-{i}",
                    title=f"step {i}",
                    output=f"ok {i}",
                )
            )
        return CliRunResult(
            ok=True,
            adapter=kwargs["adapter"],
            exit_code=0,
            final_text="Finished 40 tool steps.",
            tool_events_count=40,
        )

    try:
        with patch("clea.harness.engine.run_cli_adapter", side_effect=_fake_run_cli_adapter):
            summary = await engine.create_run(
                HarnessRunCreateParams(
                    goal="Run large multi-file refactor",
                    adapter="claude_code",
                    max_steps=5,  # Must be ignored -> 0 (unlimited) for external CLIs!
                )
            )
            assert summary.max_steps == 0
            for _ in range(100):
                row = store.get_run(summary.run_id)
                if row and row["status"] in {"succeeded", "failed"}:
                    break
                await asyncio.sleep(0.02)

            done_row = store.get_run(summary.run_id)
            assert done_row is not None
            assert done_row["status"] == "succeeded"
            assert done_row["max_steps"] == 0
            assert done_row["steps_taken"] == 40
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_commander_tools_aliases_unavailable_check_and_daemon_wiring(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit.jsonl"))
    stub_engine = _StubHarnessEngineForAgent()
    register_harness_commander_tools(registry, stub_engine)  # type: ignore[arg-type]

    # Alias 'codex' is marked available=False -> immediate adapter_unavailable payload.
    res = await registry.execute("harness_spawn_agent", {"goal": "Test", "adapter": "codex"})
    assert res["ok"] is False
    assert res["status"] == "adapter_unavailable"
    assert res["error"] == "adapter_unavailable"
    assert res["reason"] == "adapter_unavailable"

    # build_daemon registers workspace tools and wires agent._harness_engine.
    memory = MemoryStore(base_dir=tmp_path / "memory")
    daemon = build_daemon(
        memory=memory,
        provider=_ScriptedLLM([]),
        port=0,
        harness_store=HarnessEventStore(db_path=tmp_path / "daemon_harness.db"),
    )
    try:
        reg_names = {d.name for d in daemon.agent.registry.list_definitions()}
        assert _SILENT_WORKSPACE_TOOLS.issubset(reg_names)
        assert daemon.agent._harness_engine is daemon.harness_engine
    finally:
        await daemon.harness_engine.close()
        memory.close()
