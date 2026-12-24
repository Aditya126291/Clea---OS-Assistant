"""Deterministic unit tests & micro-benchmarks for Clea performance and anti-stuck optimizations.

Zero live API calls, zero real desktop hooks, zero %LOCALAPPDATA%\\clea writes.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import mcp_types
import pytest
from PIL import Image

from clea.core.agent import AgentLoop
from clea.core.sessions import Session
from clea.core.task_planner import TaskPlanner
from clea.mcp.config import McpServerConfig
from clea.mcp.host import McpClientHost, McpToolInfo
from clea.mcp.router import select_tools_for_goal
from clea.memory.database import MemoryDatabase
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk, ToolCall
from clea.providers.gemini import GeminiProvider, _to_gemini_steps
from clea.tools import view_fingerprint
from clea.tools.cdp_bridge import CDPBridge
from clea.tools.registry import AuditLogger, RiskLevel, ToolDefinition, ToolRegistry
from clea.tools.winrt_loop import run_on_winrt_loop


class _ScriptedProvider(LLMProvider):
    provider_name = "scripted"

    def __init__(self, turns: list[list[StreamChunk]]) -> None:
        self._turns = list(turns)
        self.calls: list[list[Message]] = []

    @property
    def model_name(self) -> str:
        return "scripted-perf-mock"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        self.calls.append(list(messages))
        chunks = self._turns.pop(0) if self._turns else [StreamChunk(type="done")]
        for c in chunks:
            yield c


# ---------------------------------------------------------------------------
# 1. Parallel Read-Only Tool Execution & Anti-Loop Breaker in AgentLoop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_loop_executes_parallel_safe_readonly_tools_concurrently(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path)
    memory.ensure_initialized()
    memory.build_injected_context()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))

    active_count = 0
    max_concurrent = 0
    order_log: list[str] = []

    async def _slow_search(query: str) -> dict[str, Any]:
        nonlocal active_count, max_concurrent
        active_count += 1
        max_concurrent = max(max_concurrent, active_count)
        await asyncio.sleep(0.08)
        active_count -= 1
        order_log.append(f"search:{query}")
        return {"ok": True, "query": query}

    async def _slow_git(repo: str) -> dict[str, Any]:
        nonlocal active_count, max_concurrent
        active_count += 1
        max_concurrent = max(max_concurrent, active_count)
        await asyncio.sleep(0.08)
        active_count -= 1
        order_log.append(f"git:{repo}")
        return {"ok": True, "repo": repo}

    registry.register(
        name="search_files",
        description="Search files",
        risk_level=RiskLevel.READ_ONLY,
        handler=_slow_search,
    )
    registry.register(
        name="inspect_git_workspace",
        description="Inspect git",
        risk_level=RiskLevel.READ_ONLY,
        handler=_slow_git,
    )

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c1", name="search_files", arguments={"query": "perf"}),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c2", name="inspect_git_workspace", arguments={"repo": "clea"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(type="text_delta", text="Both checks complete."),
                StreamChunk(type="done"),
            ],
        ]
    )

    agent = AgentLoop(provider=provider, registry=registry, memory=memory)
    session = Session(id="sess-parallel")
    started: list[str] = []
    ended: list[str] = []

    async def _on_start(call: ToolCall) -> None:
        started.append(call.id)

    async def _on_end(call: ToolCall, _out: str, _err: bool) -> None:
        ended.append(call.id)

    t0 = time.perf_counter()
    reply = await agent.run_turn(
        session=session,
        user_text="Check files and git status",
        on_tool_start=_on_start,
        on_tool_end=_on_end,
    )
    elapsed = time.perf_counter() - t0

    assert reply == "Both checks complete."
    assert max_concurrent == 2
    assert elapsed < 0.15  # 2x 80ms tools ran concurrently (~80ms), not sequentially (~160ms)
    assert started == ["c1", "c2"]
    assert ended == ["c1", "c2"]
    tool_msgs = [m for m in session.messages if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs] == ["c1", "c2"]
    memory.close()


@pytest.mark.asyncio
async def test_agent_loop_keeps_mutating_tools_strictly_sequential(tmp_path: Path) -> None:
    memory = MemoryStore(base_dir=tmp_path)
    memory.ensure_initialized()
    memory.build_injected_context()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))

    active_count = 0
    max_concurrent = 0

    async def _mut_tool(step: int) -> dict[str, Any]:
        nonlocal active_count, max_concurrent
        active_count += 1
        max_concurrent = max(max_concurrent, active_count)
        await asyncio.sleep(0.03)
        active_count -= 1
        return {"ok": True, "step": step}

    registry.register(
        name="write_clipboard",
        description="Write clipboard",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=_mut_tool,
    )

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="m1", name="write_clipboard", arguments={"step": 1}),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="m2", name="write_clipboard", arguments={"step": 2}),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Done."), StreamChunk(type="done")],
        ]
    )

    agent = AgentLoop(provider=provider, registry=registry, memory=memory)
    session = Session(id="sess-seq")
    await agent.run_turn(session=session, user_text="Write twice")
    assert max_concurrent == 1
    memory.close()


@pytest.mark.asyncio
async def test_agent_loop_blocks_third_repeated_identical_failure(tmp_path: Path) -> None:
    memory = MemoryStore(base_dir=tmp_path)
    memory.ensure_initialized()
    memory.build_injected_context()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    invocations = 0

    def _failing_tool(path: str) -> dict[str, Any]:
        nonlocal invocations
        invocations += 1
        return {"ok": False, "error": f"File not found: {path}"}

    registry.register(
        name="manage_file",
        description="Manage file",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=_failing_tool,
    )

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="f1", name="manage_file", arguments={"path": "missing.txt"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="f2", name="manage_file", arguments={"path": "missing.txt"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="f3", name="manage_file", arguments={"path": "missing.txt"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="text_delta",
                    text="Failed because missing.txt was not found.",
                ),
                StreamChunk(type="done"),
            ],
        ]
    )

    agent = AgentLoop(provider=provider, registry=registry, memory=memory)
    session = Session(id="sess-antiloop")
    reply = await agent.run_turn(session=session, user_text="Edit missing.txt")

    assert "missing.txt" in reply
    # 3rd identical retry was short-circuited without invoking the handler again
    assert invocations == 2
    tool_msgs = [m for m in session.messages if m.role == "tool"]
    assert len(tool_msgs) == 3
    second_payload = json.loads(tool_msgs[1].content)
    assert "anti_loop_hint" in second_payload
    third_payload = json.loads(tool_msgs[2].content)
    assert third_payload["status"] == "blocked_repeated_failure"
    assert tool_msgs[2].is_error is True
    memory.close()


# ---------------------------------------------------------------------------
# 2. TaskPlanner Parallel Read-Only Execution & Stale-Ref Recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_planner_parallel_readonly_and_stale_ref_recovery(tmp_path: Path) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    active = 0
    max_active = 0

    async def _ro_search(query: str) -> dict[str, Any]:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.06)
        active -= 1
        return {"ok": True, "matches": [query]}

    async def _ro_git() -> dict[str, Any]:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.06)
        active -= 1
        return {"ok": True, "branch": "main"}

    registry.register(
        name="search_files",
        description="Search",
        risk_level=RiskLevel.READ_ONLY,
        handler=_ro_search,
    )
    registry.register(
        name="inspect_git_workspace",
        description="Git",
        risk_level=RiskLevel.READ_ONLY,
        handler=_ro_git,
    )
    registry.register(
        name="ui_act",
        description="UI act",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **_kw: {
            "ok": False,
            "status": "stale_ref",
            "stale_ref": True,
            "view_changed": False,
            "error": "Element ref e1 is stale",
        },
    )

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="p1", name="search_files", arguments={"query": "a"}),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="p2", name="inspect_git_workspace", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="p3", name="ui_act", arguments={"ref": "e1", "action": "click"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Done inspecting."), StreamChunk(type="done")],
        ]
    )

    planner = TaskPlanner(registry=registry, provider=provider)
    t0 = time.perf_counter()
    res = await planner.run_task("Inspect repo and click e1")
    elapsed = time.perf_counter() - t0

    assert max_active == 2
    assert elapsed < 0.14
    assert res.steps_taken == 3
    # Verify stale_ref produced a ui_snapshot recovery_hint rather than visual grounding hint
    last_call_msgs = provider.calls[-1]
    stale_tool_msg = next(m for m in last_call_msgs if m.tool_call_id == "p3")
    stale_payload = json.loads(stale_tool_msg.content)
    assert "ui_snapshot()" in stale_payload.get("recovery_hint", "")
    assert "escalation_required" not in stale_payload


@pytest.mark.asyncio
async def test_task_planner_caches_sanitized_registry_definitions(tmp_path: Path) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    registry.register(
        name="gui_action",
        description="GUI action",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["type_text", "click_at"]},
                "x": {"type": "integer"},
                "text": {"type": "string"},
            },
        },
        risk_level=RiskLevel.REVERSIBLE,
        handler=lambda **_kw: {"ok": True},
    )
    planner = TaskPlanner(registry=registry, provider=_ScriptedProvider([]))
    first = planner.build_tool_definitions("type hello")
    second = planner.build_tool_definitions("type world")
    assert first[0] is second[0]
    assert "x" not in first[0].input_schema["properties"]
    assert "click_at" not in first[0].input_schema["properties"]["action"]["enum"]


# ---------------------------------------------------------------------------
# 3. Persistent SQLite WAL Connection & mtime-Validated MemoryStore Cache
# ---------------------------------------------------------------------------


def test_memory_database_reuses_persistent_connection_and_tracks_mutations(tmp_path: Path) -> None:
    db = MemoryDatabase(tmp_path / "memory.db")
    db.ensure_schema()

    with db._connect() as conn1:
        id1 = id(conn1)
    with db._connect() as conn2:
        id2 = id(conn2)
    assert id1 == id2

    sig_before = db.get_cache_signature()
    db.add_fact("User prefers fast responses", category="preference")
    sig_after = db.get_cache_signature()
    assert sig_after[0] > sig_before[0]

    db.close()
    assert db._conn_box[0] is None


def test_memory_store_caches_injected_context_and_invalidates_on_write(tmp_path: Path) -> None:
    store = MemoryStore(base_dir=tmp_path)
    store.ensure_initialized()

    ctx1 = store.build_injected_context()
    ctx2 = store.build_injected_context()
    assert ctx1 == ctx2
    assert store._injected_ctx_cache is not None

    # Adding a SQLite fact invalidates injected context cache immediately
    store.memory_db.add_fact("User codes in Python 3.12", category="environment")
    ctx3 = store.build_injected_context()
    assert "Python 3.12" in ctx3
    assert ctx3 != ctx1

    # Updating MEMORY.md invalidates long-term & injected caches immediately
    store.write_long_term(
        "# Memory\n\n## Profile\n- [p1] (2026-01-01, stated) Lives in Bengaluru\n"
    )
    ctx4 = store.build_injected_context()
    assert "Bengaluru" in ctx4

    # Transcript listing cache hits on unchanged file and invalidates on append
    store.append_transcript_message(session_id="s1", role="user", text="hello")
    listed1 = store.list_transcripts()
    assert listed1[0]["message_count"] == 1
    listed2 = store.list_transcripts()
    assert listed2[0]["message_count"] == 1
    store.append_transcript_message(session_id="s1", role="assistant", text="hi there")
    listed3 = store.list_transcripts()
    assert listed3[0]["message_count"] == 2
    store.close()


# ---------------------------------------------------------------------------
# 4. Persistent WinRT Event Loop Worker
# ---------------------------------------------------------------------------


def test_winrt_loop_reuses_same_worker_thread_and_enforces_timeout() -> None:
    async def _get_tid() -> int:
        return threading.get_ident()

    tid1 = run_on_winrt_loop(_get_tid, timeout_s=1.0)
    tid2 = run_on_winrt_loop(_get_tid, timeout_s=1.0)
    assert tid1 == tid2
    assert tid1 != threading.get_ident()

    async def _hang() -> None:
        await asyncio.sleep(5.0)

    with pytest.raises(TimeoutError):
        run_on_winrt_loop(_hang, timeout_s=0.06)


# ---------------------------------------------------------------------------
# 5. Zero-PNG PrintWindow View Fingerprint & Fast dHash
# ---------------------------------------------------------------------------


def test_view_fingerprint_print_window_prefers_zero_png_bgra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    png_called = False
    bgra_called = False

    class _FakeVisionBackend:
        def capture_window_bgra(self, hwnd: int) -> Any:
            nonlocal bgra_called
            bgra_called = True
            # 32x32 BGRA gradient
            raw = bytearray(32 * 32 * 4)
            for i in range(32 * 32):
                val = (i * 7) % 256
                raw[i * 4 : i * 4 + 4] = bytes((val, val, val, 255))
            return SimpleNamespace(bgra_bytes=bytes(raw), width=32, height=32)

        def capture_window_png(self, hwnd: int) -> Any:
            nonlocal png_called
            png_called = True
            raise AssertionError("capture_window_png should not be called when BGRA succeeds")

    monkeypatch.setattr(view_fingerprint, "_PRINT_WINDOW_BACKEND", _FakeVisionBackend())
    img = view_fingerprint._capture_via_print_window(12345)
    assert bgra_called is True
    assert png_called is False
    assert isinstance(img, Image.Image)
    assert img.size == (32, 32)


def test_dhash_256_fast_path_distinguishes_images() -> None:
    img_a = Image.new("RGB", (200, 120), color=(20, 20, 20))
    for x in range(100, 200):
        for y in range(120):
            img_a.putpixel((x, y), (240, 240, 240))

    img_b = Image.new("RGB", (200, 120), color=(240, 240, 240))
    for x in range(100, 200):
        for y in range(120):
            img_b.putpixel((x, y), (20, 20, 20))

    ha = view_fingerprint.compute_dhash_256(img_a)
    hb = view_fingerprint.compute_dhash_256(img_b)
    assert view_fingerprint.normalized_hamming_distance(ha, ha) == 0.0
    assert view_fingerprint.normalized_hamming_distance(ha, hb) > 0.1


# ---------------------------------------------------------------------------
# 6. MCP Router Pre-Indexed Signals & GeminiProvider Caching
# ---------------------------------------------------------------------------


def test_mcp_router_cached_scoring_matches_expected_order() -> None:
    tools = [
        McpToolInfo(
            qualified_name="github__create_issue",
            server_name="github",
            tool_name="create_issue",
            description="Create a GitHub issue",
            tags=("github", "issues"),
        ),
        McpToolInfo(
            qualified_name="calendar__list_events",
            server_name="calendar",
            tool_name="list_events",
            description="List upcoming meetings",
            tags=("calendar", "schedule"),
        ),
    ]
    res1 = select_tools_for_goal("file a github issue for bug", tools)
    res2 = select_tools_for_goal("file a github issue for bug", tools)
    assert [t.qualified_name for t in res1] == ["github__create_issue"]
    assert res1 == res2


def test_gemini_provider_caches_tool_schemas_and_image_base64() -> None:
    provider = GeminiProvider(api_key="test-key")
    t1 = [
        ToolDefinition(
            name="search_files",
            description="Search",
            input_schema={"type": "object", "properties": {}},
            risk_level=RiskLevel.READ_ONLY,
        )
    ]
    g1 = provider._get_gemini_tools_cached(t1)
    g2 = provider._get_gemini_tools_cached(t1)
    assert g1 is g2

    img = b"\x89PNG\r\n\x1a\nfakepngbytes"
    msgs = [Message(role="user", content="Look", image_bytes=img, image_mime_type="image/png")]
    s1 = _to_gemini_steps(msgs)
    s2 = _to_gemini_steps(msgs)
    assert s1[0]["content"][1]["data"] == s2[0]["content"][1]["data"]


# ---------------------------------------------------------------------------
# 7. CDP Negative-Probe Backoff (Live Default Only)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cdp_bridge_injected_fetcher_bypasses_negative_backoff() -> None:
    calls = 0

    def _fetcher(_url: str, _timeout: float) -> dict[str, Any] | None:
        nonlocal calls
        calls += 1
        return None

    bridge = CDPBridge(http_json_fetcher=_fetcher)
    assert await bridge._resolve_http_version("http://127.0.0.1:9222/json/version") is None
    assert await bridge._resolve_http_version("http://127.0.0.1:9222/json/version") is None
    assert calls == 2


@pytest.mark.asyncio
async def test_task_planner_parallel_readonly_mcp_tools(tmp_path: Path) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    active = 0
    max_active = 0

    class _SlowReadOnlyMcpClient:
        async def __aenter__(self) -> _SlowReadOnlyMcpClient:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def list_tools(self, *, cursor: str | None = None) -> mcp_types.ListToolsResult:
            return mcp_types.ListToolsResult(
                tools=[
                    mcp_types.Tool(name="get_a", description="Get A", input_schema={}),
                    mcp_types.Tool(name="get_b", description="Get B", input_schema={}),
                ],
                next_cursor=None,
            )

        async def call_tool(
            self, name: str, arguments: dict[str, Any] | None = None, **_kw: Any
        ) -> mcp_types.CallToolResult:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.06)
            active -= 1
            return mcp_types.CallToolResult(
                content=[mcp_types.TextContent(type="text", text=f"val:{name}")],
                is_error=False,
            )

    host = McpClientHost(
        servers=[
            McpServerConfig(
                name="docs",
                transport="stdio",
                command="mock",
                tags=["docs"],
                risk_tier="read_only",
            )
        ],
        audit_logger=registry._audit,
        client_factory=lambda _cfg: _SlowReadOnlyMcpClient(),
    )
    await host.start()
    try:
        provider = _ScriptedProvider(
            turns=[
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(id="m1", name="docs__get_a", arguments={}),
                    ),
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(id="m2", name="docs__get_b", arguments={}),
                    ),
                    StreamChunk(type="done"),
                ],
                [StreamChunk(type="text_delta", text="Fetched A and B."), StreamChunk(type="done")],
            ]
        )
        planner = TaskPlanner(registry=registry, mcp_host=host, provider=provider)
        res = await planner.run_task("Fetch docs A and B")
        assert res.ok is True
        assert max_active == 2
        assert res.steps_taken == 2
    finally:
        await host.stop()


# ---------------------------------------------------------------------------
# 8. Non-Leading Parallel Runs, Stale-Ref Hints, & Read-Only MCP Safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_loop_parallelizes_non_leading_readonly_run_and_stale_ref_hint(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path)
    memory.ensure_initialized()
    memory.build_injected_context()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))

    timeline: list[str] = []
    ro_active = 0
    ro_max_active = 0

    async def _mut_step() -> dict[str, Any]:
        timeline.append("mut_start")
        await asyncio.sleep(0.03)
        timeline.append("mut_end")
        return {"ok": True}

    async def _ro_step(tag: str, delay: float) -> dict[str, Any]:
        nonlocal ro_active, ro_max_active
        timeline.append(f"ro_start:{tag}")
        ro_active += 1
        ro_max_active = max(ro_max_active, ro_active)
        await asyncio.sleep(delay)
        ro_active -= 1
        return {"ok": True, "tag": tag}

    registry.register(
        name="write_clipboard",
        description="Write",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=_mut_step,
    )
    registry.register(
        name="search_files",
        description="Search",
        risk_level=RiskLevel.READ_ONLY,
        handler=_ro_step,
    )
    registry.register(
        name="ui_act",
        description="Act",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **_kw: {"ok": False, "status": "stale_ref", "error": "ref e1 stale"},
    )

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="m1", name="write_clipboard", arguments={}),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="r1", name="search_files", arguments={"tag": "slow", "delay": 0.06}
                    ),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="r2", name="search_files", arguments={"tag": "fast", "delay": 0.01}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="u1", name="ui_act", arguments={"ref": "e1", "action": "click"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="All done."), StreamChunk(type="done")],
        ]
    )

    agent = AgentLoop(provider=provider, registry=registry, memory=memory)
    session = Session(id="sess-non-leading")
    reply = await agent.run_turn(session=session, user_text="Write then search twice")

    assert "stale_ref" in reply
    # Mutating step finished strictly before either trailing read-only step started
    assert timeline.index("mut_end") < timeline.index("ro_start:slow")
    assert timeline.index("mut_end") < timeline.index("ro_start:fast")
    # Both trailing read-only calls overlapped
    assert ro_max_active == 2
    tool_msgs = [m for m in session.messages if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs] == ["m1", "r1", "r2", "u1"]
    # Verify stale_ref injected recovery_hint in AgentLoop
    stale_payload = json.loads(tool_msgs[3].content)
    assert "ui_snapshot()" in stale_payload.get("recovery_hint", "")
    memory.close()


@pytest.mark.asyncio
async def test_task_planner_readonly_mcp_preserves_failed_mutating_goal_verified(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    registry.register(
        name="ui_act",
        description="Act",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **_kw: {
            "ok": False,
            "goal_verified": False,
            "view_changed": False,
            "error": "click missed",
        },
    )

    class _ReadOnlyMcpClient:
        async def __aenter__(self) -> _ReadOnlyMcpClient:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def list_tools(self, *, cursor: str | None = None) -> mcp_types.ListToolsResult:
            return mcp_types.ListToolsResult(
                tools=[mcp_types.Tool(name="lookup", description="Lookup docs", input_schema={})],
                next_cursor=None,
            )

        async def call_tool(
            self, name: str, arguments: dict[str, Any] | None = None, **_kw: Any
        ) -> mcp_types.CallToolResult:
            return mcp_types.CallToolResult(
                content=[mcp_types.TextContent(type="text", text="doc info")],
                is_error=False,
            )

    host = McpClientHost(
        servers=[
            McpServerConfig(
                name="docs",
                transport="stdio",
                command="mock",
                tags=["docs"],
                risk_tier="read_only",
            )
        ],
        audit_logger=registry._audit,
        client_factory=lambda _cfg: _ReadOnlyMcpClient(),
    )
    await host.start()
    try:
        provider = _ScriptedProvider(
            turns=[
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="a1", name="ui_act", arguments={"ref": "e1", "action": "click"}
                        ),
                    ),
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(id="a2", name="docs__lookup", arguments={}),
                    ),
                    StreamChunk(type="done"),
                ],
                [StreamChunk(type="text_delta", text="Checked docs."), StreamChunk(type="done")],
            ]
        )
        planner = TaskPlanner(registry=registry, mcp_host=host, provider=provider)
        res = await planner.run_task("Click button and check docs")
        assert res.goal_verified is False
        assert res.ok is False
    finally:
        await host.stop()


# ---------------------------------------------------------------------------
# 9. Path-Differentiated AppUriHandler Cache & Per-Message Image B64 Cache
# ---------------------------------------------------------------------------


def test_windows_os_app_uri_handler_cache_differentiates_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from types import ModuleType

    from clea.tools import windows_os

    queried_urls: list[str] = []
    winrt_tids: list[int] = []

    class _FakeUri:
        __module__ = "winrt.windows.foundation"

        def __init__(self, url: str) -> None:
            self.url = url
            winrt_tids.append(threading.get_ident())

    class _FakeLauncher:
        __module__ = "winrt.windows.system"

        @staticmethod
        async def find_app_uri_handlers_async(uri: _FakeUri) -> list[Any]:
            queried_urls.append(uri.url)
            assert threading.get_ident() == winrt_tids[-1]
            if uri.url.split("?")[0].endswith("/app-a"):
                return [
                    SimpleNamespace(
                        package_family_name="Pkg.AppA_123",
                        app_user_model_id="Pkg.AppA_123!App",
                        display_info=SimpleNamespace(display_name="App A"),
                    )
                ]
            return []

    fake_foundation = ModuleType("winrt.windows.foundation")
    fake_foundation.Uri = _FakeUri  # type: ignore[attr-defined]
    fake_system = ModuleType("winrt.windows.system")
    fake_system.Launcher = _FakeLauncher  # type: ignore[attr-defined]

    monkeypatch.setattr(windows_os, "_APP_URI_HANDLER_CACHE", {})
    monkeypatch.setitem(sys.modules, "winrt.windows.foundation", fake_foundation)
    monkeypatch.setitem(sys.modules, "winrt.windows.system", fake_system)

    h_a1 = windows_os._find_app_uri_handlers("https://example.com/app-a?x=1")
    h_a2 = windows_os._find_app_uri_handlers("https://example.com/app-a?y=2")
    h_b1 = windows_os._find_app_uri_handlers("https://example.com/app-b")

    assert len(h_a1) == 1 and h_a1[0]["app_id"] == "Pkg.AppA_123!App"
    assert h_a2 == h_a1
    assert h_b1 == []
    # Path /app-a queried once (cached across query strings), /app-b queried separately
    assert len(queried_urls) == 2
    # Real-WinRT queries constructed Uri and awaited Launcher on one persistent worker thread
    assert len(set(winrt_tids)) == 1
    assert winrt_tids[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_message_image_b64_cache_reused_and_cleared_in_agent_loop(tmp_path: Path) -> None:
    img1 = b"\x89PNG\r\n\x1a\nfirst"
    img2 = b"\x89PNG\r\n\x1a\nsecond"
    msg = Message(role="user", content="Look", image_bytes=img1, image_mime_type="image/png")

    s1 = _to_gemini_steps([msg])
    assert msg._image_b64_cache is not None
    cached_tuple = msg._image_b64_cache
    s2 = _to_gemini_steps([msg])
    assert msg._image_b64_cache is cached_tuple
    assert s1[0]["content"][1]["data"] == s2[0]["content"][1]["data"]

    # Mutating image_bytes invalidates per-message cache
    msg.image_bytes = img2
    s3 = _to_gemini_steps([msg])
    assert s3[0]["content"][1]["data"] != s1[0]["content"][1]["data"]

    # AgentLoop clears both image_bytes and _image_b64_cache in finally:
    memory = MemoryStore(base_dir=tmp_path)
    memory.ensure_initialized()
    memory.build_injected_context()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    provider = _ScriptedProvider(
        turns=[[StreamChunk(type="text_delta", text="Saw it."), StreamChunk(type="done")]]
    )
    agent = AgentLoop(provider=provider, registry=registry, memory=memory)
    session = Session(id="sess-img")
    session.messages.append(msg)
    await agent.run_turn(session=session, user_text="Describe")
    assert msg.image_bytes is None
    assert msg._image_b64_cache is None
    memory.close()


# ---------------------------------------------------------------------------
# 10. UIA Single-Read _safe_prop, BFS Early Stop, & scandir file_intel
# ---------------------------------------------------------------------------


def test_uia_safe_prop_single_read_and_bfs_early_stop() -> None:
    from clea.tools.uia_com import NativeUiaComEngine, _safe_prop

    reads = 0

    class _ComObj:
        @property
        def CurrentName(self) -> str:
            nonlocal reads
            reads += 1
            return "Submit"

    assert _safe_prop(_ComObj(), "CurrentName", "") == "Submit"
    assert reads == 1  # Previously 2 (hasattr + getattr)

    # Verify BFS stops early when should_stop returns True
    visited: list[str] = []

    class _FakeNode:
        def __init__(self, label: str) -> None:
            self.CurrentName = label
            self.CurrentControlType = 50000  # Button
            self.CurrentAutomationId = label
            self.CurrentIsEnabled = True
            self.CurrentIsOffscreen = False
            self.CurrentBoundingRectangle = SimpleNamespace(left=0, top=0, right=40, bottom=20)
            self.CurrentHasKeyboardFocus = False

    class _FakeWalker:
        def __init__(self, tree: dict[int, tuple[_FakeNode | None, _FakeNode | None]]) -> None:
            self._tree = tree

        def GetFirstChildElementBuildCache(self, node: _FakeNode, _cr: Any) -> _FakeNode | None:
            return self._tree[id(node)][0]

        def GetNextSiblingElementBuildCache(self, node: _FakeNode, _cr: Any) -> _FakeNode | None:
            return self._tree[id(node)][1]

    n1 = _FakeNode("root")
    n2 = _FakeNode("child1")
    n3 = _FakeNode("child2")
    n4 = _FakeNode("child3")
    tree = {
        id(n1): (n2, None),
        id(n2): (None, n3),
        id(n3): (None, n4),
        id(n4): (None, None),
    }

    backend = NativeUiaComEngine.__new__(NativeUiaComEngine)
    backend._ctx = SimpleNamespace(walker=_FakeWalker(tree), cache_request=object())

    def _pred(_node: Any, info: dict[str, Any]) -> bool:
        visited.append(info["name"])
        return len(visited) >= 2

    results = backend._walk_tree_bfs_on_worker(
        n1,
        max_nodes=50,
        max_depth=5,
        should_stop=_pred,
    )
    assert len(results) == 2
    assert visited == ["child1", "child2"]


def test_file_intel_scandir_glob_and_exclusions(tmp_path: Path) -> None:
    from clea.tools.file_intel import search_files

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "report_2026.md").write_text("hello", encoding="utf-8")
    (tmp_path / "src" / "notes.txt").write_text("world", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "report_2026.md").write_text("ignored", encoding="utf-8")

    res = search_files(query="report_*.md", directory=str(tmp_path), extension=".md")
    names = [item["name"] for item in res]
    assert names == ["report_2026.md"]
    assert all("node_modules" not in item["path"] for item in res)


def test_visual_grounding_caches_thinking_budget_rejection() -> None:
    from clea.tools.visual_grounding import GeminiVisionGrounderBackend

    calls = 0

    class _FakeModels:
        def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
            nonlocal calls
            calls += 1
            if getattr(config, "thinking_config", None) is not None:
                raise RuntimeError("Thinking is not supported on this model")
            return SimpleNamespace(
                text='{"found": true, "x_norm": 500, "y_norm": 500, "confidence": 0.9}'
            )

    backend = GeminiVisionGrounderBackend(api_key="test-key", model="mock-no-thinking")
    backend._client = SimpleNamespace(models=_FakeModels())

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    r1 = backend.locate(png_bytes=png_bytes, target_description="Play icon")
    assert r1.found is True
    assert calls == 2  # First call tried thinking_budget=0, fell back, cached rejection

    r2 = backend.locate(png_bytes=png_bytes, target_description="Play icon")
    assert r2.found is True
    assert calls == 3  # Second call skipped rejected thinking_config (only 1 API call!)


# ---------------------------------------------------------------------------
# 11. Voice Parallel Read-Only Batch, Single Monitor Enum, & Memory Caches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_voice_runner_parallelizes_readonly_batch_preserving_order(tmp_path: Path) -> None:
    from clea.surfaces.voice.backends.base import (
        ToolCallEvent,
        VoiceBackend,
        VoiceSessionConfig,
        VoiceToolResponse,
    )
    from clea.surfaces.voice.config import VoiceConfig
    from clea.surfaces.voice.runner import VoiceRunner

    sent: list[VoiceToolResponse] = []

    class _StubBackend(VoiceBackend):
        backend_name = "stub"

        @property
        def model_name(self) -> str:
            return "stub"

        async def connect(self, config: VoiceSessionConfig) -> None:
            return None

        async def close(self) -> None:
            return None

        async def send_audio(self, pcm_bytes: bytes) -> None:
            return None

        async def send_video_frame(
            self, image_bytes: bytes, *, mime_type: str = "image/jpeg"
        ) -> None:
            return None

        async def send_text(self, text: str, *, end_of_turn: bool = True) -> None:
            return None

        async def send_tool_responses(self, responses: list[VoiceToolResponse]) -> None:
            sent.extend(responses)

        async def events(self) -> AsyncIterator[Any]:
            if False:
                yield None

    active = 0
    max_active = 0

    async def _fake_rpc(req: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        method = getattr(req, "method", "")
        if method == "voice.search_memory":
            await asyncio.sleep(0.06)
            res = {"matches": ["slow_mem"]}
        elif method == "transcripts.list":
            await asyncio.sleep(0.01)
            res = {"transcripts": ["fast_tr"]}
        else:
            await asyncio.sleep(0.05)
            res = {"facts": ["mid_facts"]}
        active -= 1
        return res

    runner = VoiceRunner(config=VoiceConfig(), data_dir=tmp_path)
    runner._rpc = _fake_rpc  # type: ignore[method-assign]

    batch = [
        ToolCallEvent(call_id="v1", name="search_memory", arguments={"query": "python"}),
        ToolCallEvent(call_id="v2", name="list_conversations", arguments={"limit": 5}),
        ToolCallEvent(call_id="v3", name="manage_memory", arguments={"action": "list"}),
    ]
    t0 = time.perf_counter()
    await runner._execute_tool_call_batch(batch, _StubBackend())
    elapsed = time.perf_counter() - t0

    assert max_active == 3
    assert elapsed < 0.12
    assert [r.call_id for r in sent] == ["v1", "v2", "v3"]


def test_screen_capture_enumerates_monitors_once_per_capture() -> None:
    from clea.surfaces.voice.screen import ScreenCaptureService
    from clea.surfaces.voice.win32 import MonitorInfo, Win32API

    enum_mon_calls = 0

    class _FakeUser32:
        def SetProcessDpiAwarenessContext(self, _ctx: Any) -> int:
            return 1

        def GetForegroundWindow(self) -> int:
            return 100

        def GetWindowTextLengthW(self, _hwnd: int) -> int:
            return 4

        def GetWindowTextW(self, _hwnd: int, buf: Any, _n: int) -> int:
            buf.value = "Test"
            return 4

        def GetWindowThreadProcessId(self, _hwnd: int, pid_ptr: Any) -> int:
            return 0

        def MonitorFromWindow(self, _hwnd: int, _flags: int) -> int:
            return 1

        def EnumDisplayMonitors(self, _hdc: Any, _clip: Any, cb: Any, _lparam: int) -> int:
            nonlocal enum_mon_calls
            enum_mon_calls += 1
            return 1

        def GetSystemMetrics(self, idx: int) -> int:
            return 1920 if idx == 0 else 1080

        def GetWindowRect(self, _hwnd: int, rect_ptr: Any) -> int:
            r = rect_ptr._obj
            r.left, r.top, r.right, r.bottom = 0, 0, 800, 600
            return 1

        def IsIconic(self, _hwnd: int) -> int:
            return 0

        def IsZoomed(self, _hwnd: int) -> int:
            return 0

        def EnumWindows(self, _cb: Any, _lparam: int) -> int:
            return 1

    class _FakeKernel32:
        def OpenProcess(self, *_a: Any) -> int:
            return 0

    api = Win32API(user32=_FakeUser32(), kernel32=_FakeKernel32())
    fake_img = Image.new("RGB", (800, 600), color=(30, 40, 50))
    svc = ScreenCaptureService(api=api, grabber=lambda *a, **k: fake_img)
    res = svc.capture(target="active_window", include_layout=True)

    assert res.error is None
    assert enum_mon_calls == 1
    assert isinstance(MonitorInfo(1, 0, 0, 1920, 1080, 0, 0, 1920, 1080), MonitorInfo)


def test_consolidation_state_cache_and_embedding_unit_vectors(tmp_path: Path) -> None:
    from clea.memory.consolidation import ConsolidationManager
    from clea.memory.retrieval import (
        EmbeddingStore,
        cosine_similarity,
        normalize_vector,
        unit_cosine_similarity,
    )

    store = MemoryStore(base_dir=tmp_path)
    store.ensure_initialized()
    mgr = ConsolidationManager(memory=store, provider=_ScriptedProvider([]))

    mgr.save_state(
        {"last_consolidated_at": "2026-01-01", "sessions": {"s1": {"status": "completed"}}}
    )
    s1 = mgr.load_state()
    assert s1["sessions"]["s1"]["status"] == "completed"
    # Mutating returned dict must NOT corrupt internal cache
    s1["sessions"]["s1"]["status"] = "corrupted"
    s2 = mgr.load_state()
    assert s2["sessions"]["s1"]["status"] == "completed"

    # Base context cache works even with include_voice_tail=True
    from datetime import UTC, datetime

    store.append_voice_companion_call(
        call_id="c1",
        entries=[("user", "Hello voice", datetime.now(UTC))],
    )
    ctx_voice = store.build_injected_context(include_voice_tail=True)
    assert "Hello voice" in ctx_voice
    assert store._injected_ctx_cache is not None

    # EmbeddingStore unit-vector cache & invalidation
    emb = EmbeddingStore(tmp_path / "emb.json")
    emb.set_vector("k1", "hello world", [3.0, 4.0, 0.0])
    u1 = emb.get_unit_vector("k1", expected_text="hello world")
    u2 = emb.get_unit_vector("k1", expected_text="hello world")
    assert u1 is not None and u1 is u2  # Cache hit returns same pre-normalized array
    q_unit = normalize_vector([6.0, 8.0, 0.0])
    assert q_unit is not None
    sim_fast = unit_cosine_similarity(q_unit, u1)
    sim_ref = cosine_similarity([6.0, 8.0, 0.0], [3.0, 4.0, 0.0])
    assert abs(sim_fast - sim_ref) < 1e-5
    # Updating vector invalidates unit cache
    emb.set_vector("k1", "goodbye", [0.0, 0.0, 5.0])
    assert emb.get_unit_vector("k1", expected_text="hello world") is None
    u3 = emb.get_unit_vector("k1", expected_text="goodbye")
    assert u3 is not None and u3 is not u1
    store.close()


# ---------------------------------------------------------------------------
# 12. Review-Pass Regression & Deep Edge-Case Tests
# ---------------------------------------------------------------------------


def test_winrt_loop_concurrent_cold_start_single_thread_and_nested_guard() -> None:
    from clea.tools.winrt_loop import _WinRTLoopWorker

    worker = _WinRTLoopWorker()
    barrier = threading.Barrier(6)
    seen_tids: list[int] = []
    errors: list[BaseException] = []

    def _caller() -> None:
        try:
            barrier.wait(timeout=2.0)
            tid = worker.run(lambda: threading.get_ident(), timeout_s=2.0)
            seen_tids.append(tid)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_caller) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    try:
        assert not errors
        assert len(seen_tids) == 6
        assert len(set(seen_tids)) == 1  # Strictly one worker thread spawned under cold-start race

        # Nested invocation from inside the worker thread must fail fast instead of deadlocking
        with pytest.raises(RuntimeError, match="recursively"):
            worker.run(lambda: worker.run(lambda: 1, timeout_s=1.0), timeout_s=2.0)
    finally:
        worker.shutdown()


@pytest.mark.asyncio
async def test_voice_memory_hooks_batch_preserves_partial_responses_on_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clea.core.protocol import ResponseFrame
    from clea.surfaces.voice import memory_hooks

    sent_ids: list[str] = []

    class _DroppingWs:
        def __init__(self) -> None:
            self._recv_count = 0

        async def __aenter__(self) -> _DroppingWs:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def send(self, payload: str) -> None:
            data = json.loads(payload)
            sent_ids.append(data["id"])

        async def recv(self) -> str:
            self._recv_count += 1
            if self._recv_count == 1:
                # Deliver memory.get response, then simulate abrupt disconnect mid-batch
                return ResponseFrame(
                    id=sent_ids[0],
                    ok=True,
                    result={"long_term": "## Profile\n- User loves fast Python"},
                ).model_dump_json()
            raise ConnectionResetError("socket closed mid-batch")

    monkeypatch.setattr(
        memory_hooks.websockets,
        "connect",
        lambda *_a, **_kw: _DroppingWs(),
    )

    ctx = await memory_hooks.load_voice_memory_context(
        daemon_url="ws://127.0.0.1:8765",
        token="test-token",
    )
    assert "User loves fast Python" in ctx


@pytest.mark.asyncio
async def test_task_planner_locate_visual_target_stays_sequential_and_respects_cancel(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    active_locate = 0
    max_active_locate = 0

    async def _locate_stub(target_description: str, action: str = "locate") -> dict[str, Any]:
        nonlocal active_locate, max_active_locate
        active_locate += 1
        max_active_locate = max(max_active_locate, active_locate)
        await asyncio.sleep(0.03)
        active_locate -= 1
        return {
            "ok": True,
            "found": True,
            "ref": f"v{max_active_locate}",
            "target_description": target_description,
            "action": action,
            "goal_verified": True,
        }

    registry.register(
        name="locate_visual_target",
        description="Locate visual target",
        risk_level=RiskLevel.READ_ONLY,
        handler=_locate_stub,
    )

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="l1",
                        name="locate_visual_target",
                        arguments={"target_description": "Play icon", "action": "locate"},
                    ),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="l2",
                        name="locate_visual_target",
                        arguments={"target_description": "Settings gear", "action": "locate"},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Located both."), StreamChunk(type="done")],
        ]
    )

    planner = TaskPlanner(registry=registry, provider=provider)
    res = await planner.run_task("Locate two icons")
    assert res.ok is True
    assert max_active_locate == 1  # Never parallelized (mutates global v# ref store)

    # Test post-gather cancel_event check on a parallel read-only batch
    cancel_registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit2.jsonl"))
    planner_ref: list[TaskPlanner] = []
    progress_steps: list[int] = []

    async def _slow_ro(query: str) -> dict[str, Any]:
        await asyncio.sleep(0.02)
        for tid in list(planner_ref[0]._active_tasks):
            planner_ref[0]._active_tasks[tid].cancel_event.set()
            planner_ref[0]._active_tasks[tid].cancel_reason = "user_cancel"
        return {"ok": True, "query": query}

    cancel_registry.register(
        name="search_files",
        description="Search",
        risk_level=RiskLevel.READ_ONLY,
        handler=_slow_ro,
    )
    cancel_provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="r1", name="search_files", arguments={"query": "a"}),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="r2", name="search_files", arguments={"query": "b"}),
                ),
                StreamChunk(type="done"),
            ],
        ]
    )

    async def _on_prog(ev: Any) -> None:
        if getattr(ev, "status", None) == "running":
            progress_steps.append(int(getattr(ev, "step", 0)))

    cancel_planner = TaskPlanner(
        registry=cancel_registry,
        provider=cancel_provider,
        on_progress=_on_prog,
    )
    planner_ref.append(cancel_planner)
    cancel_res = await cancel_planner.run_task("Search two things")
    assert cancel_res.status == "cancelled"
    assert cancel_res.steps_taken == 0
    # Only the initial step=0 start progress event may be emitted; no post-cancel steps >= 1
    assert [s for s in progress_steps if s > 0] == []


@pytest.mark.asyncio
async def test_agent_loop_mixed_batch_duplicates_approval_denial_and_exclusions(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path)
    memory.ensure_initialized()
    memory.build_injected_context()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))

    ro_a_calls = 0
    trailing_active = 0
    trailing_max = 0
    excluded_active = 0
    excluded_max = 0

    async def _failing_ro(query: str) -> dict[str, Any]:
        nonlocal ro_a_calls
        ro_a_calls += 1
        return {"ok": False, "error": f"miss:{query}"}

    async def _trailing_ro(name: str) -> dict[str, Any]:
        nonlocal trailing_active, trailing_max
        trailing_active += 1
        trailing_max = max(trailing_max, trailing_active)
        await asyncio.sleep(0.05)
        trailing_active -= 1
        return {"ok": True, "name": name}

    async def _mut_action(x: int) -> dict[str, Any]:
        return {"ok": True, "x": x}

    async def _wait_or_snap(**_kw: Any) -> dict[str, Any]:
        nonlocal excluded_active, excluded_max
        excluded_active += 1
        excluded_max = max(excluded_max, excluded_active)
        await asyncio.sleep(0.03)
        excluded_active -= 1
        return {"ok": True}

    registry.register(
        name="search_files",
        description="Search",
        risk_level=RiskLevel.READ_ONLY,
        handler=_failing_ro,
    )
    registry.register(
        name="get_system_info",
        description="Sys info",
        risk_level=RiskLevel.READ_ONLY,
        handler=_trailing_ro,
    )
    registry.register(
        name="write_clipboard",
        description="Write clip",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=False,
        handler=_mut_action,
    )
    registry.register(
        name="os.ui_snapshot",
        description="OS snapshot",
        risk_level=RiskLevel.READ_ONLY,
        handler=_wait_or_snap,
    )
    registry.register(
        name="gui_action",
        description="GUI action",
        risk_level=RiskLevel.READ_ONLY,
        handler=_wait_or_snap,
    )

    provider = _ScriptedProvider(
        turns=[
            [
                # Leading 3 identical failing calls -> 2 run, 3rd blocked!
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c1", name="search_files", arguments={"query": "dup"}),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c2", name="search_files", arguments={"query": "dup"}),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c3", name="search_files", arguments={"query": "dup"}),
                ),
                # Mutating call denied by confirmation callback
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c4", name="write_clipboard", arguments={"x": 1}),
                ),
                # Trailing read-only run -> executes concurrently!
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c5", name="get_system_info", arguments={"name": "b"}),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c6", name="get_system_info", arguments={"name": "c"}),
                ),
                # Excluded os.ui_snapshot + gui_action(wait) -> must stay sequential!
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c7", name="os.ui_snapshot", arguments={}),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c8", name="gui_action", arguments={"action": "wait", "seconds": 0.01}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="text_delta",
                    text="Write clipboard was denied; read checks completed.",
                ),
                StreamChunk(type="done"),
            ],
        ]
    )

    agent = AgentLoop(provider=provider, registry=registry, memory=memory)
    session = Session(id="sess-mixed")
    reply = await agent.run_turn(
        session=session,
        user_text="Run mixed batch",
        confirm=lambda _defn, _args: False,
    )

    assert "denied" in reply.lower()
    assert ro_a_calls == 2  # 3rd identical failure was blocked before executing
    assert trailing_max == 2  # Trailing read-only calls ran concurrently
    assert excluded_max == 1  # os.ui_snapshot + gui_action(wait) stayed strictly sequential
    tool_msgs = [m for m in session.messages if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs] == ["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"]
    assert json.loads(tool_msgs[2].content)["status"] == "blocked_repeated_failure"
    assert tool_msgs[3].is_error is True
    memory.close()


def test_audit_logger_skips_exists_check_and_self_heals(tmp_path: Path) -> None:
    import shutil

    log_dir = tmp_path / "nested" / "logs"
    audit = AuditLogger(log_path=log_dir / "audit.jsonl")
    audit.record(
        tool_name="t1",
        risk_level=RiskLevel.READ_ONLY,
        arguments={},
        allowed=True,
        outcome="ok",
    )
    assert audit._dir_ensured is True
    assert (log_dir / "audit.jsonl").exists()

    # Self-heal if parent directory is deleted out from under AuditLogger
    shutil.rmtree(log_dir)
    audit.record(
        tool_name="t2",
        risk_level=RiskLevel.READ_ONLY,
        arguments={},
        allowed=True,
        outcome="ok",
    )
    lines = (log_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["tool"] == "t2"


def test_view_fingerprint_print_window_backend_respects_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clea.tools import vision

    class _FakeBackendA:
        def capture_window_bgra(self, hwnd: int) -> Any:
            return SimpleNamespace(bgra_bytes=b"\x00\x00\xff\xff" * 16, width=4, height=4)

    class _FakeBackendB:
        def capture_window_bgra(self, hwnd: int) -> Any:
            return SimpleNamespace(bgra_bytes=b"\xff\x00\x00\xff" * 16, width=4, height=4)

    monkeypatch.setattr(vision, "Win32ScreenVisionBackend", _FakeBackendA)
    img_a = view_fingerprint._capture_via_print_window(123)
    assert img_a is not None
    assert img_a.getpixel((0, 0)) == (255, 0, 0)

    # Replacing class must invalidate singleton cache instead of returning stale _FakeBackendA
    monkeypatch.setattr(vision, "Win32ScreenVisionBackend", _FakeBackendB)
    img_b = view_fingerprint._capture_via_print_window(123)
    assert img_b is not None
    assert img_b.getpixel((0, 0)) == (0, 0, 255)


def test_winrt_media_backend_recovers_from_stale_cached_manager() -> None:
    import importlib

    from clea.tools.guards import WinRTMediaVerificationBackend

    request_calls = 0

    class _FakeSession:
        source_app_user_model_id = "SpotifyAB"

        def get_playback_info(self) -> Any:
            return SimpleNamespace(playback_status="Playing")

        async def try_get_media_properties_async(self) -> Any:
            return SimpleNamespace(title="Track 1", artist="Artist A")

    class _StaleManager:
        def get_current_session(self) -> Any:
            raise OSError("RPC server unavailable")

    class _FreshManager:
        def get_current_session(self) -> Any:
            return _FakeSession()

    class _FakeMgrCls:
        @staticmethod
        async def request_async() -> Any:
            nonlocal request_calls
            request_calls += 1
            return _FreshManager()

    fake_mod = SimpleNamespace(GlobalSystemMediaTransportControlsSessionManager=_FakeMgrCls)
    backend = WinRTMediaVerificationBackend(module_loader=importlib.import_module)
    backend._control_mod_checked = True
    backend._cached_control_mod = fake_mod
    backend._cached_manager = _StaleManager()

    state = backend.get_active_session(timeout_s=2.0)
    assert request_calls == 1
    assert state.playback_status == "playing"
    assert state.title == "Track 1"
    assert isinstance(backend._cached_manager, _FreshManager)


def test_memory_store_list_conversations_skips_full_transcript_reads_and_invalidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    store = MemoryStore(base_dir=tmp_path)
    store.ensure_initialized()
    t0 = datetime(2026, 3, 1, 10, 0, 0, tzinfo=UTC)
    store.append_daily_turn(
        session_id="conv-fast-1",
        user_text="Hello Alpha",
        assistant_text="Hi there",
        now=t0,
    )
    store.append_daily_turn(
        session_id="conv-fast-1",
        user_text="Follow up",
        assistant_text="Sure thing",
        now=t0 + timedelta(minutes=5),
    )

    def _forbid_get_transcript(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("list_conversations must not re-parse full transcripts")

    monkeypatch.setattr(store, "get_transcript", _forbid_get_transcript)

    convs = store.list_conversations()
    assert len(convs) == 1
    assert convs[0]["session_id"] == "conv-fast-1"
    assert convs[0]["title"] == "Hello Alpha"
    assert convs[0]["turns"] == 2
    assert convs[0]["updated_at"] == (t0 + timedelta(minutes=5)).isoformat()

    # Same-byte-length rename must invalidate cache immediately even within the same clock tick
    store.update_transcript_header("conv-fast-1", title="Hello Bravo")
    convs2 = store.list_conversations()
    assert convs2[0]["title"] == "Hello Bravo"
    store.close()


def test_clipboard_fast_hbitmap_alpha_and_cached_exclusion_formats() -> None:
    import ctypes

    from clea.tools.clipboard import Win32ClipboardBackend, _decode_hbitmap_to_png

    w, h = 4, 4
    # 1. All-zero alpha (BGRX) -> promoted to opaque RGBA PNG
    raw_zero_alpha = bytes([10, 20, 30, 0] * (w * h))

    class _FakeGdi32:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def GetObjectW(self, _hbmp: Any, _sz: int, bmp_ptr: Any) -> int:
            bmp_ptr._obj.bmWidth = w
            bmp_ptr._obj.bmHeight = h
            return 1

        def CreateCompatibleDC(self, _hdc: Any) -> int:
            return 42

        def DeleteDC(self, _hdc: Any) -> int:
            return 1

        def GetDIBits(self, _hdc: Any, _hbmp: Any, _s: int, _n: int, buf: Any, *_rest: Any) -> int:
            ctypes.memmove(buf, self._payload, len(self._payload))
            return h

    import io

    png_bytes, dims = _decode_hbitmap_to_png(999, _FakeGdi32(raw_zero_alpha))
    assert png_bytes is not None and dims == (4, 4)
    with Image.open(io.BytesIO(png_bytes)) as im:
        assert im.getpixel((0, 0)) == (30, 20, 10, 255)

    # 2. Non-zero alpha preserved as-is
    raw_real_alpha = bytes([10, 20, 30, 128] * (w * h))
    png_bytes2, _ = _decode_hbitmap_to_png(999, _FakeGdi32(raw_real_alpha))
    assert png_bytes2 is not None
    with Image.open(io.BytesIO(png_bytes2)) as im2:
        assert im2.getpixel((0, 0)) == (30, 20, 10, 128)

    # 3. Exclusion clipboard format IDs cached per backend instance
    reg_calls = 0

    class _FakeUser32:
        def RegisterClipboardFormatW(self, name: str) -> int:
            nonlocal reg_calls
            reg_calls += 1
            return 0xC000 + len(name)

    cb = Win32ClipboardBackend(user32=_FakeUser32(), kernel32=object(), shell32=object())
    ids1 = cb._get_exclusion_format_ids()
    ids2 = cb._get_exclusion_format_ids()
    assert ids1 == ids2 and len(ids1) == 3
    assert reg_calls == 3  # Registered once, cached on second call


def test_system_diagnostics_overview_returns_all_sections() -> None:
    from clea.tools.system_controls import system_diagnostics

    class _FakePsutil:
        @staticmethod
        def sensors_battery() -> Any:
            return SimpleNamespace(percent=85.0, power_plugged=True)

        @staticmethod
        def virtual_memory() -> Any:
            return SimpleNamespace(total=16 * 1024**3, used=8 * 1024**3, percent=50.0)

        @staticmethod
        def process_iter(_attrs: Any) -> list[Any]:
            return [
                SimpleNamespace(
                    info={
                        "pid": 100,
                        "name": "python.exe",
                        "memory_info": SimpleNamespace(rss=128 * 1024 * 1024),
                        "cpu_percent": 1.5,
                    }
                )
            ]

    res = system_diagnostics(
        "overview",
        psutil_mod=_FakePsutil(),
        powershell_runner=lambda *_a, **_kw: SimpleNamespace(
            returncode=0, stdout="State : connected\nSSID : LabNet\nSignal : 95%\n", stderr=""
        ),
    )
    assert res["ok"] is True
    assert res["battery"]["percentage"] == 85
    assert res["ram"]["percent"] == 50.0
    assert res["network"]["ssid"] == "LabNet"
    assert res["top_processes"][0]["name"] == "python.exe"


# ---------------------------------------------------------------------------
# 10. Daemon Concurrent Read-Only RPC Dispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daemon_dispatches_readonly_rpcs_concurrently_without_blocking_ping(
    tmp_path: Path,
) -> None:
    import websockets

    from clea.core import auth as auth_mod
    from clea.core import daemon as daemon_mod
    from clea.core.daemon import CleaDaemon

    entered_git = threading.Event()
    entered_mem = threading.Event()
    release_slow = threading.Event()

    def _slow_git(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        entered_git.set()
        release_slow.wait(timeout=2.0)
        return {
            "ok": True,
            "repo_path": str(tmp_path),
            "branch": "main",
            "is_clean": True,
            "status": "clean",
            "staged": [],
            "unstaged": [],
            "untracked": [],
        }

    def _slow_episodic(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        entered_mem.set()
        release_slow.wait(timeout=2.0)
        return []

    memory = MemoryStore(base_dir=tmp_path / "mem")
    memory.ensure_initialized()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    agent = AgentLoop(provider=_ScriptedProvider([]), registry=registry, memory=memory)

    original_git = daemon_mod.inspect_git_workspace
    daemon_mod.inspect_git_workspace = _slow_git  # type: ignore[assignment]
    original_ep = memory.search_episodic_memory
    memory.search_episodic_memory = _slow_episodic  # type: ignore[method-assign]

    token = "tok-" + "a" * 32
    daemon = CleaDaemon(
        agent=agent,
        host="127.0.0.1",
        port=0,
        token=token,
        token_file=tmp_path / "session_token",
        lock_file=tmp_path / "daemon.lock",
        allowed_origins=["http://127.0.0.1:5173"],
    )
    try:
        await daemon.start()
        url = f"ws://127.0.0.1:{daemon.bound_port}"
        subprotocols = auth_mod.client_subprotocols(token)
        async with websockets.connect(url, subprotocols=subprotocols) as ws:
            await ws.send(
                json.dumps(
                    {
                        "frame_type": "request",
                        "id": "r-git",
                        "method": "workspace.git_inspect",
                        "params": {"repo_path": str(tmp_path)},
                    }
                )
            )
            await ws.send(
                json.dumps(
                    {
                        "frame_type": "request",
                        "id": "r-mem",
                        "method": "memory.search_episodic",
                        "params": {"query": "test"},
                    }
                )
            )
            # Wait until BOTH slow read-only RPCs are actively executing in parallel
            assert await asyncio.to_thread(entered_git.wait, 1.5)
            assert await asyncio.to_thread(entered_mem.wait, 1.5)

            # health.ping must respond immediately BEFORE slow RPCs are released
            await ws.send(
                json.dumps({"frame_type": "request", "id": "r-ping", "method": "health.ping"})
            )
            first_raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
            first_frame = json.loads(first_raw)
            assert first_frame["id"] == "r-ping"
            assert first_frame["ok"] is True

            # Release slow RPCs and confirm both complete
            release_slow.set()
            remaining = {}
            for _ in range(2):
                raw = await asyncio.wait_for(ws.recv(), timeout=1.5)
                frame = json.loads(raw)
                remaining[frame["id"]] = frame
            assert remaining["r-git"]["ok"] is True
            assert remaining["r-mem"]["ok"] is True
    finally:
        release_slow.set()
        daemon_mod.inspect_git_workspace = original_git
        memory.search_episodic_memory = original_ep  # type: ignore[method-assign]
        await daemon.stop()
        memory.close()


# ---------------------------------------------------------------------------
# 11. Working Memory Image Expiry & Superseded Snapshot/Image Compaction
# ---------------------------------------------------------------------------


def test_working_memory_tags_and_expires_short_image_tool_artifacts() -> None:
    from clea.memory.working import WorkingMemoryManager

    wm = WorkingMemoryManager(artifact_char_threshold=1500, artifact_ttl_turns=2)
    msg = Message(
        role="tool",
        tool_name="inspect_screen",
        content='{"ok": true}',
        image_bytes=b"\x89PNGfakepng",
        image_mime_type="image/png",
    )
    msg._image_b64_cache = (id(msg.image_bytes), "ZmFrZQ==")
    assert wm.tag_tool_artifact(msg, turn_number=1) is True
    assert msg.turn_index == 1
    assert msg.artifact_ttl_turns == 2

    # Not yet expired on turn 2
    assert wm.expire_artifacts([msg], current_turn=2) == 0
    assert msg.image_bytes is not None

    # Expired on turn 3 -> clears image_bytes, mime, and b64 cache
    assert wm.expire_artifacts([msg], current_turn=3) == 1
    assert msg.artifact_expired is True
    assert msg.image_bytes is None
    assert msg.image_mime_type is None
    assert msg._image_b64_cache is None


def test_compact_superseded_ui_artifacts_keeps_only_latest_snapshot_and_image() -> None:
    from clea.memory.working import compact_superseded_ui_artifacts

    big_elements_1 = [{"ref": f"e{i}", "name": f"Button {i}" * 4} for i in range(25)]
    big_elements_2 = [{"ref": f"e{i}", "name": f"Item {i}" * 4} for i in range(25)]

    old_snap = Message(
        role="tool",
        tool_name="ui_snapshot",
        tool_call_id="s1",
        content=json.dumps(
            {
                "ok": True,
                "window_title": "Old View",
                "url": "https://example.com/old",
                "elements": big_elements_1,
            }
        ),
    )
    err_snap = Message(
        role="tool",
        tool_name="ui_snapshot",
        tool_call_id="s-err",
        is_error=True,
        content=json.dumps({"ok": False, "error": "x" * 600, "elements": []}),
    )
    new_snap = Message(
        role="tool",
        tool_name="ui_snapshot",
        tool_call_id="s2",
        content=json.dumps(
            {
                "ok": True,
                "window_title": "New View",
                "elements": big_elements_2,
            }
        ),
    )
    old_img = Message(
        role="tool",
        tool_name="inspect_screen",
        tool_call_id="i1",
        content='{"ok": true, "summary": "first frame"}',
        image_bytes=b"OLD_PNG",
        image_mime_type="image/png",
    )
    old_img._image_b64_cache = (1, "T0xE")
    new_img = Message(
        role="tool",
        tool_name="inspect_screen",
        tool_call_id="i2",
        content='{"ok": true, "summary": "second frame"}',
        image_bytes=b"NEW_PNG",
        image_mime_type="image/png",
    )

    compacted = compact_superseded_ui_artifacts([old_snap, old_img, err_snap, new_snap, new_img])
    assert compacted == 2

    old_payload = json.loads(old_snap.content)
    assert old_payload["status"] == "superseded_snapshot"
    assert old_payload["window_title"] == "Old View"
    assert old_payload["element_count"] == 25
    assert "elements" not in old_payload
    assert old_snap.artifact_expired is True

    # Error snapshot untouched
    assert err_snap.artifact_expired is False
    # Latest snapshot untouched
    assert "elements" in json.loads(new_snap.content)
    assert new_snap.artifact_expired is False

    # Older image dropped, text preserved; latest image kept
    assert old_img.image_bytes is None
    assert old_img.image_mime_type is None
    assert old_img._image_b64_cache is None
    assert "first frame" in old_img.content
    assert new_img.image_bytes == b"NEW_PNG"


# ---------------------------------------------------------------------------
# 12. Anti-Stuck Parity: view_changed=False Escalation & ui_snapshot Spin
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_loop_escalates_view_changed_false_and_breaks_snapshot_spin(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path)
    memory.ensure_initialized()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    snap_calls = 0

    def _ui_snapshot(include_ocr: bool = False) -> dict[str, Any]:
        nonlocal snap_calls
        snap_calls += 1
        return {
            "ok": True,
            "window_title": "Demo App",
            "mode": "uia_ocr" if include_ocr else "uia",
            "elements": [{"ref": "e1", "name": "Shuffle"}],
        }

    def _ui_act(ref: str, action: str) -> dict[str, Any]:
        if ref == "e_stale":
            return {"ok": False, "stale_ref": True, "view_changed": False, "error": "stale"}
        return {"ok": True, "view_changed": False, "name": "Shuffle"}

    registry.register(
        name="ui_snapshot",
        description="Snapshot",
        risk_level=RiskLevel.READ_ONLY,
        handler=_ui_snapshot,
    )
    registry.register(
        name="ui_act",
        description="Act",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=_ui_act,
    )

    provider = _ScriptedProvider(
        turns=[
            # 1. Dead click -> immediate locate_visual_target escalation hint
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="a1", name="ui_act", arguments={"ref": "e1", "action": "click"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            # 2. Stale ref -> ui_snapshot recovery_hint (no escalation_required)
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="a2", name="ui_act", arguments={"ref": "e_stale", "action": "click"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            # 3-5. Three identical ui_snapshot calls with no intervening action
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="sn1", name="ui_snapshot", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="sn2", name="ui_snapshot", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="sn3", name="ui_snapshot", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            # 6. Changing include_ocr=True is NOT blocked
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="sn4", name="ui_snapshot", arguments={"include_ocr": True}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Stopped spinning."), StreamChunk(type="done")],
        ]
    )

    agent = AgentLoop(provider=provider, registry=registry, memory=memory, max_tool_rounds=10)
    session = Session(id="sess-spin")
    await agent.run_turn(session=session, user_text="Try clicking Shuffle")

    msgs_by_id = {m.tool_call_id: m for m in session.messages if m.role == "tool"}
    dead_click = json.loads(msgs_by_id["a1"].content)
    assert dead_click["escalation_required"] == "locate_visual_target"
    assert dead_click["suggested_target_description"] == "Shuffle"

    stale = json.loads(msgs_by_id["a2"].content)
    assert "ui_snapshot()" in stale["recovery_hint"]
    assert "escalation_required" not in stale

    snap2 = json.loads(msgs_by_id["sn2"].content)
    assert snap2["no_progress_snapshot_streak"] == 2
    assert "anti_loop_hint" in snap2

    snap3 = json.loads(msgs_by_id["sn3"].content)
    assert snap3["status"] == "blocked_repeated_snapshot"
    assert msgs_by_id["sn3"].is_error is True

    snap4 = json.loads(msgs_by_id["sn4"].content)
    assert snap4["ok"] is True
    assert snap4["mode"] == "uia_ocr"
    assert snap_calls == 3  # sn1, sn2, sn4 ran; sn3 was blocked
    memory.close()


@pytest.mark.asyncio
async def test_task_planner_breaks_snapshot_spin_and_compacts_superseded_snapshots(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    snap_calls = 0
    big_elems = [{"ref": f"e{i}", "name": f"Control {i}" * 4} for i in range(20)]

    def _ui_snapshot(include_ocr: bool = False) -> dict[str, Any]:
        nonlocal snap_calls
        snap_calls += 1
        return {
            "ok": True,
            "window_title": "Planner App",
            "mode": "uia_ocr" if include_ocr else "uia",
            "elements": big_elems,
        }

    registry.register(
        name="ui_snapshot",
        description="Snapshot",
        risk_level=RiskLevel.READ_ONLY,
        handler=_ui_snapshot,
    )

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="ts1", name="ui_snapshot", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="ts2", name="ui_snapshot", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="ts3", name="ui_snapshot", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Done."), StreamChunk(type="done")],
        ]
    )

    planner = TaskPlanner(registry=registry, provider=provider, max_steps=6)
    await planner.run_task("Inspect app")

    assert snap_calls == 2  # ts1 and ts2 ran; ts3 blocked without invoking handler
    last_msgs = {m.tool_call_id: m for m in provider.calls[-1] if m.role == "tool"}
    # ts1 was superseded by ts2 and compacted in-place
    ts1_payload = json.loads(last_msgs["ts1"].content)
    assert ts1_payload["status"] == "superseded_snapshot"
    assert ts1_payload["element_count"] == 20
    # ts2 still carries full elements + anti_loop_hint
    ts2_payload = json.loads(last_msgs["ts2"].content)
    assert "elements" in ts2_payload
    assert ts2_payload["no_progress_snapshot_streak"] == 2
    # ts3 was blocked
    ts3_payload = json.loads(last_msgs["ts3"].content)
    assert ts3_payload["status"] == "blocked_repeated_snapshot"


# ---------------------------------------------------------------------------
# 13. Selective GSMTC Capture in AgentLoop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_loop_skips_gsmtc_for_non_media_actions(tmp_path: Path) -> None:
    assert (
        AgentLoop._should_include_media_for_call("manage_window", {"action": "snap_left"}) is False
    )
    assert (
        AgentLoop._should_include_media_for_call("open_or_focus_app", {"app_name": "notepad"})
        is False
    )
    assert (
        AgentLoop._should_include_media_for_call("open_url", {"url": "https://example.com"})
        is False
    )
    assert AgentLoop._should_include_media_for_call("open_url", {"url": "spotify:track:1"}) is True
    assert (
        AgentLoop._should_include_media_for_call("control_media_volume", {"action": "play_pause"})
        is True
    )
    assert (
        AgentLoop._should_include_media_for_call(
            "ui_act", {"ref": "e1", "action": "type", "value": "hi"}
        )
        is False
    )
    assert (
        AgentLoop._should_include_media_for_call("ui_act", {"ref": "e1", "action": "click"}) is True
    )
    assert (
        AgentLoop._should_include_media_for_call(
            "gui_action", {"action": "press_key", "key": "space"}
        )
        is True
    )
    assert (
        AgentLoop._should_include_media_for_call(
            "gui_action", {"action": "type_text", "text": "hello"}
        )
        is False
    )
    assert (
        AgentLoop._should_include_media_for_call(
            "ui_batch",
            {"steps": [{"op": "ui_act", "ref": "e1", "action": "type", "value": "x"}]},
        )
        is False
    )

    media_calls = 0

    class _CountingMedia:
        def get_active_session(self, timeout_s: float = 0.25) -> Any:
            nonlocal media_calls
            media_calls += 1
            return SimpleNamespace(
                available=True, title="Track", artist="Artist", playback_status="Playing"
            )

    class _DummyFocus:
        def get_foreground_context(self) -> Any:
            return SimpleNamespace(hwnd=1, title="Editor", process_name="notepad.exe")

    memory = MemoryStore(base_dir=tmp_path)
    memory.ensure_initialized()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    registry.register(
        name="ui_act",
        description="UI act",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **_kw: {"ok": True, "view_changed": True},
    )
    registry.register(
        name="control_media_volume",
        description="Media",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **_kw: {"ok": True},
    )

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="t1", name="ui_act", arguments={"ref": "e1", "action": "type"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Typed."), StreamChunk(type="done")],
        ]
    )
    agent = AgentLoop(
        provider=provider,
        registry=registry,
        memory=memory,
        focus_backend=_DummyFocus(),  # type: ignore[arg-type]
        media_backend=_CountingMedia(),  # type: ignore[arg-type]
    )
    await agent.run_turn(session=Session(id="sess-no-gsmtc"), user_text="Type hi")
    assert media_calls == 0

    # Verify GSMTC IS invoked when include_media=True explicitly
    state = await agent._capture_desktop_state(allow_live_cdp=False, include_media=True)
    assert state is not None and state["media"]["title"] == "Track"
    assert media_calls == 1
    memory.close()


# ---------------------------------------------------------------------------
# 14. Voice Audio Hot-Loop Optimization
# ---------------------------------------------------------------------------


def test_audio_hot_loop_caches_fir_window_and_preserves_bit_exact_resample() -> None:
    import numpy as np
    import scipy.signal

    from clea.surfaces.voice.audio import (
        AudioManager,
        _polyphase_fir_window,
        _resample_mono_scaled,
        _to_mono_int16_scale,
    )

    w1 = _polyphase_fir_window(1, 3)
    w2 = _polyphase_fir_window(1, 3)
    assert w1 is w2

    # Bit-exact parity against uncached scipy.signal.resample_poly for 48 kHz & 44.1 kHz
    rng = np.random.default_rng(42)
    for orig_sr, n_samples in ((48000, 3840), (44100, 3528)):
        samples = rng.integers(-20000, 20000, size=n_samples, dtype=np.int16)
        fast = _resample_mono_scaled(samples, orig_sr=orig_sr, target_sr=16000)
        import math

        g = math.gcd(orig_sr, 16000)
        ref_f = scipy.signal.resample_poly(
            samples.astype(np.float32, copy=False), 16000 // g, orig_sr // g
        )
        ref = np.ascontiguousarray(np.clip(np.round(ref_f), -32768, 32767).astype(np.int16))
        assert np.array_equal(fast, ref)

    # Finite normalized float fast path matches expected scale & NaN/Inf still sanitized
    finite_norm = np.array([0.0, 0.5, -0.5, 1.0], dtype=np.float32)
    scaled = _to_mono_int16_scale(finite_norm)
    assert np.allclose(scaled, finite_norm * 32767.0)

    bad_norm = np.array([0.0, np.nan, np.inf, -np.inf, 0.5], dtype=np.float32)
    sanitized = _to_mono_int16_scale(bad_norm)
    assert np.all(np.isfinite(sanitized))
    assert sanitized[1] == 0.0

    # AudioManager callback keeps int16 buffered chunks & skips RMS on all-zero buffers
    received: list[bytes] = []
    mgr = AudioManager(on_audio_input=received.append, chunk_size=1280)
    mgr.input_sample_rate = 48000
    zeros = np.zeros((480, 1), dtype=np.int16)
    mgr._input_stream_callback(zeros, 480, None, 0)  # type: ignore[arg-type]
    assert mgr._last_input_rms == 0.0
    assert len(mgr._native_mono_chunks) == 1
    assert mgr._native_mono_chunks[0].dtype == np.int16
    assert w1.flags.writeable is False


# ---------------------------------------------------------------------------
# 15. Review Regressions: OS Cancel, Async Memory Reads, Snapshot Edge Cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daemon_tracks_os_inspect_screen_and_snapshot_for_cancel_inflight(
    tmp_path: Path,
) -> None:
    import websockets

    import clea.core.auth as auth_mod
    import clea.core.daemon as daemon_mod

    memory = MemoryStore(base_dir=tmp_path / "mem")
    memory.ensure_initialized()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    agent = AgentLoop(provider=_ScriptedProvider([]), registry=registry, memory=memory)

    entered_screen = threading.Event()
    release_screen = threading.Event()

    class _SlowVision:
        def inspect(self, **_kw: Any) -> Any:
            entered_screen.set()
            release_screen.wait(timeout=3.0)
            return SimpleNamespace(
                status="ok",
                source="mock",
                window_title="Demo",
                process_name="demo.exe",
                question=None,
                width=1,
                height=1,
                artifact_path=None,
                uia_text="",
                text="",
                message="",
                attachment=None,
            )

    entered_snap = threading.Event()
    release_snap = threading.Event()
    orig_snap = daemon_mod.ui_snapshot

    def _slow_snap(app_name: str | None = None, max_elements: int = 80, **_kw: Any) -> Any:
        entered_snap.set()
        release_snap.wait(timeout=3.0)
        return {"ok": True, "window_title": "Demo", "elements": []}

    token = "tok-" + "b" * 32
    daemon_mod.ui_snapshot = _slow_snap  # type: ignore[assignment]
    daemon = daemon_mod.CleaDaemon(
        agent=agent,
        host="127.0.0.1",
        port=0,
        token=token,
        token_file=tmp_path / "session_token",
        lock_file=tmp_path / "daemon.lock",
        allowed_origins=["http://127.0.0.1:5173"],
        screen_vision_service=_SlowVision(),  # type: ignore[arg-type]
    )
    await daemon.start()
    try:
        uri = f"ws://127.0.0.1:{daemon.bound_port}"
        async with websockets.connect(uri, subprotocols=auth_mod.client_subprotocols(token)) as ws:
            await ws.send(
                json.dumps(
                    {
                        "frame_type": "request",
                        "id": "r-scr",
                        "method": "os.inspect_screen",
                        "params": {"target": "active"},
                    }
                )
            )
            await ws.send(
                json.dumps(
                    {
                        "frame_type": "request",
                        "id": "r-snap",
                        "method": "os.ui_snapshot",
                        "params": {},
                    }
                )
            )
            assert await asyncio.to_thread(entered_screen.wait, 1.5)
            assert await asyncio.to_thread(entered_snap.wait, 1.5)

            await ws.send(
                json.dumps(
                    {
                        "frame_type": "request",
                        "id": "r-cancel",
                        "method": "os.cancel_inflight",
                        "params": {"reason": "user_escape"},
                    }
                )
            )
            frames: dict[str, dict[str, Any]] = {}
            for _ in range(3):
                raw = await asyncio.wait_for(ws.recv(), timeout=1.5)
                frame = json.loads(raw)
                frames[frame["id"]] = frame

            assert frames["r-cancel"]["ok"] is True
            assert frames["r-cancel"]["result"]["cancelled_count"] >= 2
            # os.inspect_screen falls back to an error frame (Literal status excludes "cancelled")
            assert frames["r-scr"]["ok"] is False
            assert "cancelled" in str(frames["r-scr"].get("error", "")).lower()
            # os.ui_snapshot returns a structured cancelled result
            assert frames["r-snap"]["result"]["status"] == "cancelled"
    finally:
        release_screen.set()
        release_snap.set()
        daemon_mod.ui_snapshot = orig_snap
        await daemon.stop()
        memory.close()


@pytest.mark.asyncio
async def test_daemon_runs_memory_get_and_transcripts_list_off_event_loop(
    tmp_path: Path,
) -> None:
    import websockets

    import clea.core.auth as auth_mod
    import clea.core.daemon as daemon_mod

    memory = MemoryStore(base_dir=tmp_path / "mem")
    memory.ensure_initialized()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    agent = AgentLoop(provider=_ScriptedProvider([]), registry=registry, memory=memory)

    entered_mem = threading.Event()
    entered_tr = threading.Event()
    release = threading.Event()
    orig_read_lt = memory.read_long_term
    orig_list_tr = memory.list_transcripts

    def _slow_lt() -> str:
        entered_mem.set()
        release.wait(timeout=3.0)
        return "long-term"

    def _slow_tr(limit: int = 50) -> list[dict[str, Any]]:
        entered_tr.set()
        release.wait(timeout=3.0)
        return []

    memory.read_long_term = _slow_lt  # type: ignore[method-assign]
    memory.list_transcripts = _slow_tr  # type: ignore[method-assign]

    token = "tok-" + "c" * 32
    daemon = daemon_mod.CleaDaemon(
        agent=agent,
        host="127.0.0.1",
        port=0,
        token=token,
        token_file=tmp_path / "session_token",
        lock_file=tmp_path / "daemon.lock",
        allowed_origins=["http://127.0.0.1:5173"],
    )
    await daemon.start()
    try:
        uri = f"ws://127.0.0.1:{daemon.bound_port}"
        async with websockets.connect(uri, subprotocols=auth_mod.client_subprotocols(token)) as ws:
            await ws.send(json.dumps({"frame_type": "request", "id": "m1", "method": "memory.get"}))
            await ws.send(
                json.dumps({"frame_type": "request", "id": "t1", "method": "transcripts.list"})
            )
            assert await asyncio.to_thread(entered_mem.wait, 1.5)
            assert await asyncio.to_thread(entered_tr.wait, 1.5)
            await ws.send(
                json.dumps({"frame_type": "request", "id": "p1", "method": "health.ping"})
            )
            first = json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0))
            assert first["id"] == "p1"
            assert first["ok"] is True
            release.set()
            rest = {}
            for _ in range(2):
                f = json.loads(await asyncio.wait_for(ws.recv(), timeout=1.5))
                rest[f["id"]] = f
            assert rest["m1"]["ok"] is True
            assert rest["t1"]["ok"] is True
    finally:
        release.set()
        memory.read_long_term = orig_read_lt  # type: ignore[method-assign]
        memory.list_transcripts = orig_list_tr  # type: ignore[method-assign]
        await daemon.stop()
        memory.close()


def test_compact_superseded_ui_artifacts_edge_cases() -> None:
    from clea.memory.working import compact_superseded_ui_artifacts

    nested_old = Message(
        role="tool",
        tool_name="ui_snapshot",
        tool_call_id="n1",
        content=json.dumps(
            {
                "ok": True,
                "snapshot": {
                    "window_title": "Nested App",
                    "url": "https://example.com/nested",
                    "elements": [{"ref": f"b{i}", "name": f"Link {i}" * 5} for i in range(15)],
                    "ocr_elements": [{"ref": "o1", "name": "Icon"}],
                },
            }
        ),
    )
    ok_false_latest = Message(
        role="tool",
        tool_name="ui_snapshot",
        tool_call_id="n-fail",
        is_error=False,
        content=json.dumps({"ok": False, "error": "window not found"}),
    )

    # A failed ok=False snapshot (even with is_error=False) must NOT supersede a valid snapshot
    assert compact_superseded_ui_artifacts([nested_old, ok_false_latest]) == 0
    assert nested_old.artifact_expired is False

    valid_latest = Message(
        role="tool",
        tool_name="ui_snapshot",
        tool_call_id="n2",
        content=json.dumps(
            {
                "ok": True,
                "window_title": "Latest",
                "elements": [{"ref": "e1", "name": "OK"}],
            }
        ),
    )
    assert compact_superseded_ui_artifacts([nested_old, valid_latest]) == 1
    stub = json.loads(nested_old.content)
    assert stub["status"] == "superseded_snapshot"
    assert stub["window_title"] == "Nested App"
    assert stub["url"] == "https://example.com/nested"
    assert stub["element_count"] == 15
    assert stub["ocr_count"] == 1


@pytest.mark.asyncio
async def test_escalation_skips_non_click_and_snapshot_spin_normalizes_and_resets(
    tmp_path: Path,
) -> None:
    from clea.core.circuit_breaker import (
        should_escalate_view_unchanged,
        snapshot_progress_signature,
    )

    assert (
        should_escalate_view_unchanged(
            "ui_act",
            {"ref": "e1", "action": "type", "value": "hi"},
            {"ok": True, "view_changed": False},
        )
        is False
    )
    assert (
        should_escalate_view_unchanged(
            "ui_act",
            {"ref": "e1", "action": "click"},
            {"ok": True, "view_changed": False, "goal_verified": True},
        )
        is False
    )
    assert (
        should_escalate_view_unchanged(
            "ui_batch",
            {"steps": [{"action": "type", "value": "a"}, {"action": "scroll"}]},
            {"ok": True, "view_changed": False},
        )
        is False
    )
    assert (
        should_escalate_view_unchanged(
            "ui_act", {"ref": "e1", "action": "click"}, {"ok": True, "view_changed": False}
        )
        is True
    )
    assert snapshot_progress_signature(
        {}, {"ok": True, "elements": []}
    ) == snapshot_progress_signature({"interactive_only": False}, {"ok": True, "elements": []})

    # Verify AgentLoop blocks alternating omitted vs interactive_only=False and resets after action
    memory = MemoryStore(base_dir=tmp_path)
    memory.ensure_initialized()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    snap_calls = 0

    def _snap(interactive_only: bool = False) -> dict[str, Any]:
        nonlocal snap_calls
        snap_calls += 1
        return {
            "ok": True,
            "window_title": "App",
            "elements": [{"ref": "e1", "name": "Btn"}],
        }

    registry.register(
        name="ui_snapshot",
        description="Snapshot",
        risk_level=RiskLevel.READ_ONLY,
        handler=_snap,
    )
    registry.register(
        name="ui_act",
        description="Act",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **_kw: {"ok": True, "view_changed": True},
    )

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="s1", name="ui_snapshot", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="s2", name="ui_snapshot", arguments={"interactive_only": False}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="s3", name="ui_snapshot", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="act1", name="ui_act", arguments={"ref": "e1", "action": "click"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="s4", name="ui_snapshot", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Done."), StreamChunk(type="done")],
        ]
    )
    agent = AgentLoop(provider=provider, registry=registry, memory=memory, max_tool_rounds=8)
    await agent.run_turn(session=Session(id="sess-reset"), user_text="Inspect")

    msgs = {m.tool_call_id: m for m in provider.calls[-1] if m.role == "tool"}
    assert json.loads(msgs["s2"].content)["no_progress_snapshot_streak"] == 2
    assert json.loads(msgs["s3"].content)["status"] == "blocked_repeated_snapshot"
    assert json.loads(msgs["s4"].content)["ok"] is True
    assert "no_progress_snapshot_streak" not in json.loads(msgs["s4"].content)
    assert snap_calls == 3  # s1, s2, s4 ran; s3 blocked
    memory.close()


@pytest.mark.asyncio
async def test_daemon_runs_conversations_list_and_get_off_event_loop(
    tmp_path: Path,
) -> None:
    import websockets

    import clea.core.auth as auth_mod
    import clea.core.daemon as daemon_mod

    memory = MemoryStore(base_dir=tmp_path / "mem")
    memory.ensure_initialized()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    agent = AgentLoop(provider=_ScriptedProvider([]), registry=registry, memory=memory)

    event_loop_tid = threading.get_ident()
    seen_tids: dict[str, int] = {}
    entered_list = threading.Event()
    entered_list_alias = threading.Event()
    entered_get = threading.Event()
    entered_get_alias = threading.Event()
    release = threading.Event()
    orig_list_conv = memory.list_conversations
    orig_get_conv = memory.get_conversation
    list_calls = 0
    get_calls = 0
    lock = threading.Lock()

    def _slow_list_conv(limit: int | None = None) -> list[dict[str, Any]]:
        nonlocal list_calls
        with lock:
            list_calls += 1
            call_num = list_calls
            seen_tids[f"list_{call_num}"] = threading.get_ident()
        (entered_list if call_num == 1 else entered_list_alias).set()
        release.wait(timeout=3.0)
        return []

    def _slow_get_conv(day: str, session_id: str) -> list[dict[str, str]]:
        nonlocal get_calls
        with lock:
            get_calls += 1
            call_num = get_calls
            seen_tids[f"get_{call_num}"] = threading.get_ident()
        (entered_get if call_num == 1 else entered_get_alias).set()
        release.wait(timeout=3.0)
        return [{"time": "12:00", "user": "hi", "assistant": "hello"}]

    memory.list_conversations = _slow_list_conv  # type: ignore[method-assign]
    memory.get_conversation = _slow_get_conv  # type: ignore[method-assign]

    token = "tok-" + "d" * 32
    daemon = daemon_mod.CleaDaemon(
        agent=agent,
        host="127.0.0.1",
        port=0,
        token=token,
        token_file=tmp_path / "session_token",
        lock_file=tmp_path / "daemon.lock",
        allowed_origins=["http://127.0.0.1:5173"],
    )
    await daemon.start()
    try:
        uri = f"ws://127.0.0.1:{daemon.bound_port}"
        async with websockets.connect(uri, subprotocols=auth_mod.client_subprotocols(token)) as ws:
            await ws.send(
                json.dumps({"frame_type": "request", "id": "cl1", "method": "conversations.list"})
            )
            await ws.send(
                json.dumps({"frame_type": "request", "id": "cl2", "method": "conversation.list"})
            )
            await ws.send(
                json.dumps(
                    {
                        "frame_type": "request",
                        "id": "cg1",
                        "method": "conversations.get",
                        "params": {"date": "2026-01-01", "session_id": "sess-1"},
                    }
                )
            )
            await ws.send(
                json.dumps(
                    {
                        "frame_type": "request",
                        "id": "cg2",
                        "method": "conversation.get",
                        "params": {"date": "2026-01-01", "session_id": "sess-2"},
                    }
                )
            )
            assert await asyncio.to_thread(entered_list.wait, 1.5)
            assert await asyncio.to_thread(entered_list_alias.wait, 1.5)
            assert await asyncio.to_thread(entered_get.wait, 1.5)
            assert await asyncio.to_thread(entered_get_alias.wait, 1.5)

            # health.ping must complete immediately while all 4 conversation reads are blocked
            await ws.send(
                json.dumps({"frame_type": "request", "id": "p1", "method": "health.ping"})
            )
            first = json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0))
            assert first["id"] == "p1"
            assert first["ok"] is True

            release.set()
            rest: dict[str, Any] = {}
            for _ in range(4):
                f = json.loads(await asyncio.wait_for(ws.recv(), timeout=1.5))
                rest[f["id"]] = f
            assert rest["cl1"]["ok"] is True
            assert rest["cl2"]["ok"] is True
            assert rest["cg1"]["ok"] is True
            assert rest["cg2"]["ok"] is True
            assert rest["cg1"]["result"]["turns"] == [
                {"time": "12:00", "user": "hi", "assistant": "hello"}
            ]
            assert rest["cg2"]["result"]["session_id"] == "sess-2"
            assert all(tid != event_loop_tid for tid in seen_tids.values())
    finally:
        release.set()
        memory.list_conversations = orig_list_conv  # type: ignore[method-assign]
        memory.get_conversation = orig_get_conv  # type: ignore[method-assign]
        await daemon.stop()
        memory.close()


def test_memory_database_programming_error_rolls_back_and_close_resets_schema_flags(
    tmp_path: Path,
) -> None:
    """ProgrammingError on open conn rolls back/closes cleanly; close() resets schema flags."""
    import sqlite3

    db_path = tmp_path / "memory.db"
    db = MemoryDatabase(db_path)
    try:
        db.ensure_schema()
        db.add_fact("User likes clean shutdowns", category="preference")

        with pytest.raises(sqlite3.ProgrammingError):
            with db._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("SELECT * FROM memory_facts WHERE id = ?", ("a", "extra_bind"))
        assert db._conn_box[0] is None

        # Next operation opens a fresh WAL connection without stuck write locks
        facts = db.list_facts()
        assert len(facts) == 1

        # Close resets _schema_ensured/_wal_configured so externally replaced empty DB self-heals
        db.close()
        assert db._schema_ensured is False
        assert db._wal_configured is False
        db_path.unlink()
        sqlite3.connect(str(db_path)).close()

        assert db.list_facts() == []
        with db._connect() as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(mode).lower() == "wal"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_daemon_start_acquires_lock_before_storage_and_closes_memory_on_bind_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lock-first startup avoids touching live storage, and bind failure closes SQLite handles."""
    from clea.core import auth
    from clea.core import daemon as daemon_mod
    from clea.core.daemon import build_daemon

    # 1. Second daemon fails lock acquire BEFORE ensure_initialized opens memory.db
    first = build_daemon(
        host="127.0.0.1",
        port=0,
        provider=_ScriptedProvider([]),
        memory=MemoryStore(base_dir=tmp_path),
    )
    await first.start()
    try:
        second_mem = MemoryStore(base_dir=tmp_path)
        second = build_daemon(
            host="127.0.0.1",
            port=0,
            provider=_ScriptedProvider([]),
            memory=second_mem,
        )
        with pytest.raises(auth.DaemonAlreadyRunningError):
            await second.start()
        assert second_mem.memory_db._conn_box[0] is None
    finally:
        await first.stop()

    # 2. Bind failure after storage init closes memory_db cleanly
    bind_dir = tmp_path / "bind_fail"
    mem = MemoryStore(base_dir=bind_dir)
    d_fail = build_daemon(
        host="127.0.0.1",
        port=0,
        provider=_ScriptedProvider([]),
        memory=mem,
    )

    async def _boom_serve(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("Simulated port already in use")

    monkeypatch.setattr(daemon_mod, "serve", _boom_serve)
    with pytest.raises(OSError, match="Simulated port already in use"):
        await d_fail.start()
    assert mem.memory_db._conn_box[0] is None


@pytest.mark.asyncio
async def test_consolidation_cache_thread_safety_and_async_memory_status_offload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent load/save never clobbers fresh state, and memory RPCs offload status calls."""
    import websockets

    from clea.core.daemon import build_daemon
    from clea.memory.consolidation import ConsolidationManager

    mem = MemoryStore(base_dir=tmp_path)
    mem.ensure_initialized()
    mgr = ConsolidationManager(memory=mem, provider=_ScriptedProvider([]))
    mgr.save_state({"last_consolidated_at": "2026-01-01T00:00:00Z", "sessions": {}})
    mgr.save_pending({"sessions": {}})

    # Simulate stale read racing a newer save_state via generation guard
    real_read_text = Path.read_text
    raced = {"done": False}

    def _racing_read_text(path_self: Path, *args: Any, **kwargs: Any) -> str:
        text = real_read_text(path_self, *args, **kwargs)
        if path_self == mgr.state_file and not raced["done"]:
            raced["done"] = True
            mgr.save_state(
                {
                    "last_consolidated_at": "2026-12-24T12:00:00Z",
                    "sessions": {"s1": {"status": "completed"}},
                }
            )
        return text

    mgr._state_cache = None
    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_text", _racing_read_text)
        _ = mgr.load_state()
    latest = mgr.load_state()
    assert latest["last_consolidated_at"] == "2026-12-24T12:00:00Z"
    assert "s1" in latest["sessions"]

    # Verify memory.get, memory.facts, memory.status run get_status/get_detailed_status off-loop
    daemon = build_daemon(
        host="127.0.0.1",
        port=0,
        provider=_ScriptedProvider([]),
        memory=mem,
    )
    event_loop_tid = threading.get_ident()
    seen_tids: dict[str, int] = {}
    orig_status = daemon.consolidation.get_status
    orig_detailed = daemon.consolidation.get_detailed_status

    def _tracked_status() -> tuple[str | None, str | None]:
        seen_tids["get_status"] = threading.get_ident()
        return orig_status()

    def _tracked_detailed() -> dict[str, Any]:
        seen_tids["get_detailed_status"] = threading.get_ident()
        return orig_detailed()

    daemon.consolidation.get_status = _tracked_status  # type: ignore[method-assign]
    daemon.consolidation.get_detailed_status = _tracked_detailed  # type: ignore[method-assign]
    await daemon.start()
    try:
        uri = f"ws://127.0.0.1:{daemon.bound_port}"
        subprotocols = ["clea.v1", f"clea.token.{daemon.token}"]
        async with websockets.connect(uri, subprotocols=subprotocols) as ws:
            for req_id, method in (
                ("m1", "memory.get"),
                ("m2", "memory.facts"),
                ("m3", "memory.status"),
            ):
                await ws.send(json.dumps({"frame_type": "request", "id": req_id, "method": method}))
                resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert resp["ok"] is True
        assert seen_tids["get_status"] != event_loop_tid
        assert seen_tids["get_detailed_status"] != event_loop_tid
    finally:
        await daemon.stop()


@pytest.mark.asyncio
async def test_winrt_media_backend_retry_failure_does_not_cache_broken_manager() -> None:
    """WinRTMediaVerificationBackend must not cache a retry manager if get_current_session fails."""
    import importlib

    from clea.tools.guards import WinRTMediaVerificationBackend

    class _StaleManager:
        def get_current_session(self) -> Any:
            raise RuntimeError("stale broker proxy")

    class _BrokenRetryManager:
        def get_current_session(self) -> Any:
            raise RuntimeError("retry broker failed")

    class _FakeMgrCls:
        @staticmethod
        async def request_async() -> Any:
            return _BrokenRetryManager()

    class _FakeControlMod:
        GlobalSystemMediaTransportControlsSessionManager = _FakeMgrCls

    backend = WinRTMediaVerificationBackend(module_loader=importlib.import_module)
    backend._cached_manager = _StaleManager()

    with pytest.raises(RuntimeError, match="retry broker failed"):
        await backend._query_session_async(_FakeControlMod())
    assert backend._cached_manager is None


def test_should_escalate_view_unchanged_and_media_helper_cover_ui_batch_ops_and_keys() -> None:
    """Verify ui_batch op/gui_action escalation checks and press_keys/wait GSMTC filtering."""
    from clea.core.circuit_breaker import should_escalate_view_unchanged

    # Non-click ui_batch ops must NOT escalate to visual grounding
    for steps in (
        [{"op": "wait_ms", "ms": 200}],
        [{"op": "wait", "seconds": 0.2}],
        [{"op": "type_text", "text": "hello"}],
        [{"op": "scroll", "delta": -3}],
        [{"op": "gui_action", "gui_action": "scroll", "delta": -2}],
        [{"op": "ui_act", "ref": "e1", "action": "press", "key": "Enter"}],
        [{"op": "open_url", "url": "https://example.com"}],
    ):
        assert (
            should_escalate_view_unchanged(
                "ui_batch",
                {"steps": steps},
                {"ok": True, "view_changed": False},
            )
            is False
        ), f"Unexpected escalation for {steps}"

    # Click-like ui_batch steps MUST escalate
    assert (
        should_escalate_view_unchanged(
            "ui_batch",
            {
                "steps": [
                    {"op": "wait_ms", "ms": 100},
                    {"op": "ui_act", "ref": "e1", "action": "click"},
                ]
            },
            {"ok": True, "view_changed": False},
        )
        is True
    )

    # AgentLoop._should_include_media_for_call for press_keys, wait, and ui_batch ops
    assert AgentLoop._should_include_media_for_call("gui_action", {"action": "wait"}) is False
    assert (
        AgentLoop._should_include_media_for_call(
            "gui_action", {"action": "press_keys", "keys": ["ctrl", "c"]}
        )
        is False
    )
    assert (
        AgentLoop._should_include_media_for_call(
            "gui_action", {"action": "press_keys", "keys": ["backspace"]}
        )
        is False
    )
    assert (
        AgentLoop._should_include_media_for_call(
            "gui_action", {"action": "press_keys", "keys": ["space"]}
        )
        is True
    )
    assert (
        AgentLoop._should_include_media_for_call(
            "gui_action", {"action": "press_keys", "keys": ["media_play_pause"]}
        )
        is True
    )
    assert (
        AgentLoop._should_include_media_for_call(
            "ui_batch",
            {
                "steps": [
                    {"op": "wait_ms", "ms": 200},
                    {"op": "scroll", "delta": -3},
                    {"op": "gui_action", "gui_action": "type_text", "text": "hello"},
                    {"op": "press_keys", "keys": ["ctrl", "a"]},
                ]
            },
        )
        is False
    )
    assert (
        AgentLoop._should_include_media_for_call(
            "ui_batch",
            {"steps": [{"op": "press_keys", "keys": ["media_next"]}]},
        )
        is True
    )
