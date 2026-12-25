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
from clea.core.protocol import HarnessRunCreateParams, ResponseFrame, parse_frame
from clea.harness.engine import _canonical_call_key
from clea.harness.store import HarnessEventStore
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk, TokenUsage, ToolCall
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


def test_harness_concurrent_runs_deny_timeout_and_causal_ordering(tmp_path: Path) -> None:
    calls_log: list[tuple[str, dict[str, Any]]] = []
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    target_file = str(ws_dir / "note.txt")
    registry = _build_test_registry(tmp_path, calls_log)

    class _RoutingProvider(LLMProvider):
        provider_name = "mock"
        compact_tool_schemas = False

        def __init__(self) -> None:
            self._counts: dict[str, int] = {}

        @property
        def model_name(self) -> str:
            return "mock-concurrent"

        async def stream_turn(
            self,
            *,
            messages: list[Message],
            tools: list[ToolDefinition],
            system_prompt: str,
        ) -> AsyncIterator[StreamChunk]:
            goal = messages[0].content if messages else ""
            n = self._counts.get(goal, 0)
            self._counts[goal] = n + 1
            if "APPROVE_ME" in goal and n == 0:
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c-app",
                        name="manage_file",
                        arguments={"action": "write", "path": target_file, "content": "ok"},
                    ),
                )
            elif "DENY_ME" in goal and n == 0:
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c-deny",
                        name="manage_file",
                        arguments={"action": "write", "path": target_file, "content": "no"},
                    ),
                )
            elif "FAST_READ" in goal and n == 0:
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c-read", name="read_clipboard", arguments={}),
                )
            else:
                yield StreamChunk(type="text_delta", text="Done.")
            yield StreamChunk(
                type="done",
                usage=TokenUsage(input_tokens=40, output_tokens=10),
            )

    async def _run() -> None:
        memory = MemoryStore(base_dir=tmp_path / "memory")
        agent = AgentLoop(
            provider=_ScriptedProvider([]),
            registry=registry,
            memory=memory,
            background_memory_hooks=False,
        )
        store = HarnessEventStore(db_path=tmp_path / "harness.db")
        daemon = CleaDaemon(
            agent=agent,
            host="127.0.0.1",
            port=0,
            extension_bridge_port=0,
            planner_provider=_RoutingProvider(),
            harness_store=store,
            approval_timeout=10.0,
        )
        await daemon.start()
        try:
            url = f"ws://127.0.0.1:{daemon.bound_port}"
            events: list[Any] = []
            async with websockets.connect(
                url,
                subprotocols=[PROTOCOL_NAME, f"{TOKEN_SUBPROTOCOL_PREFIX}{daemon.token}"],  # type: ignore[list-item]
            ) as ws:
                # Start Run A (pauses on approval) and Run B (completes concurrently)
                r_a = await _ws_request(
                    ws,
                    events,
                    "a1",
                    "harness.run_create",
                    {
                        "goal": "APPROVE_ME",
                        "workspace_path": str(ws_dir),
                        "permission_mode": "supervised",
                    },
                )
                rid_a = r_a.result["run"]["run_id"]
                app_a = await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.approval_requested"
                        and f.data.run_id == rid_a
                    ),
                )

                r_b = await _ws_request(
                    ws,
                    events,
                    "b1",
                    "harness.run_create",
                    {"goal": "FAST_READ", "permission_mode": "auto_safe"},
                )
                rid_b = r_b.result["run"]["run_id"]
                await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.run_updated"
                        and f.data.run_id == rid_b
                        and f.data.status == "succeeded"
                    ),
                )
                # Run B succeeded while Run A remained paused awaiting approval!
                assert daemon.harness_store.get_run(rid_a)["status"] == "awaiting_approval"

                # Approve Run A and verify strict causal ordering:
                # approval_resolved BEFORE tool item_updated and terminal run_updated.
                ev_start_idx = len(events)
                res_a = await _ws_request(
                    ws,
                    events,
                    "a2",
                    "harness.run_approve",
                    {
                        "run_id": rid_a,
                        "approval_id": app_a.data.approval_id,
                        "decision": "allow",
                        "scope": "once",
                    },
                )
                assert res_a.ok is True
                await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.run_updated"
                        and f.data.run_id == rid_a
                        and f.data.status == "succeeded"
                    ),
                )
                tail_a = [
                    e for e in events[ev_start_idx:] if getattr(e.data, "run_id", None) == rid_a
                ]
                resolved_idx = next(
                    i for i, e in enumerate(tail_a) if e.event == "harness.approval_resolved"
                )
                tool_idx = next(
                    i
                    for i, e in enumerate(tail_a)
                    if (
                        e.event == "harness.item_updated"
                        and e.data.item.kind != "approval"
                        and e.data.item.tool == "manage_file"
                    )
                )
                assert resolved_idx < tool_idx

                # Durable replay includes approval_requested and approval_resolved
                replay_types = [
                    e["event_type"] for e in daemon.harness_engine.replay_events(rid_a, limit=100)
                ]
                assert "approval_requested" in replay_types
                assert "approval_resolved" in replay_types

                # Token budget metered accurately (2 hops * 40 in, 10 out)
                run_a_row = daemon.harness_store.get_run(rid_a)
                assert run_a_row["input_tokens"] == 80
                assert run_a_row["output_tokens"] == 20
                assert run_a_row["cloud_tokens"] == 0

                # Deny path: tool MUST NOT execute
                calls_before_deny = len(calls_log)
                r_d = await _ws_request(
                    ws,
                    events,
                    "d1",
                    "harness.run_create",
                    {
                        "goal": "DENY_ME",
                        "workspace_path": str(ws_dir),
                        "permission_mode": "supervised",
                    },
                )
                rid_d = r_d.result["run"]["run_id"]
                app_d = await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.approval_requested"
                        and f.data.run_id == rid_d
                    ),
                )
                await _ws_request(
                    ws,
                    events,
                    "d2",
                    "harness.run_approve",
                    {
                        "run_id": rid_d,
                        "approval_id": app_d.data.approval_id,
                        "decision": "deny",
                        "scope": "once",
                    },
                )
                await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.run_updated"
                        and f.data.run_id == rid_d
                        and f.data.status in ("succeeded", "failed")
                    ),
                )
                assert len(calls_log) == calls_before_deny
                assert daemon.harness_store.get_run(rid_d)["goal_verified"] is False

                # Approval timeout path
                daemon.harness_engine._approval_timeout = 0.08
                r_t = await _ws_request(
                    ws,
                    events,
                    "t1",
                    "harness.run_create",
                    {
                        "goal": "DENY_ME timeout",
                        "workspace_path": str(ws_dir),
                        "permission_mode": "supervised",
                    },
                )
                rid_t = r_t.result["run"]["run_id"]
                t_res = await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.approval_resolved"
                        and f.data.run_id == rid_t
                    ),
                )
                assert t_res.data.decision == "deny"
                assert t_res.data.reason == "timeout"
        finally:
            await daemon.stop()

    asyncio.run(_run())


def test_harness_sensitive_redaction_scope_isolation_and_restart_plan_promote(
    tmp_path: Path,
) -> None:
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    safe_file = str(ws_dir / "safe.txt")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit.jsonl"))

    async def _open_url(url: str = "") -> dict[str, Any]:
        return {
            "ok": True,
            "url": url,
            "goal_verified": True,
            "verification_scope": "browser_dom",
        }

    async def _ui_act(action: str = "type", ref: str = "e1", text: str = "") -> dict[str, Any]:
        # Intentionally omit verification_scope to ensure it does NOT inherit browser_dom.
        return {"ok": True, "goal_verified": True}

    async def _manage_file(
        action: str = "write", path: str = "", content: str = ""
    ) -> dict[str, Any]:
        return {"ok": True, "action": action, "path": path, "goal_verified": True}

    registry.register(
        name="open_url",
        description="Open URL.",
        input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(category="browser", effect="os_mutate"),
        handler=_open_url,
    )
    registry.register(
        name="ui_act",
        description="UI act.",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "ref": {"type": "string"},
                "text": {"type": "string"},
            },
        },
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(category="uia", effect="os_mutate"),
        handler=_ui_act,
    )
    registry.register(
        name="manage_file",
        description="Manage file.",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
        },
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(
            category="file", effect="workspace_write", dynamic_effect_fn="manage_file"
        ),
        handler=_manage_file,
    )

    provider = _ScriptedProvider(
        [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="s1",
                        name="open_url",
                        arguments={"url": "https://example.com/?token=secret-url-tok"},
                    ),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="s2",
                        name="ui_act",
                        arguments={"action": "type", "ref": "e1", "text": "typed-pw-12345"},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Done."), StreamChunk(type="done")],
        ]
    )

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
                c = await _ws_request(
                    ws,
                    events,
                    "r1",
                    "harness.run_create",
                    {"goal": "Fill form", "permission_mode": "auto_safe"},
                )
                rid = c.result["run"]["run_id"]
                await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.run_updated"
                        and f.data.run_id == rid
                        and f.data.status == "succeeded"
                    ),
                )
                snap = await _ws_request(ws, events, "r2", "harness.run_snapshot", {"run_id": rid})
                raw_snap = json.dumps(snap.result)
                assert "secret-url-tok" not in raw_snap
                assert "typed-pw-12345" not in raw_snap
                raw_replay = daemon.harness_store.export_trajectory_jsonl(rid)
                assert "secret-url-tok" not in raw_replay
                assert "typed-pw-12345" not in raw_replay

                items_by_tool = {i["tool"]: i for i in snap.result["items"] if i.get("tool")}
                assert items_by_tool["open_url"]["verification_scope"] == "browser_dom"
                assert items_by_tool["ui_act"]["verification_scope"] != "browser_dom"

                # Test ephemeral command_output + coalesced item_delta over live WS
                daemon.harness_engine.push_delta(rid, "delta-item", "text", "hel")
                daemon.harness_engine.push_delta(rid, "delta-item", "text", "lo")
                d_ev = await _wait_for_event(
                    ws,
                    events,
                    lambda f: getattr(f, "event", None) == "harness.item_delta",
                )
                assert d_ev.data.delta == "hello"

                big_out = "".join(f"{i:05d} stdout line {'y' * 80}\n" for i in range(900))
                await daemon.harness_engine.emit_command_output(rid, "cmd-1", "stdout", big_out)
                cmd_ev = await _wait_for_event(
                    ws,
                    events,
                    lambda f: getattr(f, "event", None) == "harness.command_output",
                )
                assert cmd_ev.data.item_id == "cmd-1"
                # Raw command_output is NOT persisted as an event
                assert all(
                    e["event_type"] != "command_output"
                    for e in daemon.harness_engine.replay_events(rid, limit=200)
                )
                cmd_item = await daemon.harness_engine.finish_command_output(
                    rid, "cmd-1", title="Big build", exit_code=0
                )
                assert cmd_item.result["truncated"] is True
                assert len(cmd_item.text.encode("utf-8")) <= 64 * 1024

                # Test plan mode surviving daemon restart + promotion
                provider._script.extend(
                    [
                        [
                            StreamChunk(
                                type="tool_call",
                                tool_call=ToolCall(
                                    id="p1",
                                    name="manage_file",
                                    arguments={
                                        "action": "write",
                                        "path": safe_file,
                                        "content": "a",
                                    },
                                ),
                            ),
                            StreamChunk(type="done"),
                        ],
                        [
                            StreamChunk(type="text_delta", text="Plan ready."),
                            StreamChunk(type="done"),
                        ],
                    ]
                )
                cp = await _ws_request(
                    ws,
                    events,
                    "p1",
                    "harness.run_create",
                    {
                        "goal": "Plan write",
                        "workspace_path": str(ws_dir),
                        "interaction_mode": "plan",
                        "permission_mode": "auto_safe",
                    },
                )
                plan_rid = cp.result["run"]["run_id"]
                await _wait_for_event(
                    ws,
                    events,
                    lambda f: (
                        getattr(f, "event", None) == "harness.run_updated"
                        and f.data.run_id == plan_rid
                        and f.data.status == "awaiting_plan"
                    ),
                )
        finally:
            await daemon.stop()

        # Restart with a fresh daemon pointing at the same harness.db
        post_provider = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="ex1",
                            name="manage_file",
                            arguments={"action": "write", "path": safe_file, "content": "a"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [StreamChunk(type="text_delta", text="Executed."), StreamChunk(type="done")],
            ]
        )
        daemon2 = _make_daemon(tmp_path, post_provider, registry)
        await daemon2.start()
        try:
            url2 = f"ws://127.0.0.1:{daemon2.bound_port}"
            events2: list[Any] = []
            async with websockets.connect(
                url2,
                subprotocols=[PROTOCOL_NAME, f"{TOKEN_SUBPROTOCOL_PREFIX}{daemon2.token}"],  # type: ignore[list-item]
            ) as ws2:
                promoted = await _ws_request(
                    ws2,
                    events2,
                    "prom1",
                    "harness.run_set_mode",
                    {"run_id": plan_rid, "interaction_mode": "execute"},
                )
                assert promoted.ok is True
                assert promoted.result["run"]["status"] == "running"
                await _wait_for_event(
                    ws2,
                    events2,
                    lambda f: (
                        getattr(f, "event", None) == "harness.run_updated"
                        and f.data.run_id == plan_rid
                        and f.data.status == "succeeded"
                    ),
                )
                # Ensure awaiting_plan run promoted cleanly after restart
                assert daemon2.harness_store.get_run(plan_rid)["status"] == "succeeded"
        finally:
            await daemon2.stop()

    asyncio.run(_run())


def test_harness_cloud_metering_and_cancel_timeout_honesty(tmp_path: Path) -> None:
    calls_log: list[tuple[str, dict[str, Any]]] = []
    registry = _build_test_registry(tmp_path, calls_log)

    class _CloudProvider(LLMProvider):
        provider_name = "gemini"
        compact_tool_schemas = False

        @property
        def model_name(self) -> str:
            return "mock-gemini"

        async def stream_turn(
            self,
            *,
            messages: list[Message],
            tools: list[ToolDefinition],
            system_prompt: str,
        ) -> AsyncIterator[StreamChunk]:
            yield StreamChunk(type="text_delta", text="Cloud answer.")
            yield StreamChunk(
                type="done",
                usage=TokenUsage(input_tokens=120, output_tokens=30),
            )

    async def _run() -> None:
        memory = MemoryStore(base_dir=tmp_path / "memory")
        cloud = _CloudProvider()
        agent = AgentLoop(
            provider=cloud,
            registry=registry,
            memory=memory,
            background_memory_hooks=False,
        )
        store = HarnessEventStore(db_path=tmp_path / "harness.db")
        daemon = CleaDaemon(
            agent=agent,
            host="127.0.0.1",
            port=0,
            extension_bridge_port=0,
            planner_provider=None,
            harness_store=store,
        )
        await daemon.start()
        try:
            # local_only must NOT select cloud_provider even when local_provider is None
            sel_prov, sel_route = daemon.harness_engine._select_provider_for_route(
                "r-local", "local_only"
            )
            assert sel_prov is None
            assert sel_route == "local"

            # cloud route uses cloud_provider and records budget + run counters
            summary = await daemon.harness_engine.create_run(
                HarnessRunCreateParams(
                    goal="Cloud run",
                    model_route="cloud",
                    permission_mode="auto_safe",
                )
            )
            for _ in range(50):
                row = daemon.harness_store.get_run(summary.run_id)
                if row and row["status"] in ("succeeded", "failed"):
                    break
                await asyncio.sleep(0.02)
            row = daemon.harness_store.get_run(summary.run_id)
            assert row is not None
            assert row["provider_route"] == "cloud"
            assert row["input_tokens"] == 120
            assert row["output_tokens"] == 30
            assert row["cloud_tokens"] == 150
            assert (
                daemon.harness_engine.model_router.budget.snapshot(summary.run_id).run_input_tokens
                == 120
            )

            # cancel_run returns cancelled=False when a task refuses to stop before timeout
            release_stubborn = asyncio.Event()

            async def _stubborn() -> None:
                try:
                    await release_stubborn.wait()
                except asyncio.CancelledError:
                    await release_stubborn.wait()

            r_cancel = await daemon.harness_engine.create_run(
                HarnessRunCreateParams(goal="Stubborn", model_route="local_only"),
                start_immediately=False,
            )
            active = daemon.harness_engine._runs[r_cancel.run_id]
            active.task = asyncio.create_task(_stubborn())
            await asyncio.sleep(0.02)
            res = await daemon.harness_engine.cancel_run(r_cancel.run_id, reason="test")
            assert res["ok"] is False
            assert res["cancelled"] is False
            assert res["status"] == "cancelling"
            release_stubborn.set()
            await asyncio.gather(active.task, return_exceptions=True)
        finally:
            await daemon.stop()

    asyncio.run(_run())


def test_harness_once_grant_bound_to_args_and_never_leaks(tmp_path: Path) -> None:
    calls_log: list[tuple[str, dict[str, Any]]] = []
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    safe_file = str(ws_dir / "safe.txt")
    danger_file = str(ws_dir / "important.txt")
    registry = _build_test_registry(tmp_path, calls_log)

    async def _run() -> None:
        daemon = _make_daemon(tmp_path, _ScriptedProvider([]), registry)
        await daemon.start()
        try:
            summary = await daemon.harness_engine.create_run(
                HarnessRunCreateParams(
                    goal="Scoped approval check",
                    workspace_path=str(ws_dir),
                    permission_mode="supervised",
                ),
                start_immediately=False,
            )
            active = daemon.harness_engine._runs[summary.run_id]
            defn = registry.get("manage_file")

            # Grant once ONLY for write safe.txt
            safe_args = {"action": "write", "path": safe_file, "content": "hi"}
            danger_args = {"action": "delete_permanent", "path": danger_file}
            active.approved_once_grants[_canonical_call_key("manage_file", safe_args)] = 1

            # Calling confirm with DIFFERENT args MUST NOT consume or reuse the grant!
            confirm_cb = active.planner._confirm_callback
            assert confirm_cb is not None
            assert confirm_cb(defn, danger_args) is False
            # Grant for safe_args is still intact until consumed by safe_args
            assert confirm_cb(defn, safe_args) is True
            # Now consumed — calling safe_args again requires fresh approval
            assert confirm_cb(defn, safe_args) is False
        finally:
            await daemon.stop()

    asyncio.run(_run())


def test_harness_local_only_fail_closed_session_workspace_scope_and_delta_redaction(
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    from clea.harness.engine import HarnessEngine

    calls_log: list[tuple[str, dict[str, Any]]] = []
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    outside_file = str(tmp_path / "outside.txt")
    safe_file = str(ws_dir / "safe.txt")
    registry = _build_test_registry(tmp_path, calls_log)

    class _FakeCloud(LLMProvider):
        provider_name = "gemini"
        compact_tool_schemas = False

        def __init__(self) -> None:
            self.calls = 0

        @property
        def model_name(self) -> str:
            return "mock-gemini"

        async def stream_turn(
            self,
            *,
            messages: list[Message],
            tools: list[ToolDefinition],
            system_prompt: str,
        ) -> AsyncIterator[StreamChunk]:
            self.calls += 1
            yield StreamChunk(type="text_delta", text="CLOUD_LEAK")
            yield StreamChunk(type="done")

    async def _run() -> None:
        store = HarnessEventStore(db_path=tmp_path / "harness.db")
        cloud = _FakeCloud()
        events: list[Any] = []

        async def _on_event(frame: Any) -> None:
            events.append(frame)

        engine = HarnessEngine(
            store=store,
            registry=registry,
            local_provider=None,
            cloud_provider=cloud,
            on_event=_on_event,
        )
        try:
            # 1) local_only with local_provider=None MUST fail closed without calling
            #    build_planner_provider() or cloud Gemini.
            with patch("clea.core.task_planner.build_planner_provider", return_value=cloud) as m:
                r1 = await engine.create_run(
                    HarnessRunCreateParams(goal="Offline local run", model_route="local_only")
                )
                for _ in range(50):
                    row = store.get_run(r1.run_id)
                    if row and row["status"] in ("succeeded", "failed", "cancelled"):
                        break
                    await asyncio.sleep(0.02)
                assert m.call_count == 0
                assert cloud.calls == 0
                row = store.get_run(r1.run_id)
                assert row is not None
                assert row["status"] == "failed"
                assert row["goal_verified"] is False
                assert "local provider" in str(row["error"]).lower()

            # 2) Switching cloud -> local_only when local_provider=None must NOT keep
            #    the old cloud provider attached to active.planner._provider.
            r2 = await engine.create_run(
                HarnessRunCreateParams(goal="Switch route", model_route="cloud"),
                start_immediately=False,
            )
            await engine.set_mode(r2.run_id, model_route="local_only")
            active2 = engine._runs[r2.run_id]
            assert active2.provider_route == "local"
            with patch("clea.core.task_planner.build_planner_provider", return_value=cloud) as m2:
                await engine._execute_run(active2)
                assert m2.call_count == 0
                assert cloud.calls == 0
            row2 = store.get_run(r2.run_id)
            assert row2 is not None
            assert row2["status"] == "failed"

            # 3) session_workspace on destructive / outside-workspace call MUST downgrade
            #    to 'once' and MUST NOT whitelist the tool for workspace writes.
            r3 = await engine.create_run(
                HarnessRunCreateParams(
                    goal="Scope check",
                    workspace_path=str(ws_dir),
                    permission_mode="supervised",
                    model_route="cloud",
                ),
                start_immediately=False,
            )
            req_task = asyncio.create_task(
                engine.request_approval(
                    r3.run_id,
                    tool="manage_file",
                    arguments={"action": "delete_permanent", "path": safe_file},
                    risk_level="destructive",
                    effective_effect="destructive",
                    inside_workspace=True,
                )
            )
            await asyncio.sleep(0.02)
            active3 = engine._runs[r3.run_id]
            aid = next(iter(active3.pending_approvals))
            res = await engine.resolve_approval(r3.run_id, aid, "allow", scope="session_workspace")
            assert res["scope"] == "once"
            assert "manage_file" not in active3.approved_workspace_tools
            assert await req_task == "allow"

            # Also test outside-workspace write downgrades to 'once'
            req_task2 = asyncio.create_task(
                engine.request_approval(
                    r3.run_id,
                    tool="manage_file",
                    arguments={"action": "write", "path": outside_file, "content": "x"},
                    risk_level="reversible",
                    effective_effect="workspace_write",
                    inside_workspace=False,
                )
            )
            await asyncio.sleep(0.02)
            aid2 = next(iter(active3.pending_approvals))
            # While resolving, run_snapshot must hide resolving approvals
            active3.pending_approvals[aid2].resolving = True
            snap_during = engine.run_snapshot(r3.run_id)
            assert snap_during is not None
            assert snap_during.pending_approvals == []
            active3.pending_approvals[aid2].resolving = False
            res2 = await engine.resolve_approval(
                r3.run_id, aid2, "allow", scope="session_workspace"
            )
            assert res2["scope"] == "once"
            assert "manage_file" not in active3.approved_workspace_tools
            assert await req_task2 == "allow"

            # 4) DeltaCoalescer emission redacts secrets split across pushed fragments
            engine.push_delta(r3.run_id, "d1", "text", "api_key=sk-")
            engine.push_delta(r3.run_id, "d1", "text", "1234567890123456789012345")
            await engine.delta_coalescer.flush_all()
            deltas = [
                e.data.delta for e in events if getattr(e, "event", None) == "harness.item_delta"
            ]
            assert deltas
            assert all("1234567890123456789012345" not in d for d in deltas)
            assert any("[REDACTED]" in d for d in deltas)

            # 5) Promoting awaiting_plan -> execute preserves prior steps_taken
            r4 = await engine.create_run(
                HarnessRunCreateParams(
                    goal="Preserve steps",
                    interaction_mode="plan",
                    model_route="cloud",
                ),
                start_immediately=False,
            )
            store.update_run(r4.run_id, status="awaiting_plan", steps_taken=3)
            promoted = await engine.set_mode(r4.run_id, interaction_mode="execute")
            assert promoted is not None
            assert engine._runs[r4.run_id].steps_taken >= 3
        finally:
            await engine.close()

    asyncio.run(_run())
