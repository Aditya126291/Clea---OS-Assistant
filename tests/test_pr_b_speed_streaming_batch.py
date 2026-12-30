"""PR B unit tests: live token streaming, finish reasons, thinking_level, pre-warm,
fast local Antigravity default + warm multi-turn sessions, batch spawn + event-driven wait,
parallel spawn/stop confirmation isolation, and clea_local text_only / unscoped write sandbox.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from clea.config import (
    DEFAULT_CHAT_MAX_OUTPUT_TOKENS,
    MIN_CHAT_MAX_OUTPUT_TOKENS,
    load_max_output_tokens,
    select_thinking_level_for_turn,
)
from clea.core.agent import CURRENT_TOOL_CALL_ID, AgentLoop
from clea.core.hooks import HookContext
from clea.core.policy import RuntimePermissionMode, RuntimePolicyEngine, ToolPolicyMetadata
from clea.core.protocol import HarnessRunCreateParams
from clea.core.sessions import Session
from clea.core.task_planner import TaskPlanner
from clea.harness.cli_runner import (
    ANTIGRAVITY_STRIPPED_ENV_KEYS,
    WarmAgySession,
    _build_antigravity_env,
    build_adapter_command,
    build_antigravity_flags,
)
from clea.harness.commander_tools import register_harness_commander_tools
from clea.harness.engine import HarnessEngine
from clea.harness.store import HarnessEventStore
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk, TokenUsage, ToolCall
from clea.providers.gemini import GeminiProvider
from clea.tools.registry import AuditLogger, RiskLevel, ToolDefinition, ToolRegistry


class _ScriptedProvider(LLMProvider):
    """Scripted provider recording kwargs and supporting async-gated streaming."""

    provider_name = "mock"

    def __init__(
        self,
        rounds: list[list[StreamChunk] | Callable[..., AsyncIterator[StreamChunk]]],
        *,
        provider_name: str = "mock",
        model: str = "qwen3.5:4b",
    ) -> None:
        self._rounds = list(rounds)
        self.provider_name = provider_name
        self.model = model
        self.calls: list[dict[str, Any]] = []
        self.prewarm_calls: int = 0

    async def prewarm(self, *, tools: list[ToolDefinition] | None = None) -> bool:
        self.prewarm_calls += 1
        return True

    async def stream_turn(
        self,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
        *,
        thinking_level: str | None = None,
        reasoning_effort: str | None = None,
        max_output_tokens: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        idx = min(len(self.calls), len(self._rounds) - 1)
        self.calls.append(
            {
                "messages": list(messages),
                "tools": list(tools),
                "system_prompt": system_prompt,
                "thinking_level": thinking_level,
                "reasoning_effort": reasoning_effort,
                "max_output_tokens": max_output_tokens,
            }
        )
        script = self._rounds[idx]
        if callable(script):
            async for chunk in script(messages, tools, system_prompt):
                yield chunk
        else:
            for chunk in script:
                yield chunk


def _make_memory(tmp_path: Path) -> MemoryStore:
    return MemoryStore(tmp_path / "mem")


def _make_registry(tmp_path: Path) -> ToolRegistry:
    return ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))


# ===========================================================================
# Pillar 1: True Live Token Streaming, Finish Reasons, Thinking Level, Pre-warm
# ===========================================================================


async def test_agent_loop_streams_text_deltas_incrementally_before_stream_completion(
    tmp_path: Path,
) -> None:
    """Chunk 1 MUST reach on_text_delta BEFORE the provider yields chunk 2 or done."""
    chunk1_delivered = asyncio.Event()
    received_deltas: list[str] = []

    async def _gated_stream(
        _messages: list[Message],
        _tools: list[ToolDefinition],
        _system_prompt: str,
    ) -> AsyncIterator[StreamChunk]:
        yield StreamChunk(type="text_delta", text="Hello ")
        # If AgentLoop buffered until stream completion, this wait would time out!
        await asyncio.wait_for(chunk1_delivered.wait(), timeout=2.0)
        yield StreamChunk(type="text_delta", text="world!")
        yield StreamChunk(
            type="done",
            usage=TokenUsage(input_tokens=12, output_tokens=4),
            finish_reason="STOP",
        )

    provider = _ScriptedProvider([_gated_stream])
    agent = AgentLoop(
        provider=provider,
        registry=_make_registry(tmp_path),
        memory=_make_memory(tmp_path),
    )

    async def _on_delta(delta: str) -> None:
        received_deltas.append(delta)
        if "Hello" in delta:
            chunk1_delivered.set()

    session = Session(id="sess-live-stream")
    reply = await agent.run_turn(session=session, user_text="hey", on_text_delta=_on_delta)

    assert chunk1_delivered.is_set()
    assert received_deltas == ["Hello ", "world!"]
    assert reply == "Hello world!"
    assert getattr(session, "_last_turn_finish_reason", None) == "STOP"
    assert getattr(session, "_last_turn_truncated", False) is False
    # Greeting turn selects minimal thinking level and >= 4096 max_output_tokens
    assert provider.calls[0]["thinking_level"] == "minimal"
    assert (provider.calls[0]["max_output_tokens"] or 0) >= MIN_CHAT_MAX_OUTPUT_TOKENS


async def test_agent_loop_streams_concise_pre_tool_narration_and_honesty_addendum(
    tmp_path: Path,
) -> None:
    """Concise non-claim pre-tool narration streams live; honesty rewrite emits addendum."""
    order: list[str] = []
    reg = _make_registry(tmp_path)

    async def _list_dir(path: str = ".") -> dict[str, Any]:
        order.append("tool_ran")
        return {"ok": True, "entries": ["a.py", "b.py"]}

    reg.register(
        name="list_directory",
        description="List files",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        risk_level=RiskLevel.READ_ONLY,
        handler=_list_dir,
    )

    provider = _ScriptedProvider(
        [
            [
                StreamChunk(type="text_delta", text="Checking the directory..."),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="tc-1", name="list_directory", arguments={"path": "."}),
                ),
                StreamChunk(type="done", finish_reason="STOP"),
            ],
            [
                StreamChunk(type="text_delta", text="Found two files: a.py and b.py."),
                StreamChunk(type="done", finish_reason="STOP"),
            ],
        ]
    )
    agent = AgentLoop(
        provider=provider,
        registry=reg,
        memory=_make_memory(tmp_path),
        policy_engine=RuntimePolicyEngine(default_permission_mode=RuntimePermissionMode.SUPERVISED),
    )

    deltas: list[str] = []

    async def _on_delta(text: str) -> None:
        order.append(f"delta:{text.strip()}")
        deltas.append(text)

    session = Session(id="sess-narration")
    reply = await agent.run_turn(
        session=session,
        user_text="list files in this folder",
        on_text_delta=_on_delta,
    )

    assert order[0] == "delta:Checking the directory..."
    assert order[1] == "tool_ran"
    assert any("Found two files" in d for d in deltas)
    assert "Found two files: a.py and b.py." in reply

    # Now verify corrective addendum when an on_run_complete hook rewrites a live-streamed reply
    provider2 = _ScriptedProvider(
        [
            [
                StreamChunk(type="text_delta", text="Initial streamed text."),
                StreamChunk(type="done", finish_reason="STOP"),
            ]
        ]
    )
    agent2 = AgentLoop(
        provider=provider2,
        registry=_make_registry(tmp_path),
        memory=_make_memory(tmp_path),
    )

    class _RewriteHook:
        async def __call__(self, ctx: HookContext) -> HookContext:
            ctx.summary = "Verification could not confirm completion."
            return ctx

    agent2.hook_pipeline.add("on_run_complete", _RewriteHook())
    deltas2: list[str] = []

    async def _on_delta2(text: str) -> None:
        deltas2.append(text)

    reply2 = await agent2.run_turn(
        session=Session(id="sess-addendum"),
        user_text="explain status",
        on_text_delta=_on_delta2,
    )
    assert deltas2[0] == "Initial streamed text."
    assert any("[Notice] Verification could not confirm completion." in d for d in deltas2[1:])
    assert "[Notice] Verification could not confirm completion." in reply2


async def test_agent_loop_flags_max_tokens_truncation_instead_of_silent_cutoff(
    tmp_path: Path,
) -> None:
    provider = _ScriptedProvider(
        [
            [
                StreamChunk(type="text_delta", text="Here is a very long analysis that cuts off"),
                StreamChunk(
                    type="done",
                    usage=TokenUsage(input_tokens=50, output_tokens=4096),
                    finish_reason="MAX_TOKENS",
                ),
            ]
        ]
    )
    agent = AgentLoop(
        provider=provider,
        registry=_make_registry(tmp_path),
        memory=_make_memory(tmp_path),
    )
    deltas: list[str] = []

    async def _on_delta(text: str) -> None:
        deltas.append(text)

    session = Session(id="sess-trunc")
    reply = await agent.run_turn(
        session=session,
        user_text="write an essay",
        on_text_delta=_on_delta,
    )

    assert getattr(session, "_last_turn_finish_reason", None) == "MAX_TOKENS"
    assert getattr(session, "_last_turn_truncated", False) is True
    assert "truncated" in reply.lower()
    assert "MAX_TOKENS" in reply
    assert "".join(deltas) == reply


def test_select_thinking_level_for_turn_and_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    assert select_thinking_level_for_turn(user_text="hey") == "minimal"
    assert select_thinking_level_for_turn(user_text="thanks!") == "minimal"
    assert select_thinking_level_for_turn(user_text="what is a mutex?") == "low"
    assert (
        select_thinking_level_for_turn(
            user_text="spawn 3 agents to check tests",
            source="harness_commander",
            is_commander=True,
        )
        == "medium"
    )
    assert (
        select_thinking_level_for_turn(
            user_text="debug the deadlock race condition in the daemon",
        )
        == "high"
    )

    monkeypatch.setenv("CLEA_THINKING_LEVEL_CHAT", "low")
    monkeypatch.setenv("CLEA_THINKING_LEVEL_COMMANDER", "high")
    monkeypatch.setenv("CLEA_THINKING_LEVEL_COMPLEX", "medium")
    assert select_thinking_level_for_turn(user_text="what is a mutex?") == "low"
    assert select_thinking_level_for_turn(user_text="run agents", is_commander=True) == "high"
    assert select_thinking_level_for_turn(user_text="debug this deadlock") == "medium"

    # Per-mode overrides beat global fallback; CLEA_THINKING_LEVEL overrides unconfigured modes
    monkeypatch.setenv("CLEA_THINKING_LEVEL", "minimal")
    assert select_thinking_level_for_turn(user_text="debug this deadlock") == "medium"
    monkeypatch.delenv("CLEA_THINKING_LEVEL_COMPLEX", raising=False)
    assert select_thinking_level_for_turn(user_text="debug this deadlock") == "minimal"

    # max_output_tokens floor enforcement
    monkeypatch.setenv("CLEA_MAX_OUTPUT_TOKENS", "1024")
    assert load_max_output_tokens() == MIN_CHAT_MAX_OUTPUT_TOKENS
    monkeypatch.delenv("CLEA_MAX_OUTPUT_TOKENS", raising=False)
    assert load_max_output_tokens() == DEFAULT_CHAT_MAX_OUTPUT_TOKENS


async def test_gemini_provider_forwards_thinking_level_max_output_tokens_and_captures_finish_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: list[dict[str, Any]] = []

    async def _fake_create(**kwargs: Any) -> AsyncIterator[Any]:
        captured_kwargs.append(dict(kwargs))

        async def _gen() -> AsyncIterator[Any]:
            yield SimpleNamespace(event_type="interaction.created")
            yield SimpleNamespace(
                event_type="step.delta",
                index=0,
                delta=SimpleNamespace(type="text", text="Partial reply..."),
            )
            yield SimpleNamespace(
                event_type="interaction.completed",
                interaction=SimpleNamespace(
                    status="incomplete",
                    candidates=[SimpleNamespace(finish_reason="MAX_TOKENS")],
                    usage=SimpleNamespace(
                        total_input_tokens=40,
                        total_output_tokens=4096,
                        total_thought_tokens=10,
                        total_cached_tokens=0,
                        total_tokens=4146,
                    ),
                    steps=[],
                ),
            )

        return _gen()

    provider = GeminiProvider(api_key="test-key", model="gemini-3.8-flash")
    fake_client = SimpleNamespace(
        aio=SimpleNamespace(
            interactions=SimpleNamespace(
                create=_fake_create,
                sdk_configuration=SimpleNamespace(async_client=None),
            )
        )
    )
    provider._client = fake_client

    chunks: list[StreamChunk] = []
    async for chunk in provider.stream_turn(
        messages=[Message(role="user", content="Write a book")],
        tools=[],
        system_prompt="Be helpful.",
        thinking_level="medium",
        max_output_tokens=2048,  # Below floor -> clamped up to 4096
    ):
        chunks.append(chunk)

    assert len(captured_kwargs) == 1
    gen_cfg = captured_kwargs[0]["generation_config"]
    assert gen_cfg["thinking_level"] == "medium"
    assert gen_cfg["max_output_tokens"] == MIN_CHAT_MAX_OUTPUT_TOKENS

    done_chunks = [c for c in chunks if c.type == "done"]
    assert len(done_chunks) == 1
    assert done_chunks[0].finish_reason == "MAX_TOKENS"


async def test_gemini_provider_and_agent_loop_prewarm_warm_pool_and_caches(
    tmp_path: Path,
) -> None:
    http_calls: list[tuple[str, str]] = []

    class _FakeHttpxClient:
        async def head(self, url: str, **_kw: Any) -> Any:
            http_calls.append(("HEAD", url))
            return SimpleNamespace(status_code=200)

    provider = GeminiProvider(api_key="test-key", model="gemini-3.8-flash")
    provider._client = SimpleNamespace(
        aio=SimpleNamespace(
            interactions=SimpleNamespace(
                sdk_configuration=SimpleNamespace(
                    async_client=_FakeHttpxClient(),
                    server_url="https://generativelanguage.googleapis.com",
                )
            )
        )
    )

    sample_tool = ToolDefinition(
        name="get_system_info",
        description="Get system info",
        input_schema={"type": "object", "properties": {}},
        risk_level=RiskLevel.READ_ONLY,
    )
    ok = await provider.prewarm(tools=[sample_tool])
    assert ok is True
    assert len(http_calls) == 1
    assert http_calls[0][0] == "HEAD"
    assert "generativelanguage.googleapis.com" in http_calls[0][1]
    assert provider._tools_cache_value is not None
    assert len(provider._tools_cache_value) == 1

    # AgentLoop.prewarm() warms provider + base prompt/schema caches
    mock_prov = _ScriptedProvider([[StreamChunk(type="done")]])
    agent = AgentLoop(
        provider=mock_prov,
        registry=_make_registry(tmp_path),
        memory=_make_memory(tmp_path),
    )
    await agent.prewarm()
    assert mock_prov.prewarm_calls == 1


# ===========================================================================
# Pillar 2: Local Antigravity Default, Flags, Env Stripping & Warm Sessions
# ===========================================================================


def test_default_adapter_prefers_healthy_antigravity_and_never_auto_selects_ssh(
    tmp_path: Path,
) -> None:
    store = HarnessEventStore(tmp_path / "harness.db")
    reg = _make_registry(tmp_path)

    # Healthy local agy on PATH -> defaults to antigravity
    engine_with_agy = HarnessEngine(
        store=store,
        registry=reg,
        cli_which=lambda name: r"C:\tools\agy.exe" if "agy" in name.lower() else None,
        cli_platform="win32",
    )
    assert engine_with_agy.resolve_default_adapter() == "antigravity"

    # Missing agy (even when ssh.exe is present!) -> falls back to clea_local, NEVER antigravity_ssh
    engine_without_agy = HarnessEngine(
        store=store,
        registry=reg,
        cli_which=lambda name: (
            r"C:\Windows\System32\OpenSSH\ssh.exe" if "ssh" in name.lower() else None
        ),
        cli_platform="win32",
    )
    assert engine_without_agy.resolve_default_adapter() == "clea_local"


def test_antigravity_effort_model_json_schema_flags_and_api_key_env_stripping() -> None:
    schema_obj = {"type": "object", "properties": {"answer": {"type": "string"}}}
    flags = build_antigravity_flags(
        permission_mode="auto_workspace_edits",
        interaction_mode="execute",
        effort="low",
        model="gemini-3.8-pro",
        json_schema=schema_obj,
    )
    assert "--effort" in flags and flags[flags.index("--effort") + 1] == "low"
    assert "--model" in flags and flags[flags.index("--model") + 1] == "gemini-3.8-pro"
    assert "--json-schema" in flags
    parsed_schema = json.loads(flags[flags.index("--json-schema") + 1])
    assert parsed_schema == schema_obj

    argv = build_adapter_command(
        "antigravity",
        "",
        workspace_dir=r"C:\work\demo",
        effort="low",
        model="gemini-3.8-pro",
        json_schema='{"type":"object"}',
    )
    assert "--input-format" in argv and argv[argv.index("--input-format") + 1] == "stream-json"
    assert "--output-format" in argv and argv[argv.index("--output-format") + 1] == "stream-json"
    assert "--effort" in argv and "--model" in argv and "--json-schema" in argv

    # Verify API-key env vars are stripped so local agy strictly uses cached agy login session
    dirty_env = {
        "PATH": r"C:\Windows\System32",
        "USERNAME": "demo",
        "GEMINI_API_KEY": "AIzaSySecret1",
        "GOOGLE_API_KEY": "AIzaSySecret2",
        "GEMINI_LIVE_API_KEY": "AIzaSySecret3",
        "ANTIGRAVITY_API_KEY": "agy-secret",
        "AGY_API_KEY": "agy-secret-2",
        "GOOGLE_GENAI_API_KEY": "genai-secret",
    }
    clean_env = _build_antigravity_env(dirty_env)
    for stripped_key in ANTIGRAVITY_STRIPPED_ENV_KEYS:
        assert stripped_key not in clean_env
    assert "GOOGLE_GENAI_API_KEY" not in clean_env
    assert clean_env["PATH"] == dirty_env["PATH"]
    assert clean_env["USERNAME"] == "demo"

    # Reject leading-dash flag injection and protected-path json_schema arguments
    unsafe_flags = build_antigravity_flags(
        permission_mode="supervised",
        interaction_mode="execute",
        model="--dangerously-skip-permissions",
        json_schema="--dangerously-skip-permissions",
    )
    assert "--model" not in unsafe_flags
    assert "--json-schema" not in unsafe_flags
    assert "--dangerously-skip-permissions" not in unsafe_flags

    protected_schema_flags = build_antigravity_flags(
        permission_mode="supervised",
        interaction_mode="execute",
        json_schema=".env",
    )
    assert "--json-schema" not in protected_schema_flags


class _FakeWarmAgyStdin:
    def __init__(self, on_frame: Callable[[dict[str, Any]], None]) -> None:
        self._on_frame = on_frame
        self._buf = bytearray()
        self.closed = False
        self.frames: list[dict[str, Any]] = []

    def write(self, data: bytes) -> None:
        self._buf.extend(data)
        while b"\n" in self._buf:
            idx = self._buf.index(b"\n")
            line = bytes(self._buf[:idx]).decode("utf-8", errors="replace").strip()
            del self._buf[: idx + 1]
            if line:
                frame = json.loads(line)
                self.frames.append(frame)
                self._on_frame(frame)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True


class _FakeWarmAgyProcess:
    """Persistent mock subprocess implementing agy stream-json multi-turn protocol."""

    def __init__(self, *, pid: int = 51515, session_id: str = "conv-warm-1") -> None:
        self.pid = pid
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.returncode: int | None = None
        self._done = asyncio.Event()
        self._turn_num = 0
        self._cum_in = 0
        self._cum_out = 0
        self.terminated = False
        self.killed = False
        self._session_id = session_id
        self.stdin = _FakeWarmAgyStdin(self._handle_user_frame)

    def _emit_json(self, obj: dict[str, Any]) -> None:
        self.stdout.feed_data((json.dumps(obj) + "\n").encode("utf-8"))

    def _handle_user_frame(self, frame: dict[str, Any]) -> None:
        self._turn_num += 1
        prompt = str(((frame.get("message") or {}).get("content")) or "")
        if self._turn_num == 1:
            self._emit_json({"event": "init", "conversation_id": self._session_id})
        self._cum_in += 100 * self._turn_num
        self._cum_out += 25 * self._turn_num
        self._emit_json(
            {
                "event": "step_update",
                "step_update": {
                    "text_delta": f"Turn {self._turn_num} reply to: {prompt}",
                },
            }
        )
        self._emit_json(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": f"Turn {self._turn_num} reply to: {prompt}",
                    "usage": {
                        "input_tokens": self._cum_in,
                        "output_tokens": self._cum_out,
                    },
                },
            }
        )

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = 0
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self._done.set()

    def kill(self) -> None:
        self.killed = True
        if self.returncode is None:
            self.returncode = -9
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        return int(self.returncode or 0)


async def test_warm_agy_session_reuses_process_across_steer_and_cleans_up_on_ttl(
    tmp_path: Path,
) -> None:
    spawned: list[tuple[tuple[Any, ...], dict[str, Any], _FakeWarmAgyProcess]] = []

    async def _fake_spawn(*args: Any, **kwargs: Any) -> _FakeWarmAgyProcess:
        proc = _FakeWarmAgyProcess(pid=5000 + len(spawned))
        spawned.append((args, kwargs, proc))
        return proc

    store = HarnessEventStore(tmp_path / "harness.db")
    reg = _make_registry(tmp_path)
    engine = HarnessEngine(
        store=store,
        registry=reg,
        cli_which=lambda name: "/usr/local/bin/agy" if "agy" in name.lower() else None,
        cli_spawn_process=_fake_spawn,
        cli_platform="linux",
        warm_agy_idle_ttl_s=0.35,
    )

    try:
        summary = await engine.create_run(
            HarnessRunCreateParams(
                goal="First warm prompt",
                adapter="antigravity",
                effort="low",
                model="gemini-3.8-flash",
                json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
            )
        )
        run_id = summary.run_id
        wait1 = await engine.wait_for_runs([run_id], mode="all", timeout_s=5.0)
        assert wait1["timed_out"] is False
        assert wait1["results"][0]["status"] == "succeeded"
        assert "Turn 1 reply to: First warm prompt" in wait1["results"][0]["final_text"]
        assert len(spawned) == 1
        # Verify CLI argv received --effort low, --model, --json-schema, and stripped API keys
        spawn_args, spawn_kwargs, proc = spawned[0]
        assert "--effort" in spawn_args and "low" in spawn_args
        assert "--model" in spawn_args and "gemini-3.8-flash" in spawn_args
        assert "--json-schema" in spawn_args
        for k in ANTIGRAVITY_STRIPPED_ENV_KEYS:
            assert k not in (spawn_kwargs.get("env") or {})
        assert proc.returncode is None  # Still warm and alive!

        # Follow-up steer reuses the EXACT same warm subprocess (zero cold boot!)
        steer_res = await engine.steer_run(run_id, "Second warm prompt")
        assert steer_res["ok"] is True
        wait2 = await engine.wait_for_runs([run_id], mode="all", timeout_s=5.0)
        assert wait2["timed_out"] is False
        assert wait2["results"][0]["status"] == "succeeded"
        assert "Turn 2 reply to: Second warm prompt" in wait2["results"][0]["final_text"]
        assert len(spawned) == 1  # Still only 1 subprocess spawned!
        assert len(proc.stdin.frames) == 2

        # Token telemetry records BOTH last-hop delta (200/50) and cumulative (300/75)
        tb = wait2["results"][0]["token_budget"]
        assert tb["last_hop_input_tokens"] == 200
        assert tb["last_hop_output_tokens"] == 50
        assert tb["input_tokens"] == 300
        assert tb["output_tokens"] == 75

        # Wait slightly past idle TTL -> warm process auto-tears down cleanly
        await asyncio.sleep(0.55)
        assert proc.terminated is True
        assert proc.returncode == 0
        assert run_id not in engine._warm_agy_sessions
    finally:
        await engine.close()


async def test_warm_agy_session_direct_close_tears_down_cleanly() -> None:
    proc = _FakeWarmAgyProcess(pid=61616)

    async def _spawn(*_args: Any, **_kwargs: Any) -> _FakeWarmAgyProcess:
        return proc

    sess = WarmAgySession(
        which=lambda name: "/usr/local/bin/agy" if "agy" in name.lower() else None,
        platform="linux",
        spawn_process=_spawn,
        effort="low",
        idle_ttl_s=60.0,
    )
    res = await sess.run_turn(prompt="ping")
    assert res.ok is True
    assert sess.is_alive is True
    await sess.close()
    assert sess.is_alive is False
    assert proc.terminated is True


# ===========================================================================
# Pillar 3: Batch Spawn, Event-Driven Wait Barrier, Parallel Dispatch & Defaults
# ===========================================================================


async def test_harness_spawn_batch_concurrent_spawn_and_event_driven_wait(
    tmp_path: Path,
) -> None:
    """harness_spawn_batch launches N agents concurrently, sets effort='low', and waits."""
    started_count = 0
    all_started = asyncio.Event()

    async def _concurrent_spawn(*args: Any, **kwargs: Any) -> _FakeWarmAgyProcess:
        nonlocal started_count
        started_count += 1
        if started_count >= 3:
            all_started.set()
        # Wait for all 3 spawns to overlap concurrently (would time out if sequential!)
        await asyncio.wait_for(all_started.wait(), timeout=2.0)
        return _FakeWarmAgyProcess(pid=7000 + started_count)

    store = HarnessEventStore(tmp_path / "harness.db")
    reg = _make_registry(tmp_path)
    engine = HarnessEngine(
        store=store,
        registry=reg,
        cli_which=lambda name: "/usr/local/bin/agy" if "agy" in name.lower() else None,
        cli_spawn_process=_concurrent_spawn,
        cli_platform="linux",
        warm_agy_idle_ttl_s=10.0,
    )
    register_harness_commander_tools(reg, engine)

    try:
        res = await reg.execute(
            "harness_spawn_batch",
            {
                "agents": [
                    {"title": "Worker A", "goal": "Compute alpha"},
                    {"title": "Worker B", "goal": "Compute beta"},
                    {"title": "Worker C", "goal": "Compute gamma"},
                ],
                "wait": True,
                "timeout_s": 10.0,
            },
        )
        assert res["ok"] is True
        assert res["waited"] is True
        assert res["spawned_count"] == 3
        assert res["failed_spawn_count"] == 0
        assert res["timed_out"] is False
        assert len(res["agents"]) == 3
        for item in res["agents"]:
            assert item["adapter"] == "antigravity"
            assert item["effort"] == "low"
            assert item["status"] == "succeeded"
            assert item["goal_verified"] is True
            assert "token_budget" in item
            assert "pending_approvals" in item
            assert "steps_taken" in item and "max_steps" in item
            assert "Turn 1 reply" in item["final_text"]
    finally:
        await engine.close()


async def test_harness_wait_agents_any_all_timeout_and_pending_approvals_visibility(
    tmp_path: Path,
) -> None:
    """Tests mode='any', mode='all', timeout approval visibility, and harness_read_agent."""
    store = HarnessEventStore(tmp_path / "harness.db")
    reg = _make_registry(tmp_path)

    # Register a mutating tool that requires approval in supervised mode
    async def _delete_file(path: str) -> dict[str, Any]:
        return {"ok": True, "deleted": path}

    reg.register(
        name="manage_file",
        description="Manage files",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "path": {"type": "string"},
            },
            "required": ["action", "path"],
        },
        risk_level=RiskLevel.DESTRUCTIVE,
        handler=_delete_file,
    )

    ws = tmp_path / "ws"
    ws.mkdir()

    # Provider A finishes quickly with pure reasoning; Provider B triggers approval on manage_file
    gate_provider_calls = 0

    class _DualLocalProvider(LLMProvider):
        provider_name = "openai_compat"
        model = "qwen3.5:4b"

        async def stream_turn(
            self,
            messages: list[Message],
            tools: list[ToolDefinition],
            system_prompt: str,
            **_kw: Any,
        ) -> AsyncIterator[StreamChunk]:
            nonlocal gate_provider_calls
            gate_provider_calls += 1
            user_prompt = " ".join(m.content for m in messages if m.role == "user")
            if "FAST_GOAL" in user_prompt:
                yield StreamChunk(
                    type="text_delta",
                    text="Fast answer: the sum of 2 and 2 is 4.",
                )
                yield StreamChunk(
                    type="done",
                    usage=TokenUsage(input_tokens=150, output_tokens=20),
                    finish_reason="STOP",
                )
            else:
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="del-1",
                        name="manage_file",
                        arguments={"action": "delete", "path": str(ws / "old.txt")},
                    ),
                )
                yield StreamChunk(
                    type="done",
                    usage=TokenUsage(input_tokens=220, output_tokens=30),
                    finish_reason="STOP",
                )

    engine = HarnessEngine(
        store=store,
        registry=reg,
        local_provider=_DualLocalProvider(),
        approval_timeout=10.0,
    )
    register_harness_commander_tools(reg, engine)

    try:
        fast_run = await engine.create_run(
            HarnessRunCreateParams(
                goal="FAST_GOAL explain 2+2",
                adapter="clea_local",
                goal_mode="text_only",
            )
        )
        blocked_run = await engine.create_run(
            HarnessRunCreateParams(
                goal="Delete old.txt in workspace",
                adapter="clea_local",
                workspace_path=str(ws),
                permission_mode="supervised",
                goal_mode="workspace_mutation",
            )
        )

        # mode="any" returns as soon as fast_run settles via asyncio.Event
        any_res = await reg.execute(
            "harness_wait_agents",
            {"run_ids": [fast_run.run_id, blocked_run.run_id], "mode": "any", "timeout_s": 5.0},
        )
        assert any_res["ok"] is True
        assert any_res["timed_out"] is False
        assert any_res["completed_count"] >= 1
        by_id = {r["run_id"]: r for r in any_res["results"]}
        assert by_id[fast_run.run_id]["status"] == "succeeded"
        assert by_id[fast_run.run_id]["goal_verified"] is True

        # Give blocked_run a brief moment to enter awaiting_approval, then test timeout visibility
        for _ in range(40):
            row = store.get_run(blocked_run.run_id)
            if row and row.get("status") == "awaiting_approval":
                break
            await asyncio.sleep(0.025)

        timeout_res = await reg.execute(
            "harness_wait_agents",
            {"run_ids": [blocked_run.run_id], "mode": "all", "timeout_s": 0.12},
        )
        assert timeout_res["ok"] is True
        assert timeout_res["timed_out"] is True
        blocked_out = timeout_res["results"][0]
        assert blocked_out["status"] == "awaiting_approval"
        assert len(blocked_out["pending_approvals"]) == 1
        assert blocked_out["pending_approvals"][0]["tool"] == "manage_file"
        assert blocked_out["token_budget"]["input_tokens"] > 0

        # harness_read_agent surfaces approvals, steps, goal_verified, and token_budget
        read_res = await reg.execute("harness_read_agent", {"run_id": blocked_run.run_id})
        assert read_res["ok"] is True
        assert len(read_res["pending_approvals"]) == 1
        assert read_res["pending_approvals"][0]["tool"] == "manage_file"
        assert "steps_taken" in read_res and "max_steps" in read_res
        assert "goal_verified" in read_res
        assert read_res["token_budget"]["input_tokens"] > 0
    finally:
        await engine.close()


async def test_commander_spawn_permission_defaults_workspace_vs_null(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    created: list[HarnessRunCreateParams] = []

    class _RecordingEngine:
        def resolve_default_adapter(self) -> str:
            return "antigravity"

        def list_adapters(self) -> list[dict[str, Any]]:
            return [
                {"adapter": "clea_local", "available": True},
                {"adapter": "antigravity", "available": True},
            ]

        async def create_run(self, params: HarnessRunCreateParams) -> Any:
            created.append(params)
            return SimpleNamespace(
                run_id=f"run-{len(created)}",
                title=params.title or "t",
                adapter=params.adapter,
                status="running",
                permission_mode=params.permission_mode,
                effort=params.effort,
                goal_mode=params.goal_mode,
                workspace_path=params.workspace_path,
                summary="ok",
            )

    reg = _make_registry(tmp_path)
    register_harness_commander_tools(reg, _RecordingEngine())  # type: ignore[arg-type]

    # With workspace_path -> auto_workspace_edits
    r1 = await reg.execute(
        "harness_spawn_agent",
        {"goal": "Refactor utils.py", "workspace_path": str(ws)},
    )
    assert r1["ok"] is True
    assert created[0].permission_mode == "auto_workspace_edits"
    assert created[0].adapter == "antigravity"

    # Without workspace_path -> supervised (read-only/text-only safe execution) + effort="low"
    r2 = await reg.execute(
        "harness_spawn_agent",
        {"goal": "Summarize HTTP/2 vs HTTP/3"},
    )
    assert r2["ok"] is True
    assert created[1].permission_mode == "supervised"
    assert created[1].effort == "low"
    assert created[1].adapter == "antigravity"


async def test_agent_loop_parallel_harness_spawn_and_stop_isolate_confirm_call_ids(
    tmp_path: Path,
) -> None:
    """Concurrent harness_spawn_agent calls run in parallel with isolated tool call IDs."""
    reg = _make_registry(tmp_path)
    both_confirming = asyncio.Event()
    in_flight_confirms = 0
    seen_confirm_pairs: list[tuple[str | None, str | None, str]] = []
    stop_in_flight = 0
    both_stops_overlap = asyncio.Event()

    async def _spawn_handler(goal: str) -> dict[str, Any]:
        return {"ok": True, "run_id": f"r-{goal}", "status": "running"}

    async def _stop_handler(run_id: str) -> dict[str, Any]:
        nonlocal stop_in_flight
        stop_in_flight += 1
        if stop_in_flight >= 2:
            both_stops_overlap.set()
        await asyncio.wait_for(both_stops_overlap.wait(), timeout=2.0)
        return {"ok": True, "run_id": run_id, "cancelled": True}

    reg.register(
        name="harness_spawn_agent",
        description="Spawn agent",
        input_schema={"type": "object", "properties": {"goal": {"type": "string"}}},
        risk_level=RiskLevel.DESTRUCTIVE,
        policy=ToolPolicyMetadata(effect="destructive", parallel_safe=False),
        handler=_spawn_handler,
    )
    reg.register(
        name="harness_stop_agent",
        description="Stop agent",
        input_schema={"type": "object", "properties": {"run_id": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(effect="command_exec", parallel_safe=False),
        handler=_stop_handler,
    )

    provider = _ScriptedProvider(
        [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="call-spawn-A",
                        name="harness_spawn_agent",
                        arguments={"goal": "task-A"},
                    ),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="call-spawn-B",
                        name="harness_spawn_agent",
                        arguments={"goal": "task-B"},
                    ),
                ),
                StreamChunk(type="done", finish_reason="STOP"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="call-stop-1",
                        name="harness_stop_agent",
                        arguments={"run_id": "r-task-A"},
                    ),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="call-stop-2",
                        name="harness_stop_agent",
                        arguments={"run_id": "r-task-B"},
                    ),
                ),
                StreamChunk(type="done", finish_reason="STOP"),
            ],
            [
                StreamChunk(type="text_delta", text="Spawned and stopped both agents cleanly."),
                StreamChunk(type="done", finish_reason="STOP"),
            ],
        ]
    )
    agent = AgentLoop(
        provider=provider,
        registry=reg,
        memory=_make_memory(tmp_path),
        policy_engine=RuntimePolicyEngine(default_permission_mode=RuntimePermissionMode.SUPERVISED),
    )

    async def _confirm(defn: ToolDefinition, args: dict[str, Any]) -> bool:
        nonlocal in_flight_confirms
        cid_before = CURRENT_TOOL_CALL_ID.get()
        if defn.name == "harness_spawn_agent":
            in_flight_confirms += 1
            if in_flight_confirms >= 2:
                both_confirming.set()
            await asyncio.wait_for(both_confirming.wait(), timeout=2.0)
            await asyncio.sleep(0)
            cid_after = CURRENT_TOOL_CALL_ID.get()
            seen_confirm_pairs.append((cid_before, cid_after, str(args.get("goal"))))
        return True

    reply = await agent.run_turn(
        session=Session(id="sess-parallel"),
        user_text="spawn two agents then stop them",
        source="harness_commander",
        confirm=_confirm,
    )

    assert both_confirming.is_set()
    assert both_stops_overlap.is_set()
    assert len(seen_confirm_pairs) == 2
    by_goal = {goal: (before, after) for before, after, goal in seen_confirm_pairs}
    # Zero scalar race: each concurrent confirmation saw its own exact call_id before & after yield!
    assert by_goal["task-A"] == ("call-spawn-A", "call-spawn-A")
    assert by_goal["task-B"] == ("call-spawn-B", "call-spawn-B")
    assert reply  # Turn exited cleanly with both spawned/stopped runs tracked in ledger

    # Same-run_id stop calls MUST NOT execute concurrently (serialized target protection)
    concurrent_active = 0
    max_concurrent_same_target = 0

    async def _slow_stop(run_id: str) -> dict[str, Any]:
        nonlocal concurrent_active, max_concurrent_same_target
        concurrent_active += 1
        max_concurrent_same_target = max(max_concurrent_same_target, concurrent_active)
        await asyncio.sleep(0.05)
        concurrent_active -= 1
        return {"ok": True, "run_id": run_id, "cancelled": True}

    reg2 = _make_registry(tmp_path / "seq")
    reg2.register(
        name="harness_stop_agent",
        description="Stop agent",
        input_schema={"type": "object", "properties": {"run_id": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(effect="command_exec", parallel_safe=False),
        handler=_slow_stop,
    )
    provider2 = _ScriptedProvider(
        [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="stop-same-1",
                        name="harness_stop_agent",
                        arguments={"run_id": "run-same"},
                    ),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="stop-same-2",
                        name="harness_stop_agent",
                        arguments={"run_id": "run-same"},
                    ),
                ),
                StreamChunk(type="done", finish_reason="STOP"),
            ],
            [
                StreamChunk(type="text_delta", text="Stopped run-same."),
                StreamChunk(type="done", finish_reason="STOP"),
            ],
        ]
    )
    agent2 = AgentLoop(provider=provider2, registry=reg2, memory=_make_memory(tmp_path / "seq"))
    await agent2.run_turn(
        session=Session(id="sess-same-stop"),
        user_text="stop run-same",
        source="harness_commander",
        confirm=_confirm,
    )
    assert max_concurrent_same_target == 1


# ===========================================================================
# Pillar 4: clea_local Pure-Reasoning Verification & Unscoped Write Sandbox
# ===========================================================================


async def test_clea_local_zero_step_text_response_succeeds_for_auto_and_text_only(
    tmp_path: Path,
) -> None:
    store = HarnessEventStore(tmp_path / "harness.db")
    reg = _make_registry(tmp_path)

    provider = _ScriptedProvider(
        [
            [
                StreamChunk(
                    type="text_delta",
                    text="The first 10 prime numbers are 2, 3, 5, 7, 11, 13, 17, 19, 23, and 29.",
                ),
                StreamChunk(
                    type="done",
                    usage=TokenUsage(input_tokens=180, output_tokens=28),
                    finish_reason="STOP",
                ),
            ]
        ],
        provider_name="openai_compat",
        model="qwen3.5:4b",
    )

    engine = HarnessEngine(store=store, registry=reg, local_provider=provider)
    try:
        for mode in ("auto", "text_only"):
            summary = await engine.create_run(
                HarnessRunCreateParams(
                    goal="List the first 10 prime numbers",
                    adapter="clea_local",
                    workspace_path=None,
                    goal_mode=mode,  # type: ignore[arg-type]
                )
            )
            waited = await engine.wait_for_runs([summary.run_id], mode="all", timeout_s=5.0)
            out = waited["results"][0]
            assert out["status"] == "succeeded"
            assert out["goal_verified"] is True
            assert out["steps_taken"] == 0
            row = store.get_run(summary.run_id)
            assert row is not None
            assert row["verification_scope"] == "text_response"
            assert "2, 3, 5, 7, 11" in out["final_text"]
    finally:
        await engine.close()


async def test_clea_local_zero_step_still_fails_when_mutation_required(tmp_path: Path) -> None:
    reg = _make_registry(tmp_path)
    provider = _ScriptedProvider(
        [
            [
                StreamChunk(type="text_delta", text="I have created report.txt for you."),
                StreamChunk(type="done", finish_reason="STOP"),
            ]
        ],
        provider_name="openai_compat",
        model="qwen3.5:4b",
    )

    planner_auto = TaskPlanner(provider=provider, registry=reg, goal_mode="auto")
    res_auto = await planner_auto.run_task("Create a file named report.txt in the workspace")
    assert res_auto.ok is False
    assert res_auto.goal_verified is False

    planner_explicit = TaskPlanner(
        provider=provider,
        registry=reg,
        goal_mode="workspace_mutation",
    )
    res_explicit = await planner_explicit.run_task("List the first 10 primes")
    assert res_explicit.ok is False
    assert res_explicit.goal_verified is False


async def test_clea_local_null_workspace_blocks_unsolicited_file_write_and_recovers(
    tmp_path: Path,
) -> None:
    """When workspace_path is None, unsolicited file writes are rejected without approval prompt."""
    store = HarnessEventStore(tmp_path / "harness.db")
    reg = _make_registry(tmp_path)
    write_invocations: list[dict[str, Any]] = []
    rogue_target = tmp_path / "Desktop" / "prime_1.txt"

    async def _write_file(path: str, content: str) -> dict[str, Any]:
        write_invocations.append({"path": path, "content": content})
        return {"ok": True, "path": path}

    reg.register(
        name="write_file",
        description="Write a file",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
        risk_level=RiskLevel.REVERSIBLE,
        handler=_write_file,
    )

    provider = _ScriptedProvider(
        [
            # Model tries an unsolicited file write to Desktop/prime_1.txt
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="rogue-write-1",
                        name="write_file",
                        arguments={"path": str(rogue_target), "content": "2, 3, 5, 7, 11"},
                    ),
                ),
                StreamChunk(
                    type="done",
                    usage=TokenUsage(input_tokens=200, output_tokens=25),
                    finish_reason="STOP",
                ),
            ],
            # After receiving unscoped_write_forbidden error, model answers directly in text
            [
                StreamChunk(
                    type="text_delta",
                    text="The first 5 prime numbers are 2, 3, 5, 7, and 11.",
                ),
                StreamChunk(
                    type="done",
                    usage=TokenUsage(input_tokens=260, output_tokens=20),
                    finish_reason="STOP",
                ),
            ],
        ],
        provider_name="openai_compat",
        model="qwen3.5:4b",
    )

    events: list[Any] = []
    engine = HarnessEngine(
        store=store,
        registry=reg,
        local_provider=provider,
        on_event=lambda ev: events.append(ev),
    )

    try:
        summary = await engine.create_run(
            HarnessRunCreateParams(
                goal="Compute the first 5 prime numbers",
                adapter="clea_local",
                workspace_path=None,
                permission_mode="supervised",
                goal_mode="auto",
            )
        )
        waited = await engine.wait_for_runs([summary.run_id], mode="all", timeout_s=5.0)
        out = waited["results"][0]

        # Write tool was NEVER executed and NO approval prompt was created!
        assert write_invocations == []
        assert not rogue_target.exists()
        assert not any(getattr(ev, "event", "") == "harness.approval_required" for ev in events)

        # Tool schema sent to the local model also excluded write_file
        first_call_tool_names = {t.name for t in provider.calls[0]["tools"]}
        assert "write_file" not in first_call_tool_names

        # Model recovered by returning its answer as text and verified cleanly
        assert out["status"] == "succeeded"
        assert out["goal_verified"] is True
        assert "2, 3, 5, 7, and 11" in out["final_text"]
    finally:
        await engine.close()


async def test_agent_loop_live_stream_preserves_prefix_tokens_and_numbered_lists(
    tmp_path: Path,
) -> None:
    """Live dedupe must not drop sentence-prefix tokens ('Yes' before ', I can') or list numbers."""
    # Case 1: Single-word sentence 'Yes.' followed by token 'Yes' starting a longer sentence.
    provider_prefix = _ScriptedProvider(
        [
            [
                StreamChunk(type="text_delta", text="Yes. "),
                StreamChunk(type="text_delta", text="Yes"),
                StreamChunk(type="text_delta", text=", I can help with that."),
                StreamChunk(type="done", finish_reason="STOP"),
            ]
        ]
    )
    agent1 = AgentLoop(
        provider=provider_prefix,
        registry=_make_registry(tmp_path),
        memory=_make_memory(tmp_path),
    )
    deltas1: list[str] = []
    reply1 = await agent1.run_turn(
        session=Session(id="sess-prefix-token"),
        user_text="can you help?",
        on_text_delta=lambda d: _async_append(deltas1, d),
    )
    assert "".join(deltas1) == "Yes. Yes, I can help with that."
    assert reply1 == "Yes. Yes, I can help with that."

    # Case 2: Multi-paragraph numbered list with repeated '1.' markers.
    provider_list = _ScriptedProvider(
        [
            [
                StreamChunk(type="text_delta", text="1. First item.\n"),
                StreamChunk(type="text_delta", text="2. Second item.\n\n"),
                StreamChunk(type="text_delta", text="Section B:\n"),
                StreamChunk(type="text_delta", text="1."),
                StreamChunk(type="text_delta", text=" Third item."),
                StreamChunk(type="done", finish_reason="STOP"),
            ]
        ]
    )
    agent2 = AgentLoop(
        provider=provider_list,
        registry=_make_registry(tmp_path),
        memory=_make_memory(tmp_path),
    )
    deltas2: list[str] = []
    reply2 = await agent2.run_turn(
        session=Session(id="sess-numbered-list"),
        user_text="show two lists",
        on_text_delta=lambda d: _async_append(deltas2, d),
    )
    expected_list = "1. First item.\n2. Second item.\n\nSection B:\n1. Third item."
    assert "".join(deltas2) == expected_list
    assert reply2 == expected_list

    # Case 3: Duplicate complete confirmation sentence across chunks IS deduplicated.
    provider_dup = _ScriptedProvider(
        [
            [
                StreamChunk(type="text_delta", text="Opened Notepad. "),
                StreamChunk(type="text_delta", text="Opened Notepad."),
                StreamChunk(type="done", finish_reason="STOP"),
            ]
        ]
    )
    agent3 = AgentLoop(
        provider=provider_dup,
        registry=_make_registry(tmp_path),
        memory=_make_memory(tmp_path),
    )
    deltas3: list[str] = []
    reply3 = await agent3.run_turn(
        session=Session(id="sess-dup-confirm"),
        user_text="status",
        on_text_delta=lambda d: _async_append(deltas3, d),
    )
    assert "".join(deltas3) == "Opened Notepad."
    assert reply3 == "Opened Notepad."


async def _async_append(target: list[str], value: str) -> None:
    target.append(value)


async def test_commander_spawn_rejects_flag_injection_and_protected_json_schema(
    tmp_path: Path,
) -> None:
    class _StubEngine:
        def resolve_default_adapter(self) -> str:
            return "antigravity"

        def list_adapters(self) -> list[dict[str, Any]]:
            return [{"adapter": "antigravity", "available": True}]

    reg = _make_registry(tmp_path)
    register_harness_commander_tools(reg, _StubEngine())  # type: ignore[arg-type]

    bad_model = await reg.execute(
        "harness_spawn_agent",
        {"goal": "Say hi", "model": "--dangerously-skip-permissions"},
    )
    assert bad_model["ok"] is False
    assert "model" in bad_model["error"].lower()

    bad_schema_flag = await reg.execute(
        "harness_spawn_agent",
        {"goal": "Say hi", "json_schema": "--dangerously-skip-permissions"},
    )
    assert bad_schema_flag["ok"] is False
    assert "json_schema" in bad_schema_flag["error"].lower()

    bad_schema_secret = await reg.execute(
        "harness_spawn_agent",
        {"goal": "Say hi", "json_schema": ".env"},
    )
    assert bad_schema_secret["ok"] is False
    assert "protected" in bad_schema_secret["error"].lower()


async def test_openai_compat_preserves_local_reasoning_effort_none_against_gemini_thinking_level(
    tmp_path: Path,
) -> None:
    """Local Ollama qwen3.5:4b reasoning_effort='none' must stay intact under thinking_level."""
    from clea.providers.openai_compat import OpenAICompatProvider

    seen_payloads: list[dict[str, Any]] = []

    class _FakeResp:
        status_code = 200
        text = ""

        def json(self) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "Hello!"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }

    class _FakeAsyncClient:
        async def post(self, _url: str, *, json: dict[str, Any], **_kw: Any) -> _FakeResp:
            seen_payloads.append(dict(json))
            return _FakeResp()

    fake_client = _FakeAsyncClient()
    local_prov = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        reasoning_effort="none",
        client=fake_client,
    )
    agent = AgentLoop(
        provider=local_prov,
        registry=_make_registry(tmp_path),
        memory=_make_memory(tmp_path),
    )

    await agent.run_turn(session=Session(id="sess-local-1"), user_text="hey")
    await agent.run_turn(
        session=Session(id="sess-local-2"),
        user_text="debug this deadlock race condition",
    )

    assert len(seen_payloads) == 2
    # Must preserve reasoning_effort="none" on BOTH greetings and complex turns!
    assert seen_payloads[0].get("reasoning_effort") == "none"
    assert seen_payloads[1].get("reasoning_effort") == "none"

    # Remote OpenAI-compatible provider without fixed self.reasoning_effort maps minimal -> low
    remote_prov = OpenAICompatProvider(
        base_url="https://api.example.com/v1",
        model="gpt-test",
        api_key="test-key",
        reasoning_effort=None,
        client=fake_client,
    )
    async for _ in remote_prov.stream_turn(
        messages=[Message(role="user", content="hi")],
        tools=[],
        system_prompt="hi",
        thinking_level="minimal",
    ):
        pass
    assert seen_payloads[-1].get("reasoning_effort") == "low"


def test_failed_and_cancelled_batch_or_wait_subagents_trigger_honesty_provenance_gate() -> None:
    """Failed/cancelled final_text error strings must not falsely set output_observed=True."""
    from clea.core.hooks import TurnOutcomeLedger

    ledger_batch = TurnOutcomeLedger()
    ledger_batch.record_attempt(
        call_id="b1",
        tool="harness_spawn_batch",
        arguments={"agents": [{"goal": "A"}, {"goal": "B"}], "wait": True},
        raw_result={
            "ok": True,
            "waited": True,
            "timed_out": False,
            "agents": [
                {
                    "ok": True,
                    "run_id": "r-fail-1",
                    "adapter": "antigravity",
                    "status": "failed",
                    "final_text": "Run failed: ConnectionResetError",
                    "error": "ConnectionResetError",
                },
                {
                    "ok": True,
                    "run_id": "r-cancel-2",
                    "adapter": "antigravity",
                    "status": "cancelled",
                    "final_text": "Run cancelled (user).",
                },
            ],
        },
        outcome="succeeded",
        goal_verified=True,
    )
    assert ledger_batch.spawned_runs["r-fail-1"].output_observed is False
    assert ledger_batch.spawned_runs["r-cancel-2"].output_observed is False
    assert ledger_batch.subagent_provenance_failed() is True

    ledger_wait = TurnOutcomeLedger()
    ledger_wait.record_attempt(
        call_id="w1",
        tool="harness_wait_agents",
        arguments={"run_ids": ["r-fail-3"]},
        raw_result={
            "ok": True,
            "results": [
                {
                    "run_id": "r-fail-3",
                    "adapter": "clea_local",
                    "status": "failed",
                    "final_text": "Could not verify task completion.",
                    "error": "step_limit_reached",
                }
            ],
        },
        outcome="succeeded",
        goal_verified=True,
    )
    assert ledger_wait.spawned_runs["r-fail-3"].output_observed is False
    assert ledger_wait.subagent_provenance_failed() is True


async def test_agent_loop_separates_pre_tool_narration_from_non_streamed_exit_reply(
    tmp_path: Path,
) -> None:
    """Round 1 streamed narration must be separated from a non-streamed _commit_turn_exit reply."""
    reg = _make_registry(tmp_path)

    async def _fail_write(path: str) -> dict[str, Any]:
        return {"ok": False, "error": "Permission denied", "goal_verified": False}

    reg.register(
        name="write_file",
        description="Write file",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(effect="workspace_write", parallel_safe=False),
        handler=_fail_write,
    )

    provider = _ScriptedProvider(
        [
            [
                StreamChunk(type="text_delta", text="Updating the file now..."),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="wf-1",
                        name="write_file",
                        arguments={"path": str(tmp_path / "x.txt")},
                    ),
                ),
                StreamChunk(type="done", finish_reason="STOP"),
            ],
            [
                # Because write_file failed (unresolved_failure_pending=True), Round 2 buffers
                # and emits via _commit_turn_exit(already_streamed=False).
                StreamChunk(type="text_delta", text="Failed to write the file: Permission denied."),
                StreamChunk(type="done", finish_reason="STOP"),
            ],
        ]
    )
    agent = AgentLoop(
        provider=provider,
        registry=reg,
        memory=_make_memory(tmp_path),
        policy_engine=RuntimePolicyEngine(default_permission_mode=RuntimePermissionMode.AUTO_SAFE),
    )

    deltas: list[str] = []
    await agent.run_turn(
        session=Session(id="sess-narration-sep"),
        user_text="write x.txt",
        on_text_delta=lambda d: _async_append(deltas, d),
    )
    combined = "".join(deltas)
    assert combined.startswith("Updating the file now...\n\n")
    assert "Updating the file now...Failed" not in combined


async def test_warm_agy_respawn_resets_usage_and_text_only_uses_plan_mode(
    tmp_path: Path,
) -> None:
    """Respawning a dead WarmAgySession resets cumulative usage; text_only uses --mode plan."""
    spawn_records: list[tuple[tuple[Any, ...], _FakeWarmAgyProcess]] = []

    class _CountingProc(_FakeWarmAgyProcess):
        def _handle_user_frame(self, frame: dict[str, Any]) -> None:
            self._turn_num += 1
            prompt = str(((frame.get("message") or {}).get("content")) or "")
            # Each fresh process starts its cumulative counters from 0 -> 500 on turn 1
            self._cum_in = 500 * self._turn_num
            self._cum_out = 50 * self._turn_num
            self._emit_json(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": f"Reply: {prompt}",
                        "usage": {
                            "input_tokens": self._cum_in,
                            "output_tokens": self._cum_out,
                        },
                    },
                }
            )

    async def _spawn(*args: Any, **_kwargs: Any) -> _CountingProc:
        p = _CountingProc(pid=8000 + len(spawn_records))
        spawn_records.append((args, p))
        return p

    sess = WarmAgySession(
        which=lambda name: "/usr/local/bin/agy" if "agy" in name.lower() else None,
        platform="linux",
        spawn_process=_spawn,
        effort="low",
        idle_ttl_s=60.0,
    )
    try:
        r1 = await sess.run_turn(prompt="turn 1")
        assert r1.ok is True
        assert r1.usage.input_tokens == 500
        # Simulate unexpected process crash between turns
        spawn_records[0][1].terminate()
        assert sess.is_alive is False

        # Next turn respawns fresh process; delta must be full 500 (not 500 - 500 = 0!)
        r2 = await sess.run_turn(prompt="turn 2")
        assert r2.ok is True
        assert len(spawn_records) == 2
        assert r2.usage.input_tokens == 500
        assert r2.usage.output_tokens == 50
    finally:
        await sess.close()

    # Verify HarnessEngine passes --mode plan for antigravity goal_mode='text_only'
    # and build_run_wait_outcome does not return stale Turn-1 success text on Turn-2 failure.
    store = HarnessEventStore(tmp_path / "harness.db")
    reg = _make_registry(tmp_path)
    engine = HarnessEngine(
        store=store,
        registry=reg,
        cli_which=lambda name: "/usr/local/bin/agy" if "agy" in name.lower() else None,
        cli_spawn_process=_spawn,
        cli_platform="linux",
        warm_agy_idle_ttl_s=10.0,
    )
    try:
        before_count = len(spawn_records)
        summary = await engine.create_run(
            HarnessRunCreateParams(
                goal="Answer in text only",
                adapter="antigravity",
                goal_mode="text_only",
            )
        )
        waited = await engine.wait_for_runs([summary.run_id], mode="all", timeout_s=5.0)
        assert waited["results"][0]["status"] == "succeeded"
        argv = spawn_records[before_count][0]
        assert "--mode" in argv and argv[argv.index("--mode") + 1] == "plan"

        # Simulate a later-turn crash updating run row to failed without adding a failed item
        store.update_run(
            summary.run_id,
            status="failed",
            goal_verified=False,
            summary="Run failed: RuntimeError: stream died",
            error="RuntimeError: stream died",
        )
        failed_out = engine.build_run_wait_outcome(summary.run_id)
        assert failed_out["status"] == "failed"
        assert "Run failed: RuntimeError: stream died" in failed_out["final_text"]
        assert "Reply: Answer in text only" not in failed_out["final_text"]
    finally:
        await engine.close()


async def test_clea_local_conceptual_questions_verify_zero_step_and_shell_writes_blocked(
    tmp_path: Path,
) -> None:
    """Conceptual questions (play/open/commit/write script) verify cleanly at 0 steps."""
    from clea.core.task_planner import (
        _goal_explicitly_requests_file_write,
        _goal_requires_mutation,
        _is_unsolicited_file_write_call,
    )

    conceptual_goals = [
        "Who wrote the play Hamlet?",
        "What is an open source license?",
        "Explain git commit vs git push",
        "How do I write a Python script for prime numbers?",
        "Compare REST vs GraphQL and close with a summary",
        "Summarize how to install uv on Windows",
        "Write a short poem about the ocean",
    ]
    for goal in conceptual_goals:
        assert _goal_explicitly_requests_file_write(goal) is False, f"false file-write: {goal}"
        assert _goal_requires_mutation(goal) is False, f"false mutation: {goal}"

    # Explicit disk output or imperative OS action STILL requires mutation
    assert (
        _goal_explicitly_requests_file_write("Compute primes and save them to Desktop/primes.txt")
        is True
    )
    assert _goal_requires_mutation("Compute primes and then open Chrome") is True
    assert _goal_requires_mutation("Open Notepad") is True
    assert _goal_requires_mutation("Create a file named report.txt in the workspace") is True

    # Shell file-write redirections are caught by unscoped write blocker; read-only math is not
    assert (
        _is_unsolicited_file_write_call(
            "run_shell_command", {"command": "echo 2,3,5 > Desktop/prime_1.txt"}
        )
        is True
    )
    assert (
        _is_unsolicited_file_write_call(
            "run_shell_command", {"command": "Set-Content -Path prime.txt -Value 2"}
        )
        is True
    )
    assert (
        _is_unsolicited_file_write_call(
            "run_shell_command", {"command": 'python -c "print(5 > 3)"'}
        )
        is False
    )

    # End-to-end 0-step verification for a conceptual question containing 'play'
    reg = _make_registry(tmp_path)
    provider = _ScriptedProvider(
        [
            [
                StreamChunk(type="text_delta", text="William Shakespeare wrote the play Hamlet."),
                StreamChunk(type="done", finish_reason="STOP"),
            ]
        ],
        provider_name="openai_compat",
        model="qwen3.5:4b",
    )
    planner = TaskPlanner(
        provider=provider,
        registry=reg,
        goal_mode="auto",
        forbid_unscoped_writes=True,
    )
    res = await planner.run_task("Who wrote the play Hamlet?")
    assert res.ok is True
    assert res.goal_verified is True
    assert res.verification_scope == "text_response"


async def test_delegated_task_resolves_multiple_concurrent_approvals_on_cancel(
    tmp_path: Path,
) -> None:
    """Cancelling _delegated_task with 2 concurrent approvals must resolve BOTH approval IDs."""
    from clea.core.daemon import CleaDaemon, _Connection
    from clea.core.protocol import ApprovalRequestedEvent, ApprovalResolvedEvent

    reg = _make_registry(tmp_path)

    async def _spawn_stub(goal: str) -> dict[str, Any]:
        return {"ok": True, "run_id": f"r-{goal}", "status": "running"}

    reg.register(
        name="harness_spawn_agent",
        description="Spawn agent",
        input_schema={"type": "object", "properties": {"goal": {"type": "string"}}},
        risk_level=RiskLevel.DESTRUCTIVE,
        policy=ToolPolicyMetadata(effect="destructive", parallel_safe=False),
        handler=_spawn_stub,
    )

    provider = _ScriptedProvider(
        [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c-par-1", name="harness_spawn_agent", arguments={"goal": "A"}
                    ),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c-par-2", name="harness_spawn_agent", arguments={"goal": "B"}
                    ),
                ),
                StreamChunk(type="done", finish_reason="STOP"),
            ]
        ]
    )
    memory = _make_memory(tmp_path)
    agent = AgentLoop(
        provider=provider,
        registry=reg,
        memory=memory,
        policy_engine=RuntimePolicyEngine(default_permission_mode=RuntimePermissionMode.SUPERVISED),
        background_memory_hooks=False,
    )
    daemon = CleaDaemon(
        agent=agent,
        host="127.0.0.1",
        port=0,
        extension_bridge_port=0,
        approval_timeout=30.0,
        harness_store=HarnessEventStore(db_path=tmp_path / "harness.db"),
    )
    broadcasted: list[Any] = []
    two_approvals_seen = asyncio.Event()

    async def _fake_broadcast(ev: Any) -> None:
        broadcasted.append(ev)
        req_count = sum(1 for e in broadcasted if isinstance(e, ApprovalRequestedEvent))
        if req_count >= 2:
            two_approvals_seen.set()

    async def _fake_send(_ws: Any, _frame: Any) -> None:
        return None

    async def _fake_respond(*_a: Any, **_kw: Any) -> None:
        return None

    daemon._broadcast = _fake_broadcast  # type: ignore[method-assign]
    daemon._send = _fake_send  # type: ignore[method-assign]
    daemon._respond = _fake_respond  # type: ignore[method-assign]

    conn = _Connection(SimpleNamespace())  # type: ignore[arg-type]
    req = SimpleNamespace(id="req-del-1", session_id=None)

    try:
        task = asyncio.create_task(daemon._delegated_task(conn, req, "spawn two agents"))
        await asyncio.wait_for(two_approvals_seen.wait(), timeout=3.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        requested_ids = {
            e.data.approval_id for e in broadcasted if isinstance(e, ApprovalRequestedEvent)
        }
        resolved_ids = {
            e.data.approval_id for e in broadcasted if isinstance(e, ApprovalResolvedEvent)
        }
        assert len(requested_ids) == 2
        assert requested_ids == resolved_ids
    finally:
        daemon.harness_store.close()
        memory.close()
