"""End-to-end WebSocket protocol tests for Harness RPCs, events, approvals, and replay."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import websockets

from clea.core.agent import AgentLoop
from clea.core.auth import PROTOCOL_NAME, TOKEN_SUBPROTOCOL_PREFIX
from clea.core.daemon import CleaDaemon
from clea.core.policy import ToolPolicyMetadata
from clea.core.protocol import ResponseFrame, parse_frame
from clea.harness.store import HarnessEventStore
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk, ToolCall
from clea.tools import AuditLogger, RiskLevel, ToolDefinition, ToolRegistry


class _ScriptedProvider(LLMProvider):
    """Deterministic mocked LLM provider cycling through scripted responses."""

    provider_name = "mock"
    compact_tool_schemas = False

    def __init__(self, script: list[list[StreamChunk]]) -> None:
        self._script = list(script)
        self.calls: list[list[Message]] = []

    @property
    def model_name(self) -> str:
        return "mock-qwen"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
    ) -> AsyncIterator[StreamChunk]:
        self.calls.append(list(messages))
        if not self._script:
            yield StreamChunk(type="text_delta", text="Done.")
            yield StreamChunk(type="done")
            return
        chunks = self._script.pop(0)
        for chunk in chunks:
            yield chunk


def _build_test_registry(
    tmp_path: Path, calls_log: list[tuple[str, dict[str, Any]]]
) -> ToolRegistry:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit.jsonl"))

    async def _manage_file(
        action: str = "read", path: str = "", content: str = ""
    ) -> dict[str, Any]:
        calls_log.append(("manage_file", {"action": action, "path": path}))
        return {
            "ok": True,
            "action": action,
            "path": path,
            "goal_verified": True,
            "verification_scope": "dispatch_only",
            "summary": f"{action} {path}",
        }

    async def _read_clipboard() -> dict[str, Any]:
        calls_log.append(("read_clipboard", {}))
        return {
            "ok": True,
            "text": "hello",
            "goal_verified": True,
            "verification_scope": "dispatch_only",
        }

    registry.register(
        name="manage_file",
        description="Read or write files.",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["action", "path"],
        },
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(
            category="file",
            capability_group="file",
            effect="workspace_write",
            dynamic_effect_fn="manage_file",
        ),
        handler=_manage_file,
    )
    registry.register(
        name="read_clipboard",
        description="Read clipboard text.",
        input_schema={"type": "object", "properties": {}},
        risk_level=RiskLevel.READ_ONLY,
        policy=ToolPolicyMetadata(
            category="clipboard",
            capability_group="clipboard",
            effect="read_only",
            parallel_safe=True,
        ),
        handler=_read_clipboard,
    )
    return registry


def _make_daemon(
    tmp_path: Path,
    planner_provider: LLMProvider,
    registry: ToolRegistry,
) -> CleaDaemon:
    memory = MemoryStore(base_dir=tmp_path / "memory")
    agent = AgentLoop(
        provider=_ScriptedProvider([]),
        registry=registry,
        memory=memory,
        background_memory_hooks=False,
    )
    store = HarnessEventStore(db_path=tmp_path / "harness.db")
    return CleaDaemon(
        agent=agent,
        host="127.0.0.1",
        port=0,
        extension_bridge_port=0,
        planner_provider=planner_provider,
        harness_store=store,
        approval_timeout=10.0,
    )


async def _ws_request(
    ws: Any,
    events: list[Any],
    req_id: str,
    method: str,
    params: dict[str, Any] | None = None,
) -> ResponseFrame:
    payload: dict[str, Any] = {"frame_type": "request", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    await ws.send(json.dumps(payload))
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
        frame = parse_frame(raw)
        if isinstance(frame, ResponseFrame) and frame.id == req_id:
            return frame
        events.append(frame)


async def _wait_for_event(
    ws: Any,
    events: list[Any],
    predicate: Any,
    *,
    timeout: float = 5.0,
) -> Any:
    for ev in events:
        if predicate(ev):
            return ev
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError("Timed out waiting for expected Harness event")
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        frame = parse_frame(raw)
        events.append(frame)
        if predicate(frame):
            return frame


def test_harness_run_create_snapshot_history_and_replay(tmp_path: Path) -> None:
    calls_log: list[tuple[str, dict[str, Any]]] = []
    provider = _ScriptedProvider(
        [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c1", name="read_clipboard", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(type="text_delta", text="Clipboard checked."),
                StreamChunk(type="done"),
            ],
        ]
    )
    registry = _build_test_registry(tmp_path, calls_log)

    async def _run() -> None:
        daemon = _make_daemon(tmp_path, provider, registry)
        await daemon.start()
        try:
            url = f"ws://127.0.0.1:{daemon.bound_port}"
            events: list[Any] = []
            async with websockets.connect(
                url,
                subprotocols=[PROTOCOL_NAME, f"{TOKEN_SUBPROTOCOL_PREFIX}{daemon.token}"],  # type: ignore[list-item]
            ) as ws:
                create_resp = await _ws_request(
                    ws,
                    events,
                    "req-create",
                    "harness.run_create",
                    {
                        "goal": "Read clipboard safely",
                        "permission_mode": "auto_safe",
                        "interaction_mode": "execute",
                        "model_route": "local_only",
                    },
                )
                assert create_resp.ok is True
                run_id = create_resp.result["run"]["run_id"]
                assert create_resp.result["run"]["provider_route"] == "local"

                # Wait for terminal run_updated event
                await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.run_updated"
                        and f.data.run_id == run_id
                        and f.data.status in ("succeeded", "failed")
                    ),
                )

                # Shell snapshot lists the run
                shell_resp = await _ws_request(
                    ws, events, "req-shell", "harness.shell_snapshot", {"limit": 20}
                )
                assert shell_resp.ok is True
                assert shell_resp.result["global_seq"] > 0
                assert any(r["run_id"] == run_id for r in shell_resp.result["runs"])

                # Run snapshot returns items including goal, tool call, summary
                snap_resp = await _ws_request(
                    ws,
                    events,
                    "req-snap",
                    "harness.run_snapshot",
                    {"run_id": run_id, "limit": 80},
                )
                assert snap_resp.ok is True
                assert snap_resp.result["run"]["status"] == "succeeded"
                assert snap_resp.result["run"]["goal_verified"] is True
                kinds = [i["kind"] for i in snap_resp.result["items"]]
                assert "user_goal" in kinds
                assert "tool_call" in kinds
                assert "summary" in kinds

                # Cursor pagination via harness.run_history_page
                page_resp = await _ws_request(
                    ws,
                    events,
                    "req-page",
                    "harness.run_history_page",
                    {"run_id": run_id, "before_seq": 2, "limit": 10},
                )
                assert page_resp.ok is True
                assert len(page_resp.result["items"]) == 1
                assert page_resp.result["items"][0]["kind"] == "user_goal"
                assert page_resp.result["has_older"] is False

                # after_sequence replay returns strictly monotonic tail events
                replay = daemon.harness_engine.replay_events(run_id, after_sequence=1, limit=50)
                assert len(replay) >= 2
                seqs = [e["seq"] for e in replay]
                assert seqs == sorted(seqs)
                assert seqs[0] > 1
        finally:
            await daemon.stop()

    asyncio.run(_run())
    assert calls_log == [("read_clipboard", {})]


def test_harness_approval_plan_promote_steer_and_cancel(tmp_path: Path) -> None:
    calls_log: list[tuple[str, dict[str, Any]]] = []
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    target_file = str(ws_dir / "note.txt")

    provider = _ScriptedProvider(
        [
            # Run 1 (plan mode): proposes write -> blocked by plan mode
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="p1",
                        name="manage_file",
                        arguments={"action": "write", "path": target_file, "content": "hi"},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Plan prepared."), StreamChunk(type="done")],
            # Run 1 promoted to execute (supervised): requests approval -> session_workspace
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="e1",
                        name="manage_file",
                        arguments={"action": "write", "path": target_file, "content": "hi"},
                    ),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="e2",
                        name="manage_file",
                        arguments={"action": "write", "path": target_file, "content": "hi2"},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Writes completed."), StreamChunk(type="done")],
        ]
    )
    registry = _build_test_registry(tmp_path, calls_log)

    async def _run() -> None:
        daemon = _make_daemon(tmp_path, provider, registry)
        await daemon.start()
        try:
            url = f"ws://127.0.0.1:{daemon.bound_port}"
            events: list[Any] = []
            async with websockets.connect(
                url,
                subprotocols=[PROTOCOL_NAME, f"{TOKEN_SUBPROTOCOL_PREFIX}{daemon.token}"],  # type: ignore[list-item]
            ) as ws:
                # 1) Create run in plan + supervised mode
                c_resp = await _ws_request(
                    ws,
                    events,
                    "r1",
                    "harness.run_create",
                    {
                        "goal": "Write note file",
                        "workspace_path": str(ws_dir),
                        "interaction_mode": "plan",
                        "permission_mode": "supervised",
                    },
                )
                assert c_resp.ok is True
                rid = c_resp.result["run"]["run_id"]

                await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.run_updated"
                        and f.data.run_id == rid
                        and f.data.status == "awaiting_plan"
                    ),
                )
                assert calls_log == []  # Nothing mutated in plan mode!

                snap_plan = await _ws_request(
                    ws, events, "r2", "harness.run_snapshot", {"run_id": rid}
                )
                assert any(i["kind"] == "plan" for i in snap_plan.result["items"])

                # 2) Queue steering before promoting plan -> execute
                steer_resp = await _ws_request(
                    ws,
                    events,
                    "r3",
                    "harness.run_steer",
                    {"run_id": rid, "instruction": "Also keep formatting clean."},
                )
                assert steer_resp.ok is True
                assert steer_resp.result["accepted"] is True

                # 3) Promote plan -> execute via harness.run_set_mode
                mode_resp = await _ws_request(
                    ws,
                    events,
                    "r4",
                    "harness.run_set_mode",
                    {"run_id": rid, "interaction_mode": "execute"},
                )
                assert mode_resp.ok is True
                assert mode_resp.result["run"]["interaction_mode"] == "execute"

                # 4) First write triggers harness.approval_requested
                app_ev = await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.approval_requested"
                        and f.data.run_id == rid
                    ),
                )
                approval_id = app_ev.data.approval_id

                # Approve with session_workspace scope so second write in workspace auto-approves
                app_resp = await _ws_request(
                    ws,
                    events,
                    "r5",
                    "harness.run_approve",
                    {
                        "run_id": rid,
                        "approval_id": approval_id,
                        "decision": "allow",
                        "scope": "session_workspace",
                    },
                )
                assert app_resp.ok is True
                assert app_resp.result["resolved"] is True

                await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.approval_resolved"
                        and f.data.run_id == rid
                        and f.data.approval_id == approval_id
                    ),
                )

                # Wait for run completion (second write auto-approved by session_workspace)
                await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.run_updated"
                        and f.data.run_id == rid
                        and f.data.status == "succeeded"
                    ),
                )
                assert len(calls_log) == 2

                # 5) Create another supervised run and cancel while awaiting approval
                provider._script.append(
                    [
                        StreamChunk(
                            type="tool_call",
                            tool_call=ToolCall(
                                id="c-cancel",
                                name="manage_file",
                                arguments={"action": "write", "path": target_file, "content": "x"},
                            ),
                        ),
                        StreamChunk(type="done"),
                    ]
                )
                c2_resp = await _ws_request(
                    ws,
                    events,
                    "r6",
                    "harness.run_create",
                    {
                        "goal": "Cancelable write",
                        "workspace_path": str(ws_dir),
                        "interaction_mode": "execute",
                        "permission_mode": "supervised",
                    },
                )
                rid2 = c2_resp.result["run"]["run_id"]
                await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.approval_requested"
                        and f.data.run_id == rid2
                    ),
                )
                cancel_resp = await _ws_request(
                    ws,
                    events,
                    "r7",
                    "harness.run_cancel",
                    {"run_id": rid2, "reason": "user_stopped"},
                )
                assert cancel_resp.ok is True
                assert cancel_resp.result["cancelled"] is True
                snap2 = await _ws_request(
                    ws, events, "r8", "harness.run_snapshot", {"run_id": rid2}
                )
                assert snap2.result["run"]["status"] == "cancelled"
                assert snap2.result["run"]["goal_verified"] is False
        finally:
            await daemon.stop()

    asyncio.run(_run())


def test_daemon_reconciles_orphaned_harness_run_on_startup(tmp_path: Path) -> None:
    db_path = tmp_path / "harness.db"
    pre_store = HarnessEventStore(db_path=db_path)
    orphan = pre_store.create_run(goal="Crashed run", status="running")
    pre_store.close()

    registry = _build_test_registry(tmp_path, [])

    async def _run() -> None:
        daemon = _make_daemon(tmp_path, _ScriptedProvider([]), registry)
        await daemon.start()
        try:
            row = daemon.harness_store.get_run(orphan["run_id"])
            assert row is not None
            assert row["status"] == "failed"
            assert row["goal_verified"] is False
        finally:
            await daemon.stop()

    asyncio.run(_run())
