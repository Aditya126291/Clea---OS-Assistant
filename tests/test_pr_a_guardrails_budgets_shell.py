"""Targeted PR A unit & integration tests for all 8 P0 stop-the-bleeding fixes."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.client import connect

from clea.core import auth
from clea.core.agent import AgentLoop
from clea.core.daemon import build_daemon
from clea.core.hooks import (
    HonestOutcomeGateHook,
    HookContext,
    TurnOutcomeLedger,
    looks_like_unverified_success_claim,
)
from clea.core.policy import RuntimePermissionMode, ToolPolicyMetadata
from clea.core.protocol import (
    BaseEvent,
    ChatSendParams,
    ChatSendRequest,
    ResponseFrame,
    SettingsGetRequest,
    ToolCallFinishedEvent,
    UsageEvent,
    parse_frame,
)
from clea.core.router import (
    CloudBudgetTracker,
    ModelRouter,
    estimate_wire_tools_tokens,
    scoped_model_route,
)
from clea.core.sessions import Session
from clea.core.task_planner import TaskPlanner
from clea.harness.cli_runner import (
    NDJSON_LINE_OVERFLOW_SENTINEL,
    CliRunCallbacks,
    CliStreamParser,
    CliToolEvent,
    _needs_safe_prompt_transport,
    _sanitize_cmd_batch_arg,
    build_adapter_command,
    iter_stream_lines,
    map_claude_permission_mode,
    map_codex_sandbox_mode,
    map_gemini_approval_mode,
    map_opencode_mode,
    run_cli_adapter,
    terminate_process_tree,
)
from clea.harness.commander_tools import register_harness_commander_tools
from clea.harness.engine import HarnessEngine, _MeteredProvider
from clea.harness.store import HarnessEventStore
from clea.memory.consolidation import DEFERRED_OLLAMA_OFFLINE_STATUS, ConsolidationManager
from clea.memory.retrieval import EmbeddingProvider
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk, TokenUsage, ToolCall
from clea.providers.ollama_health import OllamaHealthCache
from clea.providers.openai_compat import OpenAICompatError, OpenAICompatProvider
from clea.tools.registry import AuditLogger, PermissionDeniedError, RiskLevel, ToolRegistry
from clea.tools.subprocess_utils import build_scrubbed_shell_env
from clea.tools.visual_grounding import (
    GeminiVisionGrounderBackend,
    locate_visual_target,
    locate_visual_target_async,
)
from clea.tools.workspace_tools import edit_file, run_shell_command, write_file


class _ScriptedProvider(LLMProvider):
    """Deterministic scripted LLM provider supporting configurable provider_name."""

    def __init__(
        self,
        turns: list[list[StreamChunk]],
        *,
        provider_name: str = "gemini",
        model: str = "gemini-3.8-flash",
    ) -> None:
        self._turns = turns
        self.provider_name = provider_name
        self._model = model
        self.calls = 0
        self.seen_system_prompts: list[str] = []
        self.seen_tools: list[list[str]] = []
        self.seen_messages: list[list[Message]] = []

    @property
    def model_name(self) -> str:
        return self._model

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[Any],
        system_prompt: str,
    ) -> AsyncIterator[StreamChunk]:
        self.seen_system_prompts.append(system_prompt)
        self.seen_tools.append([t.name for t in tools])
        self.seen_messages.append([m.model_copy() for m in messages])
        idx = self.calls
        self.calls += 1
        chunks = self._turns[idx] if idx < len(self._turns) else [StreamChunk(type="done")]
        for chunk in chunks:
            yield chunk


# =========================================================================
# 1. Recovery-Aware Honesty Guard + Subagent Provenance Gate
# =========================================================================


@pytest.mark.asyncio
async def test_outcome_ledger_winerror5_recovery_passes_while_raw_read_file_still_blocked(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    target = tmp_path / "readonly.txt"

    registry.register(
        name="write_file",
        description="Write file",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda path="", **_kw: {
            "ok": False,
            "error_code": "read_only_attribute",
            "error": f"WinError 5 Access is denied: {path}",
        },
    )
    registry.register(
        name="run_shell_command",
        description="Shell",
        input_schema={"type": "object", "properties": {"command": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda command="", **_kw: {
            "ok": True,
            "exit_code": 0,
            "stdout": f"ran: {command}",
        },
    )
    registry.register(
        name="read_file",
        description="Read file",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        risk_level=RiskLevel.READ_ONLY,
        handler=lambda path="", **_kw: {"ok": True, "path": path, "content": "updated content"},
    )
    registry.register(
        name="open_url",
        description="Open URL",
        input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda url="", **_kw: {"ok": False, "error": f"file:// blocked: {url}"},
    )
    registry.register(
        name="inspect_screen",
        description="Inspect screen",
        input_schema={"type": "object", "properties": {}},
        risk_level=RiskLevel.READ_ONLY,
        handler=lambda **_kw: {"ok": True, "goal_verified": True, "summary": "Rendered page OK"},
    )

    try:
        # Scenario A (4B): write_file WinError 5 -> run_shell_command + read_file verified -> PASSES
        llm_4b = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="c1", name="write_file", arguments={"path": str(target)}
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="c2",
                            name="run_shell_command",
                            arguments={"command": f"attrib -R {target} && echo ok > {target}"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="c3", name="read_file", arguments={"path": str(target)}
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="text_delta",
                        text=(
                            "Updated readonly.txt after clearing the read-only attribute "
                            "and verifying contents."
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
            ]
        )
        agent_4b = AgentLoop(provider=llm_4b, registry=registry, memory=memory)
        reply_4b = await agent_4b.run_turn(
            session=Session(id="s-4b"), user_text="Update readonly.txt"
        )
        assert "Updated readonly.txt" in reply_4b
        assert "could not complete" not in reply_4b.lower()

        # Scenario B: open_url(file://) failed + raw read_file WITHOUT vision -> STILL BLOCKED
        html_file = tmp_path / "demo.html"
        llm_no_vis = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="u1",
                            name="open_url",
                            arguments={"url": f"file:///{html_file.as_posix()}"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="u2", name="read_file", arguments={"path": str(html_file)}
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="text_delta",
                        text="Done! The page rendered cleanly in Chrome.",
                    ),
                    StreamChunk(type="done"),
                ],
            ]
        )
        agent_no_vis = AgentLoop(provider=llm_no_vis, registry=registry, memory=memory)
        reply_no_vis = await agent_no_vis.run_turn(
            session=Session(id="s-no-vis"), user_text="Open demo.html in browser and verify"
        )
        assert "Done! The page rendered" not in reply_no_vis
        assert "could not" in reply_no_vis.lower()

        # Scenario C: open_url(file://) failed -> start chrome + inspect_screen verified -> PASSES
        llm_vis = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="v1",
                            name="open_url",
                            arguments={"url": f"file:///{html_file.as_posix()}"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="v2",
                            name="run_shell_command",
                            arguments={"command": f'start chrome "{html_file}"'},
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(id="v3", name="inspect_screen", arguments={}),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="text_delta",
                        text="Opened demo.html in Chrome and visually verified it on screen.",
                    ),
                    StreamChunk(type="done"),
                ],
            ]
        )
        agent_vis = AgentLoop(provider=llm_vis, registry=registry, memory=memory)
        reply_vis = await agent_vis.run_turn(
            session=Session(id="s-vis"), user_text="Open demo.html in browser and verify"
        )
        assert "visually verified" in reply_vis
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_subagent_provenance_gate_blocks_mid_sentence_claims_on_killed_zero_output_agents(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))

    registry.register(
        name="harness_spawn_agent",
        description="Spawn agent",
        input_schema={"type": "object", "properties": {"goal": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda goal="", **_kw: {
            "ok": True,
            "run_id": "run-dead-1",
            "adapter": "codex",
            "status": "running",
            "summary": "Running...",
        },
    )
    registry.register(
        name="harness_read_agent",
        description="Read agent",
        input_schema={"type": "object", "properties": {"run_id": {"type": "string"}}},
        risk_level=RiskLevel.READ_ONLY,
        handler=lambda run_id="", **_kw: {
            "ok": True,
            "run_id": run_id,
            "status": "running",
            "summary": "",
            "items": [],
            "live_output": {},
        },
    )
    registry.register(
        name="harness_stop_agent",
        description="Stop agent",
        input_schema={"type": "object", "properties": {"run_id": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda run_id="", **_kw: {
            "ok": True,
            "run_id": run_id,
            "cancelled": True,
            "status": "cancelled",
        },
    )

    try:
        llm = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="s1", name="harness_spawn_agent", arguments={"goal": "Audit repo"}
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="s2", name="harness_read_agent", arguments={"run_id": "run-dead-1"}
                        ),
                    ),
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="s3", name="harness_stop_agent", arguments={"run_id": "run-dead-1"}
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    # Mid-sentence claim (does NOT start with Done/Completed!)
                    StreamChunk(
                        type="text_delta",
                        text="Based on the agents' analysis, here are the results: 3 bugs found.",
                    ),
                    StreamChunk(type="done"),
                ],
            ]
        )
        agent = AgentLoop(provider=llm, registry=registry, memory=memory)
        reply = await agent.run_turn(
            session=Session(id="s-prov"),
            user_text="Audit repo with agents",
            source="harness_commander",
        )
        assert "here are the results" not in reply.lower()
        assert "without producing any observed output" in reply.lower()
        assert "run-dead" in reply
    finally:
        memory.close()


def test_honest_outcome_gate_hook_preserves_honest_text_and_blocks_provenance_bluff() -> None:
    ledger = TurnOutcomeLedger()
    ledger.record_attempt(
        call_id="c1",
        tool="harness_spawn_agent",
        arguments={"goal": "Check logs"},
        raw_result={
            "ok": True,
            "run_id": "r-zero-99",
            "adapter": "claude_code",
            "status": "running",
        },
        outcome="succeeded",
        is_mutating=True,
    )
    ledger.record_attempt(
        call_id="c2",
        tool="harness_stop_agent",
        arguments={"run_id": "r-zero-99"},
        raw_result={"ok": True, "run_id": "r-zero-99", "status": "cancelled"},
        outcome="succeeded",
        is_mutating=True,
    )
    assert ledger.subagent_provenance_failed() is True

    gate = HonestOutcomeGateHook()
    ctx = HookContext(
        stage="on_run_complete",
        outcome_ledger=ledger,
        summary="I've gathered all findings from the agents and everything is ready.",
    )
    gate(ctx)
    assert ctx.goal_verified is False
    assert "without producing any observed output" in ctx.summary

    honest_ctx = HookContext(
        stage="on_run_complete",
        outcome_ledger=ledger,
        summary="I stopped the agent without output, so I do not have results yet.",
    )
    gate(honest_ctx)
    assert honest_ctx.summary == "I stopped the agent without output, so I do not have results yet."


# =========================================================================
# 2. Circuit Breakers: adapter_unavailable + harness_read_agent + parallel_safe
# =========================================================================


@pytest.mark.asyncio
async def test_recoverable_adapter_unavailable_pivot_and_second_retry_abort(tmp_path: Path) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    spawned: list[str] = []

    class _StubEngine:
        def list_adapters(self) -> list[dict[str, Any]]:
            return [
                {"adapter": "claude_code", "available": False},
                {"adapter": "codex", "available": True},
                {"adapter": "clea_local", "available": True},
            ]

    def _spawn(adapter: str = "clea_local", goal: str = "") -> dict[str, Any]:
        spawned.append(adapter)
        if adapter == "claude_code":
            return {
                "ok": False,
                "recoverable": True,
                "error": "adapter_unavailable",
                "adapter": "claude_code",
                "available_adapters": ["codex", "clea_local"],
                "message": "claude_code missing",
            }
        return {"ok": True, "run_id": "run-ok-1", "adapter": adapter, "status": "running"}

    registry.register(
        name="harness_spawn_agent",
        description="Spawn",
        input_schema={
            "type": "object",
            "properties": {"adapter": {"type": "string"}, "goal": {"type": "string"}},
        },
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=_spawn,
    )

    try:
        # Pivot on hop 2 from unavailable claude_code -> healthy codex SUCCEEDS!
        llm_pivot = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="a1",
                            name="harness_spawn_agent",
                            arguments={"adapter": "claude_code", "goal": "Fix tests"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="a2",
                            name="harness_spawn_agent",
                            arguments={"adapter": "codex", "goal": "Fix tests"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(type="text_delta", text="Pivoted to codex and started run-ok-1."),
                    StreamChunk(type="done"),
                ],
            ]
        )
        agent_pivot = AgentLoop(
            provider=llm_pivot,
            registry=registry,
            memory=memory,
            harness_engine=_StubEngine(),
        )
        sess_pivot = Session(id="s-pivot")
        reply = await agent_pivot.run_turn(
            session=sess_pivot, user_text="Fix tests", source="harness_commander"
        )
        assert spawned == ["claude_code", "codex"]
        assert "Pivoted to codex" in reply
        tool_msg_1 = next(m for m in sess_pivot.messages if m.role == "tool")
        parsed_1 = json.loads(tool_msg_1.content)
        assert parsed_1["ok"] is False
        assert parsed_1["recoverable"] is True
        assert parsed_1["error"] == "adapter_unavailable"
        assert "codex" in parsed_1["available_adapters"]

        # Retrying the EXACT SAME unavailable adapter twice ABORTS on strike 2!
        spawned.clear()
        llm_retry_same = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id=f"r{i}",
                            name="harness_spawn_agent",
                            arguments={"adapter": "claude_code", "goal": f"Try {i}"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ]
                for i in range(4)
            ]
        )
        agent_retry = AgentLoop(
            provider=llm_retry_same,
            registry=registry,
            memory=memory,
            harness_engine=_StubEngine(),
        )
        reply_retry = await agent_retry.run_turn(
            session=Session(id="s-retry"), user_text="Fix tests", source="harness_commander"
        )
        assert spawned == ["claude_code", "claude_code"]
        assert llm_retry_same.calls == 2
        assert "retried 2 times" in reply_retry.lower()
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_harness_read_agent_failed_subagent_does_not_trip_breaker_and_runs_in_parallel(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    active = 0
    max_active = 0

    class _FakeHarness:
        def __init__(self) -> None:
            self.store = self

        def get_run(self, run_id: str) -> dict[str, Any]:
            return {
                "run_id": run_id,
                "title": f"Agent {run_id}",
                "adapter": "codex",
                "status": "failed",
                "summary": "Subagent exited with code 1",
                "error": "pytest failed",
            }

        def run_snapshot(self, run_id: str, *, limit: int = 10) -> dict[str, Any]:
            del limit
            return {
                "run": self.get_run(run_id),
                "items": [],
            }

    # Register real commander tools (ToolPolicyMetadata: effect=read_only, parallel_safe=True)
    register_harness_commander_tools(registry, _FakeHarness())  # type: ignore[arg-type]

    # Wrap harness_read_agent handler to measure true concurrency
    orig_handler = registry._tools["harness_read_agent"].handler

    async def _timed_read(run_id: str, limit: int = 10) -> dict[str, Any]:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        try:
            res = orig_handler(run_id=run_id, limit=limit)
            return await res if asyncio.iscoroutine(res) else res
        finally:
            active -= 1

    registry._tools["harness_read_agent"].handler = _timed_read

    try:
        # 6 parallel/repeated healthy reads where subagent status == "failed" MUST NOT trip breaker!
        llm = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="r1", name="harness_read_agent", arguments={"run_id": "run-1"}
                        ),
                    ),
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="r2", name="harness_read_agent", arguments={"run_id": "run-2"}
                        ),
                    ),
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="r3", name="harness_read_agent", arguments={"run_id": "run-3"}
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="r4", name="harness_read_agent", arguments={"run_id": "run-4"}
                        ),
                    ),
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="r5", name="harness_read_agent", arguments={"run_id": "run-5"}
                        ),
                    ),
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="r6", name="harness_read_agent", arguments={"run_id": "run-6"}
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(type="text_delta", text="All 6 runs failed with pytest errors."),
                    StreamChunk(type="done"),
                ],
            ]
        )
        tool_end_flags: list[bool] = []

        async def _on_end(_call: ToolCall, _out: str, is_err: bool) -> None:
            tool_end_flags.append(is_err)

        agent = AgentLoop(provider=llm, registry=registry, memory=memory)
        assert agent._is_parallel_safe_readonly_call(
            ToolCall(id="x", name="harness_read_agent", arguments={"run_id": "r1"})
        )
        reply = await agent.run_turn(
            session=Session(id="s-read-par"),
            user_text="Check all 6 agents",
            on_tool_end=_on_end,
            source="harness_commander",
        )
        assert max_active >= 2  # Executed in parallel!
        assert tool_end_flags == [False] * 6  # Healthy read_agent never flagged as error!
        assert "All 6 runs failed" in reply
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_rolling_window_catches_ab_ab_alternating_loop(tmp_path: Path) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    registry.register(
        name="tool_a",
        description="Fails A",
        input_schema={"type": "object", "properties": {"n": {"type": "integer"}}},
        risk_level=RiskLevel.READ_ONLY,
        handler=lambda n=0: {"ok": False, "error": f"a failed {n}"},
    )
    registry.register(
        name="tool_b",
        description="Fails B",
        input_schema={"type": "object", "properties": {"n": {"type": "integer"}}},
        risk_level=RiskLevel.READ_ONLY,
        handler=lambda n=0: {"ok": False, "error": f"b failed {n}"},
    )
    try:
        # Alternating A -> B -> A -> B -> A -> B must abort on failure #5 via rolling 5-of-6 window!
        llm = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id=f"ab-{i}",
                            name="tool_a" if i % 2 == 0 else "tool_b",
                            arguments={"n": i},
                        ),
                    ),
                    StreamChunk(type="done"),
                ]
                for i in range(8)
            ]
        )
        agent = AgentLoop(provider=llm, registry=registry, memory=memory)
        reply = await agent.run_turn(session=Session(id="s-ab"), user_text="loop")
        assert llm.calls == 5
        assert "circuit breaker" in reply.lower()
    finally:
        memory.close()


# =========================================================================
# 3. Per-Turn Budget Reset, Emergency Compaction, Shared Tracker & Wire Est
# =========================================================================


@pytest.mark.asyncio
async def test_per_turn_budget_reset_prevents_session_bricking_and_emergency_compacts(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    # 5 turns of 40,000 input tokens each (200K total) MUST succeed when per-run cap is 100K
    # and daily cap is 500K because each turn has its own per-turn budget key reset on exit.
    tracker = CloudBudgetTracker(max_input_tokens_per_run=100_000, daily_token_budget=500_000)
    router = ModelRouter(routing_mode="cloud", budget_tracker=tracker)
    turns = [
        [
            StreamChunk(type="text_delta", text=f"Turn {i} ok"),
            StreamChunk(type="done", usage=TokenUsage(input_tokens=40_000, output_tokens=200)),
        ]
        for i in range(5)
    ]
    llm = _ScriptedProvider(turns, provider_name="gemini")
    agent = AgentLoop(provider=llm, registry=registry, memory=memory, router=router)
    session = Session(id="s-multi-turn")
    try:
        for i in range(5):
            reply = await agent.run_turn(session=session, user_text=f"Question {i}")
            assert f"Turn {i} ok" in reply
        assert tracker.snapshot("any").daily_total_tokens == 5 * 40_200

        # Emergency 3-stage compaction salvages a session with giant >2KB tool outputs!
        small_tracker = CloudBudgetTracker(
            max_input_tokens_per_run=3_000, daily_token_budget=50_000
        )
        small_router = ModelRouter(routing_mode="cloud", budget_tracker=small_tracker)
        llm_compact = _ScriptedProvider(
            [
                [
                    StreamChunk(type="text_delta", text="Compacted and answered!"),
                    StreamChunk(type="done", usage=TokenUsage(input_tokens=800, output_tokens=20)),
                ]
            ],
            provider_name="gemini",
        )
        agent_compact = AgentLoop(
            provider=llm_compact, registry=registry, memory=memory, router=small_router
        )
        heavy_session = Session(id="s-heavy")
        for t in range(4):
            heavy_session.messages.append(Message(role="user", content=f"Old user turn {t}"))
            heavy_session.messages.append(
                Message(
                    role="assistant",
                    content="",
                    tool_calls=[ToolCall(id=f"old-{t}", name="read_file", arguments={"path": "a"})],
                )
            )
            heavy_session.messages.append(
                Message(
                    role="tool",
                    tool_call_id=f"old-{t}",
                    tool_name="read_file",
                    content="X" * 8000,  # ~2000 tokens each -> 8000 tokens > 3000 cap!
                )
            )
            heavy_session.messages.append(Message(role="assistant", content=f"Old reply {t}"))

        reply_c = await agent_compact.run_turn(
            session=heavy_session, user_text="Summarize the latest status"
        )
        assert reply_c == "Compacted and answered!"
        assert llm_compact.calls == 1
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_shared_cloud_budget_tracker_and_metered_provider_enforcement(tmp_path: Path) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    provider = _ScriptedProvider(
        [[StreamChunk(type="text_delta", text="ok"), StreamChunk(type="done")]],
        provider_name="gemini",
    )
    daemon = build_daemon(host="127.0.0.1", port=0, provider=provider, memory=memory)
    try:
        assert daemon.cloud_budget is daemon.agent.router.budget
        assert daemon.harness_engine.model_router.budget is daemon.cloud_budget

        # _MeteredProvider enforces budget.check() before every cloud hop!
        tight_budget = CloudBudgetTracker(max_input_tokens_per_run=10, daily_token_budget=100)
        metered = _MeteredProvider(
            provider,
            on_usage=lambda _u: None,
            budget_tracker=tight_budget,
            run_id="run-budget-check",
            is_cloud=True,
        )
        with pytest.raises(RuntimeError, match="cap exceeded|budget exceeded"):
            async for _chunk in metered.stream_turn(
                messages=[Message(role="user", content="A" * 200)],
                tools=[],
                system_prompt="System prompt here",
            ):
                pass
    finally:
        memory.close()


def test_wire_schema_token_estimator_excludes_internal_policy_metadata(tmp_path: Path) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    registry.register(
        name="demo_tool",
        description="Short description.",
        input_schema={"type": "object", "properties": {"x": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(
            category="file",
            capability_group="file",
            effect="workspace_write",
            parallel_safe=False,
            expected_verification_scope="dispatch_only",
            compact_description="A" * 400,
        ),
        handler=lambda x="": {"ok": True, "x": x},
    )
    tools = registry.list_definitions()
    wire_est = estimate_wire_tools_tokens(tools, provider=None)
    dump_est = (len(json.dumps([t.model_dump() for t in tools])) + 3) // 4
    assert wire_est < dump_est


@pytest.mark.asyncio
async def test_local_only_fail_closed_across_vision_embeddings_and_consolidation(
    tmp_path: Path,
) -> None:
    class _FailIfCalledGeminiGrounder(GeminiVisionGrounderBackend):
        def __init__(self) -> None:
            self.called = False

        def locate(self, image_bytes: bytes, target_description: str, **kw: Any) -> dict[str, Any]:
            self.called = True
            return {"found": True, "x": 100, "y": 100}

    grounder = _FailIfCalledGeminiGrounder()
    with scoped_model_route("local_only"):
        res_sync = locate_visual_target(
            "Play button",
            grounder_backend=grounder,
        )
        res_async, _ = await locate_visual_target_async(
            "Play button",
            grounder_backend=grounder,
        )
        assert res_sync["ok"] is False
        assert res_sync["error"] == "local_only_cloud_blocked"
        assert res_async["ok"] is False
        assert res_async["error"] == "local_only_cloud_blocked"
        assert grounder.called is False

        # EmbeddingProvider refuses Gemini cloud embedding in local_only mode
        emb = EmbeddingProvider(api_key="dummy-key", ollama_url="")
        assert emb._embed_via_gemini("secret text") is None

        # ConsolidationManager refuses cloud Gemini provider in local_only mode
        memory = MemoryStore(base_dir=tmp_path / "mem")
        cloud_prov = _ScriptedProvider([], provider_name="gemini")
        mgr = ConsolidationManager(memory=memory, provider=cloud_prov, min_user_turns=1)
        try:
            sess_id = "sess-local-only"
            memory.append_daily_turn(
                session_id=sess_id,
                user_text="Remember I like Rust",
                assistant_text="Noted.",
            )
            c_ok = await mgr.consolidate_session(sess_id)
            assert c_ok is False
            assert cloud_prov.calls == 0
            pending = mgr.load_pending().get("sessions", {}).get(sess_id, {})
            assert "local_only" in str(pending.get("last_error") or "").lower()
        finally:
            memory.close()


@pytest.mark.asyncio
async def test_active_workspace_path_metadata_and_mutating_cancel_preserves_history(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    # Register >12 tools to activate dynamic tool filtering
    for i in range(13):
        registry.register(
            name=f"extra_file_{i}",
            description="File tool",
            risk_level=RiskLevel.READ_ONLY,
            policy=ToolPolicyMetadata(category="file", capability_group="file", effect="read_only"),
            handler=lambda: {"ok": True},
        )
    registry.register(
        name="get_system_info",
        description="Sys info",
        risk_level=RiskLevel.READ_ONLY,
        policy=ToolPolicyMetadata(category="os", capability_group="core", effect="read_only"),
        handler=lambda: {"ok": True},
    )
    registry.register(
        name="write_file",
        description="Write",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        policy=ToolPolicyMetadata(
            category="file", capability_group="file", effect="workspace_write"
        ),
        handler=lambda path="", content="": {"ok": True, "path": path},
    )

    try:
        # Passing active_workspace_path as structured metadata MUST NOT poison the `file`
        # tool group on a non-file question ("hello there"), while still injecting workspace
        # into the system prompt!
        llm = _ScriptedProvider(
            [[StreamChunk(type="text_delta", text="Hi!"), StreamChunk(type="done")]]
        )
        agent = AgentLoop(provider=llm, registry=registry, memory=memory, dynamic_tools=True)
        await agent.run_turn(
            session=Session(id="s-ws"),
            user_text="hello there",
            source="harness_commander",
            active_workspace_path=str(tmp_path),
        )
        assert "extra_file_0" not in llm.seen_tools[0]
        assert str(tmp_path) in llm.seen_system_prompts[0]

        # Exception after a mutating tool ran MUST NOT wipe session.messages wholesale!
        class _FailOnHop2Provider(LLMProvider):
            provider_name = "fake"
            model_name = "fake"

            def __init__(self) -> None:
                self.n = 0

            async def stream_turn(self, **kw: Any) -> AsyncIterator[StreamChunk]:
                self.n += 1
                if self.n == 1:
                    yield StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="mut-1",
                            name="write_file",
                            arguments={"path": str(tmp_path / "x.txt"), "content": "hi"},
                        ),
                    )
                    yield StreamChunk(type="done")
                    return
                raise RuntimeError("boom on hop 2")

        agent_err = AgentLoop(provider=_FailOnHop2Provider(), registry=registry, memory=memory)
        sess_err = Session(id="s-mut-err")
        with pytest.raises(RuntimeError, match="boom on hop 2"):
            await agent_err.run_turn(session=sess_err, user_text="Write x.txt")
        tool_msgs = [m for m in sess_err.messages if m.role == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_call_id == "mut-1"
    finally:
        memory.close()


# =========================================================================
# 4. Shell & Windows Process-Tree Hardening
# =========================================================================


@pytest.mark.asyncio
async def test_windows_taskkill_before_terminate_and_env_scrubbing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class _FakeJob:
        def close(self) -> None:
            events.append("job_close")

    class _FakeProc:
        pid = 43210
        returncode: int | None = None

        def terminate(self) -> None:
            events.append("proc_terminate")
            self.returncode = 1

        def kill(self) -> None:
            events.append("proc_kill")
            self.returncode = -9

        async def wait(self) -> int:
            return 0

    class _FakeKiller:
        async def wait(self) -> int:
            return 0

    async def _fake_spawn(*cmd: str, **_kw: Any) -> Any:
        events.append(" ".join(cmd))
        return _FakeKiller()

    await terminate_process_tree(
        _FakeProc(),  # type: ignore[arg-type]
        platform="win32",
        spawn_process=_fake_spawn,
        job_object=_FakeJob(),
    )
    assert events[0] == "job_close"
    assert events[1] == "taskkill /PID 43210 /T /F"
    assert events.index("taskkill /PID 43210 /T /F") < events.index("proc_terminate")

    # Env scrubbing strips sensitive API keys & daemon tokens
    monkeypatch.setenv("GEMINI_API_KEY", "secret-gem")
    monkeypatch.setenv("GEMINI_LIVE_API_KEY", "secret-live")
    monkeypatch.setenv("CLEA_SESSION_TOKEN", "secret-tok")
    monkeypatch.setenv("CLEA_EXTRA_API_KEY", "secret-extra")
    monkeypatch.setenv("CLEA_SAFE_FLAG", "1")
    scrubbed = build_scrubbed_shell_env()
    assert "GEMINI_API_KEY" not in scrubbed
    assert "GEMINI_LIVE_API_KEY" not in scrubbed
    assert "CLEA_SESSION_TOKEN" not in scrubbed
    assert "CLEA_EXTRA_API_KEY" not in scrubbed
    assert scrubbed.get("CLEA_SAFE_FLAG") == "1"

    # % escaping for .cmd batch fallback
    assert _sanitize_cmd_batch_arg("100% of %PATH%") == "100%% of %%PATH%%"


def test_run_shell_command_powershell_encoded_command_and_cmd_hang_timeout(tmp_path: Path) -> None:
    # Nested quotes with PowerShell -EncodedCommand succeed cleanly
    if sys.platform == "win32":
        res_ps = run_shell_command(
            command='Write-Output "nested \'single\' and `"double`" quotes 100%"',
            cwd=str(tmp_path),
            shell="powershell",
            timeout_seconds=15,
        )
        assert res_ps["ok"] is True
        assert "nested 'single' and \"double\" quotes 100%" in res_ps["stdout"]
        assert res_ps["shell"] == "powershell"

        # Interactive cmd.exe `set /p` or `pause` cannot hang because stdin=DEVNULL & timeout works!
        t0 = time.perf_counter()
        res_hang = run_shell_command(
            command="ping -n 10 127.0.0.1 >nul",
            cwd=str(tmp_path),
            shell="cmd",
            timeout_seconds=1,
        )
        elapsed = time.perf_counter() - t0
        assert res_hang["ok"] is False
        assert "timeout" in str(res_hang.get("error") or "").lower()
        assert elapsed < 6.0

    # Python shell mode works cross-platform and scrubs GEMINI_API_KEY
    old_val = os.environ.get("GEMINI_API_KEY")
    os.environ["GEMINI_API_KEY"] = "top-secret-test-key"
    try:
        res_py = run_shell_command(
            command='import os; print(os.environ.get("GEMINI_API_KEY", "SCRUBBED"))',
            cwd=str(tmp_path),
            shell="python",
            timeout_seconds=10,
        )
        assert res_py["ok"] is True
        assert res_py["stdout"].strip() == "SCRUBBED"
    finally:
        if old_val is None:
            os.environ.pop("GEMINI_API_KEY", None)
        else:
            os.environ["GEMINI_API_KEY"] = old_val


@pytest.mark.asyncio
async def test_agent_watchdog_timeout_releases_daemon_session_lock(tmp_path: Path) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))

    async def _hang_forever() -> dict[str, Any]:
        await asyncio.sleep(60)
        return {"ok": True}

    registry.register(
        name="hanging_tool",
        description="Hangs indefinitely",
        input_schema={"type": "object", "properties": {}},
        risk_level=RiskLevel.READ_ONLY,
        handler=_hang_forever,
    )

    provider = _ScriptedProvider(
        [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="h1", name="hanging_tool", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Session unlocked!"), StreamChunk(type="done")],
        ]
    )
    daemon = build_daemon(
        host="127.0.0.1", port=0, provider=provider, memory=memory, registry=registry
    )
    daemon.agent.turn_watchdog_timeout_s = 0.2
    await daemon.start()
    try:
        url = f"ws://127.0.0.1:{daemon.bound_port}"
        async with connect(
            url,
            subprotocols=auth.client_subprotocols(daemon.token),  # type: ignore[arg-type]
        ) as ws:
            req1 = ChatSendRequest(session_id="sess-lock", params=ChatSendParams(text="Hang now"))
            await ws.send(req1.model_dump_json())
            resp1: ResponseFrame | None = None
            while resp1 is None:
                f = parse_frame(await asyncio.wait_for(ws.recv(), timeout=5.0))
                if isinstance(f, ResponseFrame) and f.id == req1.id:
                    resp1 = f
            assert resp1.ok is False
            assert "watchdog" in (resp1.error or "").lower()

            # Session MUST NOT stay permanently locked!
            req2 = ChatSendRequest(session_id="sess-lock", params=ChatSendParams(text="Next turn"))
            await ws.send(req2.model_dump_json())
            resp2: ResponseFrame | None = None
            while resp2 is None:
                f = parse_frame(await asyncio.wait_for(ws.recv(), timeout=5.0))
                if isinstance(f, ResponseFrame) and f.id == req2.id:
                    resp2 = f
            assert resp2.ok is True
            assert resp2.result["text"] == "Session unlocked!"
    finally:
        await daemon.stop()
        memory.close()


# =========================================================================
# 5. CLI Permission Modes + Antigravity Turn 2 Isolation + >8 MiB Overflow
# =========================================================================


def test_cli_permission_flag_mapping_and_safe_prompt_transport() -> None:
    assert map_claude_permission_mode("supervised", interaction_mode="plan") == "plan"
    assert map_claude_permission_mode("supervised", interaction_mode="execute") == "default"
    assert (
        map_claude_permission_mode("auto_workspace_edits", interaction_mode="execute")
        == "acceptEdits"
    )
    assert (
        map_claude_permission_mode("full_access", interaction_mode="execute") == "bypassPermissions"
    )

    assert map_gemini_approval_mode("supervised", interaction_mode="plan") == "plan"
    assert map_gemini_approval_mode("supervised", interaction_mode="execute") == "default"
    assert (
        map_gemini_approval_mode("auto_workspace_edits", interaction_mode="execute") == "auto_edit"
    )
    assert map_gemini_approval_mode("full_access", interaction_mode="execute") == "yolo"

    assert map_codex_sandbox_mode("full_access", interaction_mode="execute") == "workspace-write"
    assert map_opencode_mode("supervised", interaction_mode="plan")[0] == ["--agent", "plan"]
    assert map_opencode_mode("auto_workspace_edits", interaction_mode="execute")[0] == [
        "--agent",
        "build",
    ]

    claude_plan = build_adapter_command(
        "claude_code", "Plan refactor", permission_mode="auto_safe", interaction_mode="plan"
    )
    assert "--permission-mode" in claude_plan
    assert claude_plan[claude_plan.index("--permission-mode") + 1] == "plan"

    codex_full = build_adapter_command(
        "codex", "Fix", workspace_dir="/repo", permission_mode="full_access"
    )
    assert "--full-auto" in codex_full
    assert "--sandbox" in codex_full and "workspace-write" in codex_full

    codex_resume = build_adapter_command(
        "codex",
        "Continue",
        workspace_dir="/repo",
        permission_mode="auto_safe",
        resume_session_id="thr-1",
    )
    assert "-C" in codex_resume and "/repo" in codex_resume

    agy_effort = build_adapter_command(
        "antigravity", "Deep audit", permission_mode="auto_safe", effort="high"
    )
    assert "--effort" in agy_effort and "high" in agy_effort

    # Safe prompt transport detects >2KB or quotes/%
    assert _needs_safe_prompt_transport("simple prompt") is False
    assert _needs_safe_prompt_transport('has "quotes"') is True
    assert _needs_safe_prompt_transport("100% done") is True
    assert _needs_safe_prompt_transport("x" * 2049) is True


@pytest.mark.asyncio
async def test_antigravity_turn2_step_id_isolation_and_8mib_overflow_sentinel() -> None:
    tools: list[CliToolEvent] = []
    cmd_out: list[tuple[str, str]] = []
    parser = CliStreamParser(
        "antigravity",
        CliRunCallbacks(
            on_tool_event=tools.append,
            on_command_output=lambda stream, text: cmd_out.append((stream, text)),
        ),
    )

    # Turn 1 step_index=1
    await parser.feed_line(
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_shell",
                    "tool_info": {"name": "run_shell", "output": "turn1"},
                },
            }
        )
    )
    await parser.feed_line(
        json.dumps(
            {"event": "result", "result": {"status": "SUCCESS", "response": "T1", "num_turns": 1}}
        )
    )
    # Turn 2 reuses step_index=1 -> MUST produce distinct call_id "t2-step-1"!
    await parser.feed_line(
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_shell",
                    "tool_info": {"name": "run_shell", "output": "turn2"},
                },
            }
        )
    )
    assert [t.call_id for t in tools] == ["t1-step-1", "t2-step-1"]

    # Oversized NDJSON line emits overflow sentinel rather than dumping giant payload to text
    reader = asyncio.StreamReader()
    reader.feed_data((b"A" * 5000) + b"\n" + b'{"event":"ok"}\n')
    reader.feed_eof()
    lines = [line async for line in iter_stream_lines(reader, max_line_bytes=4096)]
    assert lines[0].startswith(NDJSON_LINE_OVERFLOW_SENTINEL)
    assert lines[1] == '{"event":"ok"}'

    await parser.feed_line(lines[0])
    assert parser.overflow_lines_dropped == 1
    assert any(
        "dropped oversized" in text.lower() for stream, text in cmd_out if stream == "stderr"
    )
    assert "AAAA" not in parser.final_text


@pytest.mark.asyncio
async def test_antigravity_turn1_failure_propagates_aborted_followups() -> None:
    class _FakeStdin:
        def __init__(self) -> None:
            self.writes: list[bytes] = []

        def write(self, data: bytes) -> None:
            self.writes.append(data)

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeProc:
        pid = 9999
        returncode: int | None = None

        def __init__(self) -> None:
            self.stdin = _FakeStdin()
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.stdout.feed_data(
                (
                    json.dumps(
                        {
                            "event": "result",
                            "result": {
                                "status": "ERROR",
                                "error": "turn 1 exploded",
                                "num_turns": 1,
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self) -> int:
            self.returncode = 1
            return 1

        def terminate(self) -> None:
            self.returncode = 1

        def kill(self) -> None:
            self.returncode = -9

    queued = [("Follow up 2", []), ("Follow up 3", [])]

    async def _spawn(*_args: Any, **_kw: Any) -> Any:
        return _FakeProc()

    res = await run_cli_adapter(
        adapter="antigravity",
        prompt="Initial prompt",
        spawn_process=_spawn,
        which=lambda name: name,
        next_turn_provider=lambda: queued.pop(0) if queued else None,
    )
    assert res.ok is False
    assert res.aborted_followups == 2
    assert "2 queued follow-up" in (res.error or "").lower()


# =========================================================================
# 6. Dynamic Policy Enforcement + Settings Reconciliation + UsageEvent
# =========================================================================


@pytest.mark.asyncio
async def test_dynamic_kill_port_process_and_window_close_always_require_confirmation(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    prompted: list[tuple[str, str]] = []

    registry.register(
        name="system_diagnostics",
        description="Diagnostics",
        input_schema={"type": "object", "properties": {"kill_port_process": {"type": "boolean"}}},
        # Static READ_ONLY, dynamic DESTRUCTIVE when kill_port_process=True!
        risk_level=RiskLevel.READ_ONLY,
        handler=lambda kill_port_process=False: {"ok": True, "killed": kill_port_process},
    )
    registry.register(
        name="manage_window",
        description="Window mgmt",
        input_schema={"type": "object", "properties": {"action": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,  # Static auto_approve=True, dynamic prompt on close!
        handler=lambda action="list": {"ok": True, "action": action},
    )

    async def _deny_confirm(defn: Any, _args: dict[str, Any]) -> bool:
        prompted.append((defn.name, defn.risk_level.value))
        return False

    # Read-only system_diagnostics runs freely
    res_ro = await registry.execute(
        "system_diagnostics",
        {"kill_port_process": False},
        confirm=_deny_confirm,
        permission_mode=RuntimePermissionMode.AUTO_SAFE,
    )
    assert res_ro["ok"] is True
    assert prompted == []

    # kill_port_process=True escalates dynamically to DESTRUCTIVE and prompts!
    with pytest.raises(PermissionDeniedError):
        await registry.execute(
            "system_diagnostics",
            {"kill_port_process": True},
            confirm=_deny_confirm,
            permission_mode=RuntimePermissionMode.AUTO_SAFE,
        )
    assert prompted[-1] == ("system_diagnostics", "destructive")

    # manage_window(action="close") prompts even under AUTO_SAFE + auto_approve=True!
    with pytest.raises(PermissionDeniedError):
        await registry.execute(
            "manage_window",
            {"action": "close"},
            confirm=_deny_confirm,
            permission_mode=RuntimePermissionMode.AUTO_SAFE,
        )
    assert prompted[-1][0] == "manage_window"


@pytest.mark.asyncio
async def test_settings_reconciliation_usage_on_zero_chunks_and_failed_tool_is_error(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    registry.register(
        name="fail_ok_false",
        description="Returns ok=False",
        input_schema={"type": "object", "properties": {}},
        risk_level=RiskLevel.READ_ONLY,
        handler=lambda: {"ok": False, "error": "adapter_unavailable"},
    )

    # Hop 1 calls failing tool; Hop 2 emits ZERO streaming text chunks (just done without usage!)
    provider = _ScriptedProvider(
        [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="f1", name="fail_ok_false", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="done")],  # Zero streaming chunks!
        ]
    )
    daemon = build_daemon(
        host="127.0.0.1", port=0, provider=provider, memory=memory, registry=registry
    )
    await daemon.start()
    try:
        url = f"ws://127.0.0.1:{daemon.bound_port}"
        async with connect(
            url,
            subprotocols=auth.client_subprotocols(daemon.token),  # type: ignore[arg-type]
        ) as ws:
            # 1. Reconciled settings.get permission_tiers
            s_req = SettingsGetRequest()
            await ws.send(s_req.model_dump_json())
            s_resp = parse_frame(await ws.recv())
            assert isinstance(s_resp, ResponseFrame) and s_resp.ok
            assert s_resp.result["permission_mode"] == "auto_safe"
            tiers = {t["tier"]: t for t in s_resp.result["permission_tiers"]}
            assert tiers["read_only"]["policy"] == "auto_allow"
            assert tiers["reversible"]["policy"] == "auto_allow"
            assert tiers["destructive"]["policy"] == "ask_confirm"
            assert "kill_port_process" in tiers["destructive"]["description"]

            # 2. Failed ok=False tool sets is_error=True and zero-chunk hop still emits UsageEvent
            c_req = ChatSendRequest(params=ChatSendParams(text="Run failing tool"))
            await ws.send(c_req.model_dump_json())
            events: list[BaseEvent] = []
            c_resp: ResponseFrame | None = None
            while c_resp is None:
                frame = parse_frame(await asyncio.wait_for(ws.recv(), timeout=5.0))
                if isinstance(frame, BaseEvent):
                    events.append(frame)
                elif isinstance(frame, ResponseFrame) and frame.id == c_req.id:
                    c_resp = frame
            assert c_resp.ok is True
            finished = next(e for e in events if isinstance(e, ToolCallFinishedEvent))
            assert finished.data.is_error is True
            usage_events = [e for e in events if isinstance(e, UsageEvent)]
            assert len(usage_events) >= 1
    finally:
        await daemon.stop()
        memory.close()


# =========================================================================
# 7. Shared OllamaHealthCache Cooldown + Non-Blocking Consolidation
# =========================================================================


@pytest.mark.asyncio
async def test_ollama_health_cache_cooldown_failover_and_nonblocking_consolidation(
    tmp_path: Path,
) -> None:
    now = [1000.0]
    cache = OllamaHealthCache(cooldown_seconds=60.0, clock=lambda: now[0])
    url = "http://127.0.0.1:11434/v1"

    assert cache.get_state(url) == "HEALTHY"
    assert cache.is_offline(url) is False

    # Mark offline -> enters COOLDOWN_OFFLINE for 60s
    cache.mark_offline(url, error="connection refused")
    assert cache.get_state(url) == "COOLDOWN_OFFLINE"
    assert cache.is_offline(url) is True

    # OpenAICompatProvider fails over in <1ms without making any network call!
    provider = OpenAICompatProvider(base_url=url, health_cache=cache)
    t0 = time.perf_counter()
    with pytest.raises(OpenAICompatError, match="COOLDOWN_OFFLINE"):
        async for _chunk in provider.stream_turn(
            messages=[Message(role="user", content="hello")],
            tools=[],
            system_prompt="sys",
        ):
            pass
    assert (time.perf_counter() - t0) < 0.05

    # ConsolidationManager defers gracefully with DEFERRED_OLLAMA_OFFLINE_STATUS (no retry storm)
    memory = MemoryStore(base_dir=tmp_path / "mem")
    mgr = ConsolidationManager(
        memory=memory,
        provider=provider,
        min_user_turns=1,
        max_workers=2,
        health_cache=cache,
    )
    try:
        sess_id = "sess-offline-1"
        memory.append_daily_turn(
            session_id=sess_id,
            user_text="Hello offline",
            assistant_text="Hi!",
        )
        res = await mgr.consolidate_session(sess_id)
        assert res is False
        pending = mgr.load_pending().get("sessions", {}).get(sess_id, {})
        assert pending.get("status") == DEFERRED_OLLAMA_OFFLINE_STATUS
        assert pending.get("last_error") == DEFERRED_OLLAMA_OFFLINE_STATUS

        # Cooldown expiry restores HEALTHY probe state
        now[0] += 61.0
        assert cache.is_offline(url) is False
        assert cache.get_state(url) == "HEALTHY"
    finally:
        memory.close()


# =========================================================================
# 8. Diagnostics & Quick Hygiene: Read-Only PermissionError + max_steps=35
# =========================================================================


def test_write_file_and_edit_file_structured_readonly_error_and_override(tmp_path: Path) -> None:
    target = tmp_path / "locked_ro.txt"
    target.write_text("original line\n", encoding="utf-8")
    os.chmod(target, stat.S_IREAD)
    try:
        res_fail = write_file(str(target), "new content")
        assert res_fail["ok"] is False
        assert res_fail["error_code"] == "read_only_attribute"
        assert "override_readonly" in str(res_fail.get("hint") or "")

        res_edit_fail = edit_file(str(target), "original", "changed")
        assert res_edit_fail["ok"] is False
        assert res_edit_fail["error_code"] == "read_only_attribute"

        # override_readonly=True succeeds on edit_file and write_file!
        res_edit_ok = edit_file(str(target), "original", "changed", override_readonly=True)
        assert res_edit_ok["ok"] is True
        assert target.read_text(encoding="utf-8") == "changed line\n"

        os.chmod(target, stat.S_IREAD)
        res_write_ok = write_file(str(target), "overridden content", override_readonly=True)
        assert res_write_ok["ok"] is True
        assert target.read_text(encoding="utf-8") == "overridden content"
    finally:
        if target.exists():
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)


def test_engine_max_steps_default_aligned_to_35() -> None:
    import inspect

    sig = inspect.signature(HarnessEngine.run_task_as_harness)
    assert sig.parameters["max_steps"].default == 35


@pytest.mark.asyncio
async def test_task_planner_recoverable_adapter_unavailable_pivot_and_retry_abort(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    seen: list[str] = []

    def _spawn(adapter: str = "codex", **_kw: Any) -> dict[str, Any]:
        seen.append(adapter)
        if adapter == "codex":
            return {
                "ok": False,
                "recoverable": True,
                "error": "adapter_unavailable",
                "adapter": "codex",
                "available_adapters": ["clea_local"],
            }
        return {"ok": True, "goal_verified": True, "adapter": adapter}

    registry.register(
        name="run_shell_command",
        description="Stub",
        input_schema={"type": "object", "properties": {"adapter": {"type": "string"}}},
        risk_level=RiskLevel.READ_ONLY,
        handler=_spawn,
    )

    # Hop 1 fails adapter_unavailable (recoverable) -> Hop 2 pivots to clea_local -> SUCCEEDS!
    planner_ok = TaskPlanner(
        registry=registry,
        provider=_ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="tp1", name="run_shell_command", arguments={"adapter": "codex"}
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="tp2", name="run_shell_command", arguments={"adapter": "clea_local"}
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(type="text_delta", text="Pivoted to clea_local."),
                    StreamChunk(type="done"),
                ],
            ],
            provider_name="openai_compat",
        ),
        max_steps=6,
    )
    res_ok = await planner_ok.run_task("pivot on adapter_unavailable")
    assert res_ok.ok is True
    assert seen == ["codex", "clea_local"]

    # Retrying the exact same unavailable adapter twice aborts with adapter_unavailable!
    seen.clear()
    planner_abort = TaskPlanner(
        registry=registry,
        provider=_ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id=f"ta{i}", name="run_shell_command", arguments={"adapter": "codex"}
                        ),
                    ),
                    StreamChunk(type="done"),
                ]
                for i in range(4)
            ],
            provider_name="openai_compat",
        ),
        max_steps=6,
    )
    res_abort = await planner_abort.run_task("retry unavailable adapter")
    assert res_abort.ok is False
    assert res_abort.abort_reason == "adapter_unavailable"
    assert seen == ["codex", "codex"]


@pytest.mark.asyncio
async def test_harness_engine_antigravity_fresh_resp_item_id_per_turn(tmp_path: Path) -> None:
    store = HarnessEventStore(db_path=tmp_path / "harness.db")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))

    class _FakeStdin:
        def __init__(self, stdout_reader: asyncio.StreamReader, done_ev: asyncio.Event) -> None:
            self._stdout = stdout_reader
            self._done_ev = done_ev
            self.turn_count = 0

        def write(self, data: bytes) -> None:
            text = data.decode("utf-8", errors="replace")
            if '"event": "user"' in text or '"event":"user"' in text:
                self.turn_count += 1
                n = self.turn_count
                self._stdout.feed_data(
                    (
                        json.dumps(
                            {
                                "event": "step_update",
                                "step_update": {
                                    "step_index": 1,
                                    "state": "DONE",
                                    "step_type": "agent_response",
                                    "text_delta": f"Reply turn {n}",
                                },
                            }
                        )
                        + "\n"
                        + json.dumps(
                            {
                                "event": "result",
                                "result": {
                                    "conversation_id": "conv-mt-1",
                                    "status": "SUCCESS",
                                    "response": f"Reply turn {n}",
                                    "num_turns": n,
                                },
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            self._stdout.feed_eof()
            self._done_ev.set()

    class _FakeMultiTurnProc:
        pid = 8888
        returncode: int | None = None

        def __init__(self) -> None:
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()
            self._done_ev = asyncio.Event()
            self.stdin = _FakeStdin(self.stdout, self._done_ev)

        async def wait(self) -> int:
            await self._done_ev.wait()
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            self.returncode = 0
            self._done_ev.set()

        def kill(self) -> None:
            self.returncode = -9
            self._done_ev.set()

    async def _spawn(*_args: Any, **_kw: Any) -> Any:
        return _FakeMultiTurnProc()

    engine = HarnessEngine(
        store=store,
        registry=registry,
        cli_spawn_process=_spawn,
        cli_which=lambda name: name,
    )
    try:
        from clea.core.protocol import HarnessRunCreateParams

        summary = await engine.create_run(
            HarnessRunCreateParams(goal="Turn 1 prompt", adapter="antigravity"),
            start_immediately=False,
        )
        active = engine._runs[summary.run_id]
        active.queued_cli_turns.append(("Turn 2 follow-up", []))
        await engine._execute_cli_run(active, prompt="Turn 1 prompt", attachments=[])

        snap = engine.run_snapshot(summary.run_id)
        assert snap is not None
        resp_items = [
            it for it in snap.items if it.kind == "summary" and it.item_id.startswith("resp-")
        ]
        assert len(resp_items) == 2
        assert resp_items[0].item_id != resp_items[1].item_id
        assert {it.text for it in resp_items} == {"Reply turn 1", "Reply turn 2"}
    finally:
        await engine.close()


def test_outcome_ledger_failed_subagent_summary_and_file_uri_browser_launch_and_direct_read_pivot(
    tmp_path: Path,
) -> None:
    # 1. Failed subagent with error summary / failed summary item MUST NOT count as gathered output
    ledger_fail = TurnOutcomeLedger()
    ledger_fail.record_attempt(
        call_id="sp1",
        tool="harness_spawn_agent",
        arguments={"goal": "Audit codebase"},
        raw_result={"ok": True, "run_id": "run-err-1", "adapter": "codex", "status": "running"},
        outcome="succeeded",
        is_mutating=True,
    )
    ledger_fail.record_attempt(
        call_id="rd1",
        tool="harness_read_agent",
        arguments={"run_id": "run-err-1"},
        raw_result={
            "ok": True,
            "run_id": "run-err-1",
            "status": "failed",
            "summary": "CLI process exited with code 1",
            "recent_items": [
                {"kind": "summary", "status": "failed", "text": "Turn failed (exit code 1)."}
            ],
        },
        outcome="succeeded",
        is_mutating=False,
    )
    assert ledger_fail.subagent_provenance_failed() is True
    gate = HonestOutcomeGateHook()
    ctx = HookContext(
        stage="on_run_complete",
        outcome_ledger=ledger_fail,
        summary="Here are the findings from the agent: all checks passed.",
    )
    gate(ctx)
    assert ctx.goal_verified is False
    assert "without producing any observed output" in ctx.summary

    # 2. Start-Process "file:///..." + inspect_screen cleanly supersedes failed open_url("file://")
    ledger_browser = TurnOutcomeLedger()
    ledger_browser.record_attempt(
        call_id="b1",
        tool="open_url",
        arguments={"url": "file:///C:/demo/page.html"},
        raw_result={"ok": False, "error": "file:// blocked"},
        outcome="failed",
        goal_verified=False,
        is_mutating=True,
    )
    ledger_browser.record_attempt(
        call_id="b2",
        tool="run_shell_command",
        arguments={"command": 'Start-Process "file:///C:/demo/page.html"'},
        raw_result={"ok": True, "exit_code": 0},
        outcome="succeeded",
        goal_verified=True,
        is_mutating=True,
    )
    ledger_browser.record_attempt(
        call_id="b3",
        tool="inspect_screen",
        arguments={},
        raw_result={"ok": True, "goal_verified": True},
        outcome="succeeded",
        goal_verified=True,
        is_mutating=False,
    )
    assert ledger_browser.unrecovered_failures(mutating_only=True) == []
    assert ledger_browser.nodes[0].superseded_by == "b3"

    # 3. Recoverable adapter_unavailable spawn failure superseded by direct read_file pivot
    ledger_pivot = TurnOutcomeLedger()
    ledger_pivot.record_attempt(
        call_id="p1",
        tool="harness_spawn_agent",
        arguments={"adapter": "claude_code", "goal": "Summarize README"},
        raw_result={"ok": False, "recoverable": True, "error": "adapter_unavailable"},
        outcome="failed",
        goal_verified=False,
        reason="adapter_unavailable",
        is_mutating=True,
    )
    ledger_pivot.record_attempt(
        call_id="p2",
        tool="read_file",
        arguments={"path": str(tmp_path / "README.md")},
        raw_result={"ok": True, "content": "# Clea"},
        outcome="succeeded",
        is_mutating=False,
    )
    assert ledger_pivot.unrecovered_failures(mutating_only=True) == []
    assert ledger_pivot.nodes[0].superseded_by == "p2"


def test_classify_write_os_error_locked_and_acl_denied(tmp_path: Path) -> None:
    from clea.tools.workspace_tools import _classify_write_os_error

    target = tmp_path / "normal.txt"
    target.write_text("hello", encoding="utf-8")

    lock_exc = OSError("sharing violation")
    lock_exc.winerror = 32  # type: ignore[attr-defined]
    code_locked, _ = _classify_write_os_error(target, lock_exc)
    assert code_locked == "file_locked"

    acl_exc = PermissionError("access denied")
    acl_exc.winerror = 5  # type: ignore[attr-defined]
    code_acl, _ = _classify_write_os_error(target, acl_exc)
    assert code_acl == "acl_denied"


# =========================================================================
# 9. Skeptical Review Regression Guards (PR A Hardening)
# =========================================================================


def test_cold_imports_have_zero_circular_import_crashes() -> None:
    """Cold importing memory/hooks modules must never crash with circular ImportError."""
    for mod in (
        "clea.core.hooks",
        "clea.memory.store",
        "clea.memory.retrieval",
        "clea.memory.consolidation",
    ):
        proc = subprocess.run(
            [sys.executable, "-c", f"import {mod}"],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        assert proc.returncode == 0, f"Cold import failed for {mod}: {proc.stderr}"


def test_outcome_ledger_rejects_cross_dir_substring_and_unrelated_shell_supersession() -> None:
    from clea.core.hooks import _targets_match

    # Distinct absolute paths sharing a basename and prefix/substring collisions must NEVER match.
    assert _targets_match("C:/repo/a/index.html", "C:/repo/b/index.html") is False
    assert _targets_match("C:/repo/app.py", "C:/repo/app.py.bak") is False
    assert _targets_match("C:/repo/foo", "C:/repo/foobar.txt") is False
    assert _targets_match("C:/repo/a/index.html", "index.html") is True
    assert _targets_match("C:/repo/a/index.html", "a/index.html") is True

    # Unrelated `python --version` + `read_file` must NOT supersede a failed `write_file`.
    ledger = TurnOutcomeLedger()
    ledger.record_attempt(
        call_id="w1",
        tool="write_file",
        arguments={"path": "C:/repo/report.txt", "content": "updated"},
        outcome="failed",
        goal_verified=False,
        reason="write_failed",
        is_mutating=True,
    )
    ledger.record_attempt(
        call_id="sh1",
        tool="run_shell_command",
        arguments={"command": "python --version"},
        outcome="succeeded",
        goal_verified=True,
        is_mutating=True,
    )
    ledger.record_attempt(
        call_id="r1",
        tool="read_file",
        arguments={"path": "C:/repo/report.txt"},
        outcome="succeeded",
        goal_verified=True,
        is_mutating=False,
    )
    assert len(ledger.unrecovered_failures(mutating_only=True)) == 1
    assert ledger.nodes[0].superseded_by is None

    # Contradictory failure+claim and passive-voice claims are caught while honest text passes.
    assert (
        looks_like_unverified_success_claim(
            "open_url failed, so I have verified the page renders cleanly!"
        )
        is True
    )
    assert looks_like_unverified_success_claim("The file has been saved and updated.") is True
    assert looks_like_unverified_success_claim("The page is now open in Chrome.") is True
    assert (
        looks_like_unverified_success_claim(
            "The agent failed, and I found that the codebase has 3 layers.",
            strict_provenance=True,
        )
        is True
    )
    assert (
        looks_like_unverified_success_claim(
            "The file has not been updated because permission was denied."
        )
        is False
    )
    assert (
        looks_like_unverified_success_claim("I confirmed that write_file failed with WinError 5.")
        is False
    )


@pytest.mark.asyncio
async def test_identical_args_ab_ab_and_aaa_loops_and_self_only_adapter_abort(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    registry.register(
        name="tool_a",
        description="Fails A",
        input_schema={"type": "object", "properties": {"x": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda x="": {"ok": False, "error": f"boom_a {x}"},
    )
    registry.register(
        name="tool_b",
        description="Fails B",
        input_schema={"type": "object", "properties": {"y": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda y="": {"ok": False, "error": f"boom_b {y}"},
    )
    registry.register(
        name="harness_spawn_agent",
        description="Spawn",
        input_schema={"type": "object", "properties": {"adapter": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda adapter="codex": {
            "ok": False,
            "recoverable": True,
            "error": "adapter_unavailable",
            "adapter": adapter,
            "available_adapters": [adapter],
        },
    )
    try:
        # Identical-arg A(1)->B(2)->A(1)->B(2)->A(1) must abort on call #5 (never spin to 8/35).
        turns_ab = [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id=f"ab-{i}",
                        name="tool_a" if i % 2 == 0 else "tool_b",
                        arguments={"x": "1"} if i % 2 == 0 else {"y": "2"},
                    ),
                ),
                StreamChunk(type="done"),
            ]
            for i in range(10)
        ]
        llm_ab = _ScriptedProvider(turns_ab)
        agent_ab = AgentLoop(
            provider=llm_ab,
            registry=registry,
            memory=memory,
            max_tool_rounds=8,
            dynamic_tools=False,
        )
        reply_ab = await agent_ab.run_turn(session=Session(id="s-ab-ident"), user_text="loop")
        assert llm_ab.calls == 5
        assert "circuit breaker" in reply_ab.lower()

        # Identical-arg A(1) ignoring blocked_repeated_failure aborts on call #4.
        turns_aa = [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id=f"aa-{i}", name="tool_a", arguments={"x": "1"}),
                ),
                StreamChunk(type="done"),
            ]
            for i in range(10)
        ]
        llm_aa = _ScriptedProvider(turns_aa)
        agent_aa = AgentLoop(
            provider=llm_aa,
            registry=registry,
            memory=memory,
            max_tool_rounds=8,
            dynamic_tools=False,
        )
        reply_aa = await agent_aa.run_turn(session=Session(id="s-aa-ident"), user_text="loop")
        assert llm_aa.calls == 4
        assert "circuit breaker" in reply_aa.lower()

        # Self-only available_adapters=["codex"] means zero real alternatives -> strike 1 abort.
        llm_self = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="self-1",
                            name="harness_spawn_agent",
                            arguments={"adapter": "codex"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [StreamChunk(type="text_delta", text="should not run"), StreamChunk(type="done")],
            ]
        )
        agent_self = AgentLoop(
            provider=llm_self,
            registry=registry,
            memory=memory,
            max_tool_rounds=5,
            dynamic_tools=False,
        )
        reply_self = await agent_self.run_turn(session=Session(id="s-self"), user_text="spawn")
        assert llm_self.calls == 1
        assert "no alternative adapters" in reply_self.lower()

        # TaskPlanner also aborts on strike 1 when available_adapters only lists the broken adapter.
        tp_reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "tp_audit.jsonl"))
        tp_reg.register(
            name="run_shell_command",
            description="Spawn stub",
            input_schema={"type": "object", "properties": {"adapter": {"type": "string"}}},
            risk_level=RiskLevel.READ_ONLY,
            handler=lambda adapter="codex": {
                "ok": False,
                "recoverable": True,
                "error": "adapter_unavailable",
                "adapter": adapter,
                "available_adapters": [adapter],
            },
        )
        planner = TaskPlanner(
            registry=tp_reg,
            provider=_ScriptedProvider(
                [
                    [
                        StreamChunk(
                            type="tool_call",
                            tool_call=ToolCall(
                                id="tp-self-1",
                                name="run_shell_command",
                                arguments={"adapter": "codex"},
                            ),
                        ),
                        StreamChunk(type="done"),
                    ],
                    [StreamChunk(type="text_delta", text="nope"), StreamChunk(type="done")],
                ]
            ),
            permission_mode=RuntimePermissionMode.AUTO_SAFE,
            max_steps=4,
        )
        tp_res = await planner.run_task("spawn agent")
        assert tp_res.ok is False
        assert tp_res.abort_reason == "adapter_unavailable"
        assert tp_res.steps_taken == 1
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_single_turn_emergency_compaction_and_partial_mutation_jsonl_sync(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    registry.register(
        name="big_read",
        description="Large output",
        input_schema={"type": "object", "properties": {"i": {"type": "integer"}}},
        risk_level=RiskLevel.READ_ONLY,
        handler=lambda i=0: {"ok": True, "data": "X" * 5000, "idx": i},
    )
    registry.register(
        name="mut_op",
        description="Mutate",
        input_schema={"type": "object", "properties": {}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda: {"ok": True},
    )
    try:
        # 1. Single active turn with 8 huge tool outputs compacts earlier tool rounds cleanly.
        turns_big = [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id=f"big-{i}", name="big_read", arguments={"i": i}),
                ),
                StreamChunk(type="done"),
            ]
            for i in range(8)
        ] + [[StreamChunk(type="text_delta", text="All 8 reads done."), StreamChunk(type="done")]]
        llm_big = _ScriptedProvider(turns_big, provider_name="gemini")
        router = ModelRouter(
            routing_mode="cloud",
            max_input_tokens_per_run=2500,
            daily_token_budget=100_000,
        )
        agent_big = AgentLoop(
            provider=llm_big,
            registry=registry,
            memory=memory,
            router=router,
            max_tool_rounds=10,
            dynamic_tools=False,
        )
        reply_big = await agent_big.run_turn(session=Session(id="s-big-1turn"), user_text="read")
        assert reply_big == "All 8 reads done."

        # 2. Crash after a mutating tool syncs the partial turn to the JSONL transcript.
        class _CrashOnSecondHop(LLMProvider):
            provider_name = "fake"
            model_name = "fake"

            def __init__(self) -> None:
                self.calls = 0

            async def stream_turn(
                self,
                *,
                messages: list[Message],
                tools: list[Any],
                system_prompt: str,
            ) -> AsyncIterator[StreamChunk]:
                self.calls += 1
                if self.calls == 1:
                    yield StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(id="mut-1", name="mut_op", arguments={}),
                    )
                    yield StreamChunk(type="done")
                else:
                    raise RuntimeError("upstream_crash_after_mutation")

        agent_crash = AgentLoop(
            provider=_CrashOnSecondHop(),
            registry=registry,
            memory=memory,
            dynamic_tools=False,
        )
        sess_crash = Session(id="s-crash-sync")
        with pytest.raises(RuntimeError, match="upstream_crash_after_mutation"):
            await agent_crash.run_turn(session=sess_crash, user_text="apply change")
        transcript = memory.get_transcript("s-crash-sync")
        assert transcript is not None
        assert any("Turn ended early" in str(m.get("text") or "") for m in transcript["messages"])
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_consolidation_max_workers_concurrent_state_atomicity(tmp_path: Path) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    try:
        for sid in ("conc-a", "conc-b"):
            memory.append_daily_turn(session_id=sid, user_text="u1", assistant_text="a1")
            memory.append_daily_turn(session_id=sid, user_text="u2", assistant_text="a2")

        class _SlowOfflineLocal(LLMProvider):
            provider_name = "openai_compat"
            model_name = "qwen3.5:4b"
            base_url = "http://127.0.0.1:11434/v1"

            async def stream_turn(
                self,
                *,
                messages: list[Message],
                tools: list[Any],
                system_prompt: str,
            ) -> AsyncIterator[StreamChunk]:
                await asyncio.sleep(0.03)
                raise RuntimeError("Local planner endpoint unreachable (ConnectionRefusedError)")
                yield  # pragma: no cover

        cache = OllamaHealthCache()
        mgr = ConsolidationManager(
            memory=memory,
            provider=_SlowOfflineLocal(),
            max_workers=2,
            health_cache=cache,
        )
        orig_save = mgr.save_state

        def _slow_save(state_obj: dict[str, Any]) -> None:
            time.sleep(0.04)
            orig_save(state_obj)

        mgr.save_state = _slow_save  # type: ignore[method-assign]
        await mgr.run_crash_recovery(ignore_backoff=True)

        st_sessions = mgr.load_state()["sessions"]
        pend_sessions = mgr.load_pending()["sessions"]
        assert st_sessions["conc-a"]["status"] == "deferred_ollama_offline"
        assert st_sessions["conc-b"]["status"] == "deferred_ollama_offline"
        assert pend_sessions["conc-a"]["status"] == "deferred_ollama_offline"
        assert pend_sessions["conc-b"]["status"] == "deferred_ollama_offline"
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_dynamic_risk_level_on_tool_call_started_and_agy_extended_efforts(
    tmp_path: Path,
) -> None:
    from clea.harness.cli_runner import build_antigravity_flags
    from clea.tools.system_controls import register_system_control_tools

    # agy --help supports none|low|medium|high|xhigh|max
    for eff in ("none", "low", "medium", "high", "xhigh", "max"):
        flags = build_antigravity_flags(effort=eff)
        assert "--effort" in flags and eff in flags

    # Dynamic risk level surfaces on AgentLoop._tool_risk_level (and ToolCallStartedEvent)
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    register_system_control_tools(registry)
    try:
        agent = AgentLoop(provider=_ScriptedProvider([]), registry=registry, memory=memory)
        assert (
            agent._tool_risk_level("system_diagnostics", {"kill_port_process": True, "port": 8080})
            == "destructive"
        )
        assert (
            agent._tool_risk_level("system_diagnostics", {"kill_port_process": False})
            == "read_only"
        )
    finally:
        memory.close()
