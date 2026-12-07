"""Deterministic unit tests for TaskPlanner, Voice-to-Planner split, sparse auto-OCR,
hardened ui_batch, anti-loop guards, and anti-repetition voice confirmations.

Zero live API calls, zero real desktop hooks, zero %LOCALAPPDATA%\\clea writes.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import mcp_types
import pytest
from websockets.asyncio.client import connect

from clea.core import auth
from clea.core.agent import AgentLoop
from clea.core.daemon import CleaDaemon
from clea.core.protocol import (
    ResponseFrame,
    TaskProgressData,
    TaskProgressEvent,
    TaskRunParams,
    TaskRunRequest,
    TaskSteerParams,
    TaskSteerRequest,
    TranscriptEvent,
    parse_frame,
)
from clea.core.task_planner import TaskPlanner
from clea.mcp import McpClientHost, McpServerConfig
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk, ToolCall
from clea.surfaces.voice.backends.base import (
    MAX_LIVE_VOICE_TOOLS,
    AudioOutputEvent,
    InterruptedEvent,
    ToolCallCancellationEvent,
    ToolCallEvent,
    TranscriptOutputEvent,
    TurnCompleteEvent,
    VoiceBackend,
    VoiceSessionConfig,
    VoiceToolDeclaration,
    VoiceToolResponse,
    live_voice_tools,
)
from clea.surfaces.voice.backends.gemini_live import GeminiLiveBackend
from clea.surfaces.voice.config import VoiceConfig
from clea.surfaces.voice.memory_hooks import BASE_VOICE_SYSTEM_INSTRUCTION
from clea.surfaces.voice.runner import VoiceRunner
from clea.tools import windows_os as wos
from clea.tools.guards import FocusPreconditionBackend, WindowContext
from clea.tools.ocr_winrt import OcrLine, OcrResult
from clea.tools.registry import AuditLogger, RiskLevel, ToolDefinition, ToolRegistry
from clea.tools.view_fingerprint import WindowViewFingerprint


class _ScriptedProvider(LLMProvider):
    """Deterministic scripted LLMProvider for TaskPlanner tests."""

    provider_name = "scripted"

    def __init__(self, turns: list[list[StreamChunk]], *, delay_s: float = 0.0) -> None:
        self._turns = list(turns)
        self._delay_s = delay_s
        self.seen_messages: list[list[Message]] = []
        self.seen_tools: list[list[str]] = []

    @property
    def model_name(self) -> str:
        return "gemini-3.8-flash-mock"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        self.seen_messages.append(list(messages))
        self.seen_tools.append([t.name for t in tools])
        if self._delay_s > 0:
            await asyncio.sleep(self._delay_s)
        chunks = self._turns.pop(0) if self._turns else [StreamChunk(type="done")]
        for chunk in chunks:
            yield chunk


class _FakeMcpClient:
    def __init__(self, tools: list[mcp_types.Tool], handler: Any) -> None:
        self._tools = tools
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __aenter__(self) -> _FakeMcpClient:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def list_tools(self, *, cursor: str | None = None) -> mcp_types.ListToolsResult:
        return mcp_types.ListToolsResult(tools=self._tools, next_cursor=None)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        read_timeout_seconds: float | None = None,
    ) -> mcp_types.CallToolResult:
        args = dict(arguments or {})
        self.calls.append((name, args))
        return await self._handler(name, args)


class _FakeVoiceBackend(VoiceBackend):
    backend_name = "fake-live"

    def __init__(self) -> None:
        self.connected_config: VoiceSessionConfig | None = None
        self.closed = False
        self.tool_responses: list[VoiceToolResponse] = []
        self._events_queue: asyncio.Queue[Any] = asyncio.Queue()
        self._cancelled_ids: set[str] = set()

    @property
    def model_name(self) -> str:
        return "fake-live-model"

    async def connect(self, config: VoiceSessionConfig) -> None:
        self.connected_config = config

    async def close(self) -> None:
        self.closed = True
        await self._events_queue.put(None)

    async def send_audio(self, pcm_bytes: bytes) -> None:
        return None

    async def send_video_frame(self, image_bytes: bytes, *, mime_type: str = "image/jpeg") -> None:
        return None

    async def send_text(self, text: str, *, end_of_turn: bool = True) -> None:
        return None

    async def send_tool_responses(self, responses: list[VoiceToolResponse]) -> None:
        self.tool_responses.extend(responses)

    def is_call_cancelled(self, call_id: str) -> bool:
        return call_id in self._cancelled_ids

    async def push(self, event: Any) -> None:
        if isinstance(event, ToolCallCancellationEvent):
            self._cancelled_ids.update(event.call_ids)
        await self._events_queue.put(event)

    async def events(self) -> AsyncIterator[Any]:
        while True:
            item = await self._events_queue.get()
            if item is None:
                break
            yield item


class _FakeAudioManager:
    def __init__(self) -> None:
        self.played: list[bytes] = []
        self.stopped_count = 0
        self.is_speaking = False
        self.resolved_input_device = None
        self.resolved_output_device = None

    def set_input_callback(self, _cb: Any) -> None:
        return None

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def start_output_stream(self) -> None:
        return None

    def stop_output_stream(self) -> None:
        return None

    def play_audio(self, pcm: bytes) -> None:
        self.is_speaking = True
        self.played.append(pcm)

    def stop_output(self) -> None:
        self.is_speaking = False
        self.stopped_count += 1


# ---------------------------------------------------------------------------
# 1. Tier 0 MCP Preferred Over GUI
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_planner_prefers_tier0_mcp_over_gui(tmp_path: Path) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    gui_called: list[str] = []
    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        handler=lambda **_kw: gui_called.append("ui_snapshot") or {"ok": True},
    )
    registry.register(
        name="ui_act",
        description="Act on UI",
        handler=lambda **_kw: gui_called.append("ui_act") or {"ok": True},
    )

    async def _mcp_exec(name: str, args: dict[str, Any]) -> mcp_types.CallToolResult:
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text=f"Created PR: {args.get('title')}")],
            is_error=False,
        )

    mcp_client = _FakeMcpClient(
        tools=[
            mcp_types.Tool(
                name="create_pull_request",
                description="Create a GitHub pull request",
                input_schema={"type": "object", "properties": {"title": {"type": "string"}}},
            )
        ],
        handler=_mcp_exec,
    )
    host = McpClientHost(
        servers=[
            McpServerConfig(
                name="github",
                transport="stdio",
                command="mock",
                tags=["github", "pull_request", "git"],
            )
        ],
        audit_logger=registry._audit,
        client_factory=lambda _cfg: mcp_client,
    )
    await host.start()

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c1",
                        name="github__create_pull_request",
                        arguments={"title": "Add MCP Host"},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(type="text_delta", text="Created the pull request on GitHub."),
                StreamChunk(type="done"),
            ],
        ]
    )

    progress_events: list[TaskProgressData] = []
    planner = TaskPlanner(
        registry=registry,
        mcp_host=host,
        provider=provider,
        on_progress=lambda p: progress_events.append(p),
    )

    result = await planner.run_task("Create a GitHub pull request titled Add MCP Host")
    assert result.ok is True
    assert result.status == "succeeded"
    assert result.goal_verified is True
    assert result.verification_scope == "mcp"
    assert result.used_tiers == ["mcp"]
    assert result.steps_taken == 1
    assert gui_called == []
    assert mcp_client.calls == [("create_pull_request", {"title": "Add MCP Host"})]
    assert "github__create_pull_request" in provider.seen_tools[0]
    assert any(p.tier == "mcp" for p in progress_events)

    await host.stop()


# ---------------------------------------------------------------------------
# 2. Grounded Fallback Ladder (b# -> e# -> o# -> v#) & Ungrounded click_at Blocked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_planner_grounded_ladder_blocks_click_at_and_escalates_to_visual_v_ref(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    executed: list[tuple[str, dict[str, Any]]] = []

    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        handler=lambda **kw: (
            executed.append(("ui_snapshot", kw))
            or {
                "ok": True,
                "source": "uia_com",
                "accessibility_coverage": "sparse",
                "ocr_element_count": 2,
                "elements": [
                    {"ref": "e1", "role": "button", "name": "Menu"},
                    {"ref": "o1", "role": "ocr_text", "name": "Library"},
                ],
            }
        ),
    )
    registry.register(
        name="ui_act",
        description="Act on ref",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: (
            executed.append(("ui_act", kw))
            or (
                {
                    "ok": True,
                    "ref": kw["ref"],
                    "name": "Library",
                    "view_changed": False,
                    "goal_verified": False,
                    "verification_scope": "in_app_view",
                }
                if kw["ref"] in {"b1", "e1", "o1"}
                else {"ok": True, "ref": kw["ref"], "view_changed": True, "goal_verified": True}
            )
        ),
    )
    registry.register(
        name="locate_visual_target",
        description="Visual grounding v#",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: (
            executed.append(("locate_visual_target", kw))
            or {
                "ok": True,
                "found": True,
                "ref": "v1",
                "matched_label": "Shuffle icon",
                "view_changed": True,
                "goal_verified": True,
                "verification_scope": "in_app_view",
            }
        ),
    )
    registry.register(
        name="gui_action",
        description="GUI input",
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["click_at", "double_click", "right_click", "type_text", "press_keys"],
                },
                "x": {"type": "number"},
                "y": {"type": "number"},
                "text": {"type": "string"},
            },
            "required": ["action"],
        },
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: executed.append(("gui_action", kw)) or {"ok": True},
    )

    provider = _ScriptedProvider(
        turns=[
            # Attempt ungrounded click_at -> MUST be rejected without calling gui_action!
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c_bad",
                        name="gui_action",
                        arguments={"action": "click_at", "x": 120, "y": 240},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            # Step 1: Browser DOM ref b1 (fails/no-op -> escalates)
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c_b1", name="ui_act", arguments={"ref": "b1", "action": "click"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            # Step 2: Inspect UI -> gets e1 + OCR o1
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c_snap", name="ui_snapshot", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            # Step 3: Click OCR o1 -> returns view_changed=False -> escalation hint injected
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c_o1", name="ui_act", arguments={"ref": "o1", "action": "click"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            # Step 4: Escalate to locate_visual_target (v1) -> succeeds with view_changed=True!
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c_v1",
                        name="locate_visual_target",
                        arguments={"target_description": "Shuffle icon", "action": "click"},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(type="text_delta", text="Clicked the Shuffle icon."),
                StreamChunk(type="done"),
            ],
        ]
    )

    planner = TaskPlanner(registry=registry, provider=provider, max_consecutive_noops=3)

    # Verify click_at / double_click / right_click are stripped from TaskPlanner tool schemas
    planner_tools = {t.name: t for t in planner.build_tool_definitions("click shuffle")}
    gui_enum = planner_tools["gui_action"].input_schema["properties"]["action"]["enum"]
    assert "click_at" not in gui_enum
    assert "double_click" not in gui_enum
    assert "right_click" not in gui_enum
    assert "x" not in planner_tools["gui_action"].input_schema["properties"]

    res = await planner.run_task("Enable shuffle in the app")
    assert res.ok is True
    assert res.goal_verified is True
    assert "browser_dom" in res.used_tiers
    assert "ocr" in res.used_tiers
    assert "visual_grounding" in res.used_tiers
    # Underlying gui_action handler was NEVER invoked for ungrounded click_at
    assert all(name != "gui_action" for name, _ in executed)
    # Tool response for rejected click_at carried ungrounded_coordinate_click_forbidden
    tool_msgs = [m for m in provider.seen_messages[-1] if m.role == "tool"]
    assert "ungrounded_coordinate_click_forbidden" in tool_msgs[0].content
    # Tool response for o1 view_changed=False carried escalation_required
    o1_payload = json.loads(tool_msgs[3].content)
    assert o1_payload["escalation_required"] == "locate_visual_target"


# ---------------------------------------------------------------------------
# 3. Sparse-UI (< 5 interactive controls) Auto-OCR in ui_snapshot
# ---------------------------------------------------------------------------


def test_ui_snapshot_auto_enables_ocr_when_fewer_than_5_interactive_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wos.clear_ui_ref_store()
    try:

        class _FakeUia:
            def __init__(self, count: int) -> None:
                self.count = count

            def is_available(self) -> bool:
                return True

            def snapshot(self, **_kw: Any) -> dict[str, Any]:
                elems = []
                by_ref = {}
                for idx in range(1, self.count + 1):
                    ref = f"e{idx}"
                    item = {
                        "ref": ref,
                        "role": "button",
                        "name": f"Btn {idx}",
                        "enabled": True,
                        "focused": False,
                        "bounds": {"x": 100 + idx * 40, "y": 100, "width": 30, "height": 20},
                        "center": {"cx": 115 + idx * 40, "cy": 110},
                        "x": 115 + idx * 40,
                        "y": 110,
                        "control_type": "Button",
                    }
                    elems.append(
                        {"ref": ref, "role": "button", "name": f"Btn {idx}", "enabled": True}
                    )
                    by_ref[ref] = item
                return {
                    "ok": True,
                    "snapshot_id": f"snap_{self.count}",
                    "hwnd": 7777,
                    "window_title": "Sparse WinUI App",
                    "elements": elems,
                    "elements_by_ref": by_ref,
                    "accessibility_coverage": "sparse" if self.count < 6 else "rich",
                    "content_element_count": self.count,
                }

        class _FakeOcr:
            def __init__(self) -> None:
                self.calls: list[int] = []

            def is_available(self) -> bool:
                return True

            def recognize_window(self, hwnd: int, *, max_lines: int = 80) -> OcrResult:
                self.calls.append(hwnd)
                return OcrResult(
                    ocr_available=True,
                    lines=[
                        OcrLine(text="Search", bbox=(50, 80, 120, 105), cx=85, cy=92),
                        OcrLine(text="Submit", bbox=(140, 80, 210, 105), cx=175, cy=92),
                    ][:max_lines],
                    capture_bounds=(0, 0, 800, 600),
                    image_size=(800, 600),
                    language="en-US",
                )

        monkeypatch.setattr(
            wos,
            "_resolve_target_process_info",
            lambda **_kw: ("customapp.exe", "Sparse WinUI App", False),
        )

        # 3 interactive controls (< 5) with default include_ocr=None -> auto-runs OCR!
        ocr_sparse = _FakeOcr()
        res_sparse = wos.ui_snapshot(
            uia_backend=_FakeUia(3),  # type: ignore[arg-type]
            ocr_backend=ocr_sparse,
            _target_hwnd=7777,
        )
        assert res_sparse["ok"] is True
        assert res_sparse["ocr_element_count"] == 2
        assert ocr_sparse.calls == [7777]
        assert [el["ref"] for el in res_sparse["elements"]] == ["e1", "e2", "e3", "o1", "o2"]

        # 6 interactive controls (>= 5) with default include_ocr=None -> skips OCR
        ocr_rich = _FakeOcr()
        res_rich = wos.ui_snapshot(
            uia_backend=_FakeUia(6),  # type: ignore[arg-type]
            ocr_backend=ocr_rich,
            _target_hwnd=7777,
        )
        assert res_rich["ok"] is True
        assert "ocr_element_count" not in res_rich
        assert ocr_rich.calls == []
        assert [el["ref"] for el in res_rich["elements"]] == ["e1", "e2", "e3", "e4", "e5", "e6"]
    finally:
        wos.clear_ui_ref_store()


# ---------------------------------------------------------------------------
# 4. Anti-Loop Guard Aborts Cleanly After Consecutive No-Ops
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_planner_anti_loop_guard_aborts_after_consecutive_noops(tmp_path: Path) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    click_count = 0

    def _stuck_act(**kw: Any) -> dict[str, Any]:
        nonlocal click_count
        click_count += 1
        return {
            "ok": True,
            "ref": kw["ref"],
            "name": "Stuck Button",
            "view_changed": False,
            "goal_verified": False,
            "verification_scope": "in_app_view",
        }

    registry.register(
        name="ui_act",
        description="Act on ref",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=_stuck_act,
    )

    # Scripted model tries to repeat the exact same stuck click 5 times in a row!
    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id=f"c{i}", name="ui_act", arguments={"ref": "e1", "action": "click"}
                    ),
                ),
                StreamChunk(type="done"),
            ]
            for i in range(5)
        ]
    )

    planner = TaskPlanner(
        registry=registry, provider=provider, max_steps=12, max_consecutive_noops=2
    )
    res = await planner.run_task("Click the stuck button")

    assert res.ok is False
    assert res.status == "failed"
    assert res.goal_verified is False
    assert res.abort_reason == "consecutive_noop_loop"
    assert click_count == 2  # Aborted immediately on the 2nd consecutive no-op (never spun to 5/12)
    assert "no-op" in res.summary.lower()


@pytest.mark.asyncio
async def test_task_planner_never_claims_goal_verified_true_when_mutating_action_failed(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    registry.register(
        name="ui_act",
        description="Act on ref",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **_kw: {
            "ok": True,
            "view_changed": False,
            "goal_verified": False,
            "verification_scope": "in_app_view",
        },
    )

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c1", name="ui_act", arguments={"ref": "e1", "action": "click"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            # LLM dishonestly tries to claim success
            [StreamChunk(type="text_delta", text="All done!"), StreamChunk(type="done")],
        ]
    )

    planner = TaskPlanner(registry=registry, provider=provider)
    res = await planner.run_task("Submit the form")
    assert res.goal_verified is False
    assert res.ok is False
    assert res.status == "failed"


# ---------------------------------------------------------------------------
# 5. Hardened ui_batch: Bounds, Focus Loss, Stale Bounds, Cancel, Fingerprint & Risk
# ---------------------------------------------------------------------------


class _SwitchableFocusBackend:
    def __init__(
        self, initial_hwnd: int, bounds: tuple[int, int, int, int] = (0, 0, 800, 600)
    ) -> None:
        self.foreground_hwnd = initial_hwnd
        self.bounds = bounds
        self.calls = 0

    def get_foreground_context(self) -> WindowContext | None:
        self.calls += 1
        return WindowContext(
            hwnd=self.foreground_hwnd,
            title=f"Win {self.foreground_hwnd}",
            process_name="app.exe",
            bounds=self.bounds,
            work_area=(0, 0, 1920, 1080),
            minimized=False,
        )

    def get_window_context(self, hwnd: int) -> WindowContext | None:
        return WindowContext(
            hwnd=hwnd,
            title=f"Win {hwnd}",
            process_name="app.exe",
            bounds=self.bounds,
            work_area=(0, 0, 1920, 1080),
            minimized=False,
        )

    def is_window_valid(self, hwnd: int) -> bool:
        return hwnd > 0

    def is_minimized(self, hwnd: int) -> bool:
        return False

    def get_extended_frame_bounds(self, hwnd: int) -> tuple[int, int, int, int] | None:
        return self.bounds

    def get_monitor_work_area(self, hwnd: int) -> tuple[int, int, int, int] | None:
        return (0, 0, 1920, 1080)

    def window_from_point(self, x: int, y: int) -> int | None:
        return self.foreground_hwnd


assert isinstance(_SwitchableFocusBackend(100), FocusPreconditionBackend)


def test_ui_batch_hardened_max6_wait_cap_fingerprint_focus_loss_stale_bounds_and_cancel(
    tmp_path: Path,
) -> None:
    wos.clear_ui_ref_store()
    try:
        # Verify registration metadata: RiskLevel.REVERSIBLE + auto_approve=True
        reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
        wos.register_windows_os_tools(reg)
        batch_def = reg.get("ui_batch")
        assert batch_def.risk_level is RiskLevel.REVERSIBLE
        assert batch_def.auto_approve is True

        # > 6 steps rejected
        with pytest.raises(ValueError, match="between 1 and 6"):
            wos.ui_batch([{"op": "wait_ms", "ms": 10}] * 7)

        # wait_ms capped <= 500 ms + single before/after WindowViewFingerprint
        waited_secs: list[float] = []
        fp_calls = 0

        def _fake_fp(_hwnd: int | None = None) -> WindowViewFingerprint:
            nonlocal fp_calls
            fp_calls += 1
            return WindowViewFingerprint(
                hwnd=100,
                dhash_hex="0" * 64 if fp_calls == 1 else "f" * 64,
                heading="Before" if fp_calls == 1 else "After",
            )

        def _fake_gui(**kw: Any) -> dict[str, Any]:
            if kw.get("action") == "wait":
                waited_secs.append(float(kw.get("seconds", 0)))
            return {"ok": True}

        snap_data = {
            "ok": True,
            "snapshot_id": "s1",
            "hwnd": 100,
            "window_title": "TestApp",
            "elements": [],
        }
        fb = _SwitchableFocusBackend(initial_hwnd=100)
        res_ok = wos.ui_batch(
            [
                {"op": "focus", "app_name": "TestApp"},
                {"op": "wait_ms", "ms": 1500},
                {"op": "gui_action", "gui_action": "press_keys", "keys": ["enter"]},
            ],
            ui_snapshot_fn=lambda **_kw: snap_data,
            gui_action_fn=_fake_gui,
            open_or_focus_fn=lambda app, _path=None, **_kw: {"ok": True, "hwnd": 100, "app": app},
            view_fingerprint_fn=_fake_fp,
            window_title_fn=lambda: "TestApp",
            focus_backend=fb,
            expected_hwnd=100,
        )
        assert res_ok["ok"] is True
        assert res_ok["status"] == "completed"
        assert res_ok["completed_steps"] == 3
        assert res_ok["aborted_at_step"] is None
        assert res_ok["abort_reason"] is None
        assert waited_secs == [0.5]  # capped at 500 ms!
        assert fp_calls == 2  # single before + single after fingerprint!
        assert res_ok["view_changed"] is True
        assert res_ok["goal_verified"] is True
        assert res_ok["verification_scope"] == "in_app_view"

        # Focus loss mid-batch aborts immediately
        fb_lose = _SwitchableFocusBackend(initial_hwnd=100)

        def _lose_focus_on_step1(**kw: Any) -> dict[str, Any]:
            fb_lose.foreground_hwnd = 999  # Different window stole focus!
            return {"ok": True}

        res_focus = wos.ui_batch(
            [
                {"op": "press_keys", "keys": ["a"]},
                {"op": "press_keys", "keys": ["b"]},
            ],
            ui_snapshot_fn=lambda **_kw: snap_data,
            gui_action_fn=_lose_focus_on_step1,
            window_title_fn=lambda: "TestApp",
            focus_backend=fb_lose,
            expected_hwnd=100,
        )
        assert res_focus["ok"] is False
        assert res_focus["status"] == "aborted_precondition"
        assert res_focus["completed_steps"] == 1
        assert res_focus["aborted_at_step"] == 1
        assert res_focus["abort_reason"] == "focus_lost"
        assert res_focus["goal_verified"] is False

        # Out-of-window point / stale bounds abort on ui_act
        wos._UI_REF_STORE.update(
            snapshot_id="s_stale",
            window_title="TestApp",
            hwnd=100,
            elements_by_ref={
                "e1": {
                    "ref": "e1",
                    "role": "button",
                    "name": "Save",
                    "x": 50,
                    "y": 50,
                    "cx": 50,
                    "cy": 50,
                    "hwnd": 100,
                    "capture_bounds": [0, 0, 800, 600],
                    "bounds": {"x": 40, "y": 40, "width": 20, "height": 20},
                },
                "o1": {
                    "ref": "o1",
                    "role": "ocr_text",
                    "name": "Save",
                    "text": "Save",
                    "x": 300,
                    "y": 300,
                    "cx": 300,
                    "cy": 300,
                    "hwnd": 100,
                    "capture_bounds": [0, 0, 800, 600],
                    "bounds": {"x": 280, "y": 290, "width": 40, "height": 20},
                },
            },
        )
        fb_moved = _SwitchableFocusBackend(initial_hwnd=100, bounds=(200, 200, 1000, 800))
        res_outside = wos.ui_batch(
            [{"op": "ui_act", "ref": "e1", "action": "click"}],
            ui_snapshot_fn=lambda **_kw: snap_data,
            gui_action_fn=_fake_gui,
            window_title_fn=lambda: "TestApp",
            focus_backend=fb_moved,
            expected_hwnd=100,
        )
        assert res_outside["ok"] is False
        assert res_outside["status"] == "aborted_precondition"
        assert res_outside["aborted_at_step"] == 0
        assert res_outside["abort_reason"] == "target_point_outside_window"
        assert res_outside["goal_verified"] is False

        res_stale = wos.ui_batch(
            [{"op": "ui_act", "ref": "o1", "action": "click"}],
            ui_snapshot_fn=lambda **_kw: snap_data,
            gui_action_fn=_fake_gui,
            window_title_fn=lambda: "TestApp",
            focus_backend=fb_moved,
            expected_hwnd=100,
        )
        assert res_stale["ok"] is False
        assert res_stale["status"] == "aborted_precondition"
        assert res_stale["aborted_at_step"] == 0
        assert res_stale["abort_reason"] == "window_bounds_changed"
        assert res_stale["goal_verified"] is False

        # os.cancel_inflight cancellation event aborts immediately
        cancel_ev = threading.Event()
        cancel_ev.set()
        res_cancel = wos.ui_batch(
            [{"op": "wait_ms", "ms": 50}],
            ui_snapshot_fn=lambda **_kw: snap_data,
            gui_action_fn=_fake_gui,
            window_title_fn=lambda: "TestApp",
            focus_backend=_SwitchableFocusBackend(initial_hwnd=100),
            expected_hwnd=100,
            cancel_event=cancel_ev,
        )
        assert res_cancel["ok"] is False
        assert res_cancel["status"] == "cancelled"
        assert res_cancel["cancelled"] is True
        assert res_cancel["completed_steps"] == 0
        assert res_cancel["aborted_at_step"] == 0
        assert res_cancel["abort_reason"] == "os_action_cancelled"
        assert res_cancel["goal_verified"] is False
    finally:
        wos.clear_ui_ref_store()


# ---------------------------------------------------------------------------
# 6. Mid-Flight task.steer and task.cancel Over Daemon WebSocket
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daemon_task_run_midflight_steer_and_cancel(tmp_path: Path) -> None:
    memory = MemoryStore(base_dir=tmp_path / "memory")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    step1_started = asyncio.Event()
    allow_step1_finish = asyncio.Event()

    async def _step_tool(label: str = "") -> dict[str, Any]:
        step1_started.set()
        await allow_step1_finish.wait()
        return {"ok": True, "label": label, "view_changed": True, "goal_verified": True}

    registry.register(
        name="ui_act",
        description="Act on UI",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda ref="e1", action="click", value=None: _step_tool(f"{ref}:{action}:{value}"),
    )

    steer_provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="s1", name="ui_act", arguments={"ref": "e1", "action": "click"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(type="text_delta", text="Applied your steering and finished."),
                StreamChunk(type="done"),
            ],
        ]
    )

    agent = AgentLoop(provider=steer_provider, registry=registry, memory=memory)
    daemon = CleaDaemon(
        agent=agent,
        host="127.0.0.1",
        port=0,
        token="test-task-token",
        token_file=tmp_path / "session_token",
        lock_file=tmp_path / "daemon.lock",
        extension_bridge_port=None,
        mcp_config_path=tmp_path / "no_mcp.json",
    )
    await daemon.start()
    try:
        uri = f"ws://127.0.0.1:{daemon.bound_port}"
        async with connect(uri, subprotocols=auth.client_subprotocols("test-task-token")) as ws:
            run_req = TaskRunRequest(
                params=TaskRunParams(goal="Click e1 then finish", task_id="task-steer-1")
            )
            await ws.send(run_req.model_dump_json())
            await asyncio.wait_for(step1_started.wait(), timeout=3.0)

            # Send task.steer on the SAME WebSocket while task.run is in-flight!
            steer_req = TaskSteerRequest(
                params=TaskSteerParams(
                    task_id="task-steer-1",
                    instruction="Actually open Settings instead",
                )
            )
            await ws.send(steer_req.model_dump_json())

            progress_seen: list[TaskProgressEvent] = []
            steer_resp: ResponseFrame | None = None
            run_resp: ResponseFrame | None = None

            while steer_resp is None:
                frame = parse_frame(await asyncio.wait_for(ws.recv(), timeout=5.0))
                if isinstance(frame, TaskProgressEvent):
                    progress_seen.append(frame)
                elif isinstance(frame, ResponseFrame) and frame.id == steer_req.id:
                    steer_resp = frame

            assert steer_resp.ok is True
            assert steer_resp.result["accepted"] is True

            # Let step 1 finish so planner drains steering before hop 2
            allow_step1_finish.set()

            while run_resp is None:
                frame = parse_frame(await asyncio.wait_for(ws.recv(), timeout=5.0))
                if isinstance(frame, TaskProgressEvent):
                    progress_seen.append(frame)
                elif isinstance(frame, ResponseFrame) and frame.id == run_req.id:
                    run_resp = frame

            assert run_resp.ok is True
            assert run_resp.result["status"] == "succeeded"
            assert run_resp.result["goal_verified"] is True
            assert len(progress_seen) >= 2
            # Verify steering message was injected into hop 2 messages
            hop2_texts = [m.content for m in steer_provider.seen_messages[1]]
            assert any("Actually open Settings instead" in t for t in hop2_texts)
    finally:
        await daemon.stop()


@pytest.mark.asyncio
async def test_task_planner_cancel_triggers_os_cancel_inflight(tmp_path: Path) -> None:
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    cancel_reasons: list[str] = []
    started = asyncio.Event()

    async def _blocking_act(**_kw: Any) -> dict[str, Any]:
        started.set()
        await asyncio.sleep(30.0)
        return {"ok": True}

    registry.register(
        name="ui_act",
        description="Blocking UI act",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=_blocking_act,
    )

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c1", name="ui_act", arguments={"ref": "e1", "action": "click"}
                    ),
                ),
                StreamChunk(type="done"),
            ]
        ]
    )
    planner = TaskPlanner(
        registry=registry,
        provider=provider,
        on_cancel_inflight=lambda r: cancel_reasons.append(r),
    )

    run_task = asyncio.create_task(planner.run_task("Long task", task_id="task-cancel-1"))
    await asyncio.wait_for(started.wait(), timeout=3.0)

    cancel_res = await planner.cancel("task-cancel-1", reason="user_barge_in")
    assert cancel_res["cancelled"] is True
    assert cancel_reasons == ["user_barge_in"]

    outcome = await asyncio.wait_for(run_task, timeout=3.0)
    assert outcome.status == "cancelled"
    assert outcome.goal_verified is False
    assert outcome.abort_reason == "user_barge_in"


# ---------------------------------------------------------------------------
# 7. Thin Gemini Live Surface (<= 14 Tools, Zero MCP Schemas), Anti-Repetition & Barge-In
# ---------------------------------------------------------------------------


def test_gemini_live_exposed_tools_bounded_and_blocks_raw_mcp_schemas() -> None:
    lean = live_voice_tools()
    assert len(lean) <= MAX_LIVE_VOICE_TOOLS == 14
    names = {t.name for t in lean}
    assert {"run_desktop_task", "steer_desktop_task", "cancel_desktop_task"}.issubset(names)
    assert {"control_media_volume", "open_or_focus_app", "look_at_screen"}.issubset(names)
    # Zero DOM/UIA/OCR/click_at/inspect_screen tools exposed to Gemini Live
    forbidden = {
        "ui_snapshot",
        "ui_act",
        "ui_batch",
        "gui_action",
        "locate_visual_target",
        "inspect_screen",
        "inspect_ui_elements",
        "click_ui_element",
    }
    assert names.isdisjoint(forbidden)
    assert all("__" not in n for n in names)

    # Even if a raw MCP schema is mistakenly passed into VoiceSessionConfig,
    # GeminiLiveBackend blocks it.
    backend = GeminiLiveBackend(api_key="test-key", client=MagicMock())
    cfg = VoiceSessionConfig(
        system_instruction=BASE_VOICE_SYSTEM_INSTRUCTION,
        tools=[
            *lean,
            VoiceToolDeclaration(
                name="github__create_issue",
                description="Raw MCP tool that must NEVER enter Gemini Live",
                parameters_schema={"type": "object", "properties": {}},
            ),
        ],
    )
    live_cfg = backend._build_live_config(cfg)
    assert live_cfg.tools is not None
    exposed_names = [
        fn.name for entry in live_cfg.tools for fn in (entry.function_declarations or []) if fn.name
    ]
    assert len(exposed_names) <= 14
    assert "github__create_issue" not in exposed_names
    assert all("__" not in n for n in exposed_names)

    # Verify prompt enforces Voice-to-Planner delegation and single confirmation
    low_prompt = BASE_VOICE_SYSTEM_INSTRUCTION.lower()
    assert "run_desktop_task" in low_prompt
    assert "steer_desktop_task" in low_prompt
    assert "cancel_desktop_task" in low_prompt
    assert "never repeat a confirmation" in low_prompt


@pytest.mark.asyncio
async def test_voice_runner_single_confirmation_suppresses_duplicate_and_handles_barge_in(
    tmp_path: Path,
) -> None:
    backend = _FakeVoiceBackend()
    audio = _FakeAudioManager()
    emitted: list[Any] = []

    runner = VoiceRunner(
        config=VoiceConfig(),
        data_dir=tmp_path,
        backend_factory=lambda: backend,
        audio_manager=audio,  # type: ignore[arg-type]
        wake_word_detector=MagicMock(),
        enable_hotkey=False,
        on_event=lambda e: emitted.append(e),
    )

    rpc_calls: list[Any] = []
    task_run_started = asyncio.Event()
    release_task_run = asyncio.Event()
    cancel_task_seen = asyncio.Event()

    async def _fake_rpc(req: Any, *, timeout: float = 10.0) -> dict[str, Any]:
        rpc_calls.append(req)
        if req.method == "task.run":
            task_run_started.set()
            await release_task_run.wait()
            return {
                "ok": True,
                "task_id": req.params.task_id or "t-1",
                "status": "succeeded",
                "goal_verified": True,
                "verification_scope": "mcp",
                "summary": "Created the GitHub issue.",
                "steps_taken": 1,
                "used_tiers": ["mcp"],
            }
        if req.method == "task.cancel":
            cancel_task_seen.set()
            return {
                "ok": True,
                "task_id": req.params.task_id,
                "cancelled": True,
                "status": "cancelled",
            }
        if req.method == "task.steer":
            return {"ok": True, "task_id": req.params.task_id, "accepted": True, "message": "ok"}
        if req.method == "os.cancel_inflight":
            return {"ok": True, "cancelled": True, "cancelled_count": 1}
        return {"ok": True}

    runner._rpc = _fake_rpc  # type: ignore[method-assign]

    await runner.start_call(trigger="manual")
    try:
        # 1. Verify VoiceRunner connected Gemini Live with <= 14 lean tools
        assert backend.connected_config is not None
        assert len(backend.connected_config.tools) <= 14
        assert all("__" not in t.name for t in backend.connected_config.tools)

        # 2. run_desktop_task delivers ONE FunctionResponse + steer_desktop_task works mid-flight!
        await backend.push(
            ToolCallEvent(
                call_id="call-run-1",
                name="run_desktop_task",
                arguments={"goal": "Create a GitHub issue"},
            )
        )
        await asyncio.wait_for(task_run_started.wait(), timeout=2.0)

        # Steer mid-flight MUST NOT deadlock on _tool_exec_lock!
        await backend.push(
            ToolCallEvent(
                call_id="call-steer-1",
                name="steer_desktop_task",
                arguments={"instruction": "Add label bug"},
            )
        )
        for _ in range(30):
            if any(r.call_id == "call-steer-1" for r in backend.tool_responses):
                break
            await asyncio.sleep(0.02)
        assert any(
            r.call_id == "call-steer-1" and r.response.get("accepted")
            for r in backend.tool_responses
        )

        release_task_run.set()
        for _ in range(30):
            if any(r.call_id == "call-run-1" for r in backend.tool_responses):
                break
            await asyncio.sleep(0.02)

        run_responses = [r for r in backend.tool_responses if r.call_id == "call-run-1"]
        assert len(run_responses) == 1
        assert run_responses[0].response["goal_verified"] is True
        assert run_responses[0].response["summary"] == "Created the GitHub issue."

        # 3. Duplicate consecutive confirmation utterance is suppressed (no confirmation loop!)
        await backend.push(
            TranscriptOutputEvent(role="assistant", text="Created the GitHub issue.", final=True)
        )
        await backend.push(TurnCompleteEvent())
        await backend.push(
            TranscriptOutputEvent(role="assistant", text="Created the GitHub issue!", final=True)
        )
        await backend.push(AudioOutputEvent(pcm_bytes=b"\x01\x02" * 40))
        await asyncio.sleep(0.08)

        assistant_txs = [
            e.data.text
            for e in emitted
            if isinstance(e, TranscriptEvent) and e.data.role == "assistant"
        ]
        assert len(assistant_txs) == 1
        assert len(audio.played) == 0  # Duplicate audio suppressed!

        # 4. Barge-in while a delegated desktop task is running cancels cleanly without wedging!
        task_run_started.clear()
        release_task_run.clear()
        await backend.push(
            ToolCallEvent(
                call_id="call-run-2",
                name="run_desktop_task",
                arguments={"goal": "Long desktop workflow"},
            )
        )
        await asyncio.wait_for(task_run_started.wait(), timeout=2.0)

        await backend.push(InterruptedEvent())
        await asyncio.wait_for(cancel_task_seen.wait(), timeout=2.0)
        await asyncio.sleep(0.08)

        # Exactly one fast silent barge-in response delivered so Live FunctionResponse never wedges
        barge_resps = [r for r in backend.tool_responses if r.call_id == "call-run-2"]
        assert len(barge_resps) == 1
        assert barge_resps[0].response.get("cancelled") is True
        assert barge_resps[0].scheduling == "silent"
        assert any(r.method == "task.cancel" for r in rpc_calls)
        assert any(r.method == "os.cancel_inflight" for r in rpc_calls)
    finally:
        release_task_run.set()
        await runner.end_call(reason="test_done")


# ---------------------------------------------------------------------------
# 9. Regression Tests: Review Findings Fixed
# ---------------------------------------------------------------------------


def test_ui_batch_focus_step_retargets_precondition_guard() -> None:
    """op='focus' retargets PreconditionGuard so subsequent steps do not fail with focus_lost."""
    wos.clear_ui_ref_store()
    try:
        current_hwnd = {"value": 100}

        class _SwitchFocusBackend(FocusPreconditionBackend):
            def get_foreground_context(self) -> WindowContext | None:
                h = current_hwnd["value"]
                return WindowContext(
                    hwnd=h,
                    title="OldWin" if h == 100 else "Notepad",
                    process_name="old.exe" if h == 100 else "notepad.exe",
                    pid=h,
                    bounds=(0, 0, 800, 600),
                )

            def get_window_context(self, hwnd: int) -> WindowContext | None:
                return WindowContext(
                    hwnd=hwnd,
                    title="OldWin" if hwnd == 100 else "Notepad",
                    process_name="old.exe" if hwnd == 100 else "notepad.exe",
                    pid=hwnd,
                    bounds=(0, 0, 800, 600),
                )

            def is_window_valid(self, hwnd: int) -> bool:
                return hwnd in {100, 200}

            def is_minimized(self, hwnd: int) -> bool:
                return False

            def get_foreground_hwnd(self) -> int:
                return current_hwnd["value"]

            def get_window_at_point(self, x: int, y: int) -> int:
                return current_hwnd["value"]

        wos.set_ui_snapshot_state(
            {
                "ok": True,
                "hwnd": 200,
                "window_title": "Notepad",
                "elements": [
                    {
                        "ref": "e1",
                        "role": "button",
                        "name": "Save",
                        "x": 100,
                        "y": 100,
                        "bounds": {"x": 80, "y": 80, "width": 40, "height": 40},
                        "center": {"cx": 100, "cy": 100},
                        "enabled": True,
                    }
                ],
            }
        )

        def _fake_focus(app_name: str, _target_path: Any = None, **_kw: Any) -> dict[str, Any]:
            current_hwnd["value"] = 200
            return {"ok": True, "status": "focused", "hwnd": 200, "app_name": app_name}

        def _fake_gui_action(**kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "action": kwargs.get("action"), "status": "completed"}

        snap_calls = {"n": 0}

        def _fake_snap(**_kw: Any) -> dict[str, Any]:
            snap_calls["n"] += 1
            return {
                "ok": True,
                "hwnd": 200,
                "window_title": "Notepad",
                "elements": [
                    {
                        "ref": "e1",
                        "role": "button",
                        "name": "Save" if snap_calls["n"] == 1 else "Saved",
                        "x": 100,
                        "y": 100,
                    }
                ],
            }

        res = wos.ui_batch(
            [
                {"op": "focus", "app_name": "Notepad"},
                {"op": "gui_action", "gui_action": "press_keys", "keys": ["ctrl", "s"]},
            ],
            open_or_focus_fn=_fake_focus,
            gui_action_fn=_fake_gui_action,
            ui_snapshot_fn=_fake_snap,
            focus_backend=_SwitchFocusBackend(),
            expected_hwnd=100,
        )
        assert res["ok"] is True
        assert res["status"] == "completed"
        assert res["completed_steps"] == 2
        assert res.get("abort_reason") is None
    finally:
        wos.clear_ui_ref_store()


def test_sparse_ui_auto_ocr_triggers_on_static_heavy_rich_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A window with >= 7 static text/pane UIA nodes (coverage='rich') but < 5 interactive
    controls still auto-runs WinRT OCR when include_ocr is omitted (None).
    """
    wos.clear_ui_ref_store()
    try:
        monkeypatch.setattr(
            wos,
            "_resolve_target_process_info",
            lambda **_kw: ("electron.exe", "CanvasApp", False),
        )

        # 8 static text/pane nodes + only 2 interactive buttons -> coverage='rich', interactive=2
        elements: list[dict[str, Any]] = []
        elements_by_ref: dict[str, dict[str, Any]] = {}
        for i in range(1, 9):
            item = {
                "ref": f"e{i}",
                "role": "text" if i % 2 else "pane",
                "name": f"Static {i}",
                "enabled": True,
                "bounds": {"x": 10, "y": 10 * i, "width": 80, "height": 20},
                "center": {"cx": 50, "cy": 10 * i + 10},
            }
            elements.append(item)
            elements_by_ref[item["ref"]] = item
        for j in range(9, 11):
            btn = {
                "ref": f"e{j}",
                "role": "button",
                "name": f"Btn {j}",
                "enabled": True,
                "bounds": {"x": 100, "y": 10 * j, "width": 60, "height": 24},
                "center": {"cx": 130, "cy": 10 * j + 12},
            }
            elements.append(btn)
            elements_by_ref[btn["ref"]] = btn

        class _StaticHeavyUiaEngine:
            def is_available(self) -> bool:
                return True

            def snapshot(self, **_kw: Any) -> dict[str, Any]:
                return {
                    "ok": True,
                    "snapshot_id": "snap_static_heavy",
                    "hwnd": 5555,
                    "window_title": "CanvasApp",
                    "elements": list(elements),
                    "elements_by_ref": dict(elements_by_ref),
                    "accessibility_coverage": "rich",
                    "content_element_count": 10,
                }

        ocr_calls: list[int] = []

        class _FakeOcr:
            def is_available(self) -> bool:
                return True

            def recognize_window(self, hwnd: int, **_kw: Any) -> OcrResult:
                ocr_calls.append(hwnd)
                return OcrResult(
                    ocr_available=True,
                    lines=[
                        OcrLine(
                            text="Publish",
                            bbox=(300, 400, 380, 424),
                            cx=340,
                            cy=412,
                        )
                    ],
                    capture_bounds=(0, 0, 800, 600),
                    image_size=(800, 600),
                    language="en-US",
                )

        res = wos.ui_snapshot(
            uia_backend=_StaticHeavyUiaEngine(),  # type: ignore[arg-type]
            ocr_backend=_FakeOcr(),
            _target_hwnd=5555,
        )
        assert res["ok"] is True
        assert ocr_calls == [5555]
        assert res["ocr_element_count"] == 1
        assert any(el["ref"] == "o1" and el["text"] == "Publish" for el in res["elements"])
    finally:
        wos.clear_ui_ref_store()


@pytest.mark.asyncio
async def test_task_cancel_over_ws_interrupts_inflight_ui_batch_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """task.cancel over WebSocket fires os.cancel_inflight and interrupts a running ui_batch."""
    from clea.core.protocol import TaskCancelParams, TaskCancelRequest

    wos.clear_ui_ref_store()
    batch_entered = threading.Event()
    second_step_ran = threading.Event()
    batch_outcome: dict[str, Any] = {}

    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    wos.register_windows_os_tools(registry)

    def _blocking_ui_batch(steps: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        cancel_ev = kwargs.get("cancel_event")
        batch_entered.set()
        # Wait until cancel_event fires (simulating a multi-step ui_batch waiting between steps)
        cancelled = cancel_ev.wait(timeout=3.0) if cancel_ev is not None else False
        if not cancelled:
            second_step_ran.set()
        res = {
            "ok": not cancelled,
            "status": "cancelled" if cancelled else "completed",
            "cancelled": cancelled,
            "aborted_at_step": 0 if cancelled else None,
            "abort_reason": "os_action_cancelled" if cancelled else None,
            "goal_verified": False,
        }
        batch_outcome.update(res)
        return res

    monkeypatch.setattr(wos, "ui_batch", _blocking_ui_batch)

    provider = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="tc-batch",
                        name="ui_batch",
                        arguments={"steps": [{"op": "wait_ms", "ms": 200}]},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Done"), StreamChunk(type="done")],
        ]
    )
    memory = MemoryStore(base_dir=tmp_path / "memory")
    agent = AgentLoop(provider=provider, registry=registry, memory=memory)
    daemon = CleaDaemon(
        agent=agent,
        host="127.0.0.1",
        port=0,
        token="cancel-batch-token",
        token_file=tmp_path / "session_token",
        lock_file=tmp_path / "daemon.lock",
        extension_bridge_port=None,
        mcp_config_path=tmp_path / "no_mcp.json",
        planner_provider=provider,
    )
    await daemon.start()
    try:
        uri = f"ws://127.0.0.1:{daemon.bound_port}"
        async with connect(
            uri, subprotocols=auth.client_subprotocols("cancel-batch-token")
        ) as ws:
            run_req = TaskRunRequest(params=TaskRunParams(goal="Run batch", task_id="tid-batch-1"))
            await ws.send(run_req.model_dump_json())

            # Wait until _ui_batch_handler is actively running inside the worker thread
            for _ in range(100):
                if batch_entered.is_set():
                    break
                await asyncio.sleep(0.02)
            assert batch_entered.is_set()

            cancel_req = TaskCancelRequest(
                params=TaskCancelParams(task_id="tid-batch-1", reason="user_barge_in")
            )
            await ws.send(cancel_req.model_dump_json())

            responses: dict[str, ResponseFrame] = {}
            events: list[TaskProgressEvent] = []
            for _ in range(20):
                raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                frame = parse_frame(raw)
                if isinstance(frame, ResponseFrame):
                    responses[frame.id] = frame
                    if run_req.id in responses and cancel_req.id in responses:
                        break
                elif isinstance(frame, TaskProgressEvent):
                    events.append(frame)

            assert cancel_req.id in responses
            assert responses[cancel_req.id].result["cancelled"] is True
            assert run_req.id in responses
            assert responses[run_req.id].result["status"] == "cancelled"
            assert responses[run_req.id].result["goal_verified"] is False
            assert responses[run_req.id].result["steps_taken"] == 1
            assert batch_outcome.get("cancelled") is True
            assert not second_step_ran.is_set()
            assert any(e.data.status == "cancelled" for e in events)
    finally:
        await daemon.stop()
        wos.clear_ui_ref_store()


@pytest.mark.asyncio
async def test_task_planner_steering_preserves_gemini_message_ordering(tmp_path: Path) -> None:
    """Steering queued mid-multi-tool turn is appended AFTER all tool responses, never between."""
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    planner_holder: dict[str, TaskPlanner] = {}

    async def _snap_and_steer(app_name: str | None = None) -> dict[str, Any]:
        # Enqueue steering while the FIRST of two tool calls in the same turn runs
        if app_name == "First":
            await planner_holder["p"].steer("tid-order", "Actually open Calculator instead")
        return {"ok": True, "window_title": app_name or "App", "elements": []}

    registry.register(
        name="ui_snapshot",
        description="Snapshot",
        input_schema={"type": "object", "properties": {"app_name": {"type": "string"}}},
        risk_level=RiskLevel.READ_ONLY,
        auto_approve=True,
        handler=_snap_and_steer,
    )
    registry.register(
        name="open_or_focus_app",
        description="Open app",
        input_schema={"type": "object", "properties": {"app_name": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda app_name: {
            "ok": True,
            "status": "focused",
            "goal_verified": True,
            "verification_scope": "window_focus",
        },
    )

    provider = _ScriptedProvider(
        turns=[
            # Turn 1: TWO tool calls in the same turn
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c1", name="ui_snapshot", arguments={"app_name": "First"}
                    ),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c2", name="ui_snapshot", arguments={"app_name": "Second"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            # Turn 2: follows steering instruction
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c3", name="open_or_focus_app", arguments={"app_name": "Calculator"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Opened Calculator."), StreamChunk(type="done")],
        ]
    )
    planner = TaskPlanner(registry=registry, provider=provider)
    planner_holder["p"] = planner

    res = await planner.run_task("Inspect app", task_id="tid-order")
    assert res.ok is True
    assert res.goal_verified is True

    # Verify Turn 2 received [user, assistant(c1,c2), tool(c1), tool(c2), user(steering)]
    turn2_msgs = provider.seen_messages[1]
    assert [m.role for m in turn2_msgs] == ["user", "assistant", "tool", "tool", "user"]
    assert turn2_msgs[2].tool_call_id == "c1"
    assert turn2_msgs[3].tool_call_id == "c2"
    assert "Calculator" in turn2_msgs[4].content


@pytest.mark.asyncio
async def test_task_planner_verification_honesty_and_grounding_edges(tmp_path: Path) -> None:
    """Verify failed read-only tools fail honestly, deterministic local mutating tools verify,
    and double_click_at / right_click_at / non-allowlisted tools are blocked.
    """
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    registry.register(
        name="ui_snapshot",
        description="Snapshot",
        input_schema={"type": "object", "properties": {}},
        risk_level=RiskLevel.READ_ONLY,
        auto_approve=True,
        handler=lambda: {"ok": False, "error": "window_not_found"},
    )
    registry.register(
        name="write_clipboard",
        description="Write clipboard",
        input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda text: {"ok": True, "char_count": len(text)},
    )
    inspect_called = {"n": 0}
    registry.register(
        name="inspect_screen",
        description="Raw screen capture (forbidden in TaskPlanner)",
        input_schema={"type": "object", "properties": {}},
        risk_level=RiskLevel.READ_ONLY,
        auto_approve=True,
        handler=lambda: (inspect_called.__setitem__("n", inspect_called["n"] + 1) or {"ok": True}),
    )

    # Case 1: Failed read-only tool -> MUST NOT return goal_verified=True
    p_ro_fail = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="r1", name="ui_snapshot", arguments={}),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Window not found."), StreamChunk(type="done")],
        ]
    )
    res_ro = await TaskPlanner(registry=registry, provider=p_ro_fail).run_task("Check Notepad")
    assert res_ro.ok is False
    assert res_ro.goal_verified is False
    assert res_ro.status == "failed"

    # Case 2: Deterministic local mutating tool (write_clipboard) -> goal_verified=True
    p_clip = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="w1", name="write_clipboard", arguments={"text": "hello"}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Copied hello."), StreamChunk(type="done")],
        ]
    )
    res_clip = await TaskPlanner(registry=registry, provider=p_clip).run_task("Copy hello")
    assert res_clip.ok is True
    assert res_clip.goal_verified is True

    # Case 3: double_click_at, right_click_at, and non-allowlisted inspect_screen are all rejected
    p_blocked = _ScriptedProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="b1",
                        name="gui_action",
                        arguments={"action": "double_click_at", "x": 100, "y": 200},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="b2",
                        name="inspect_screen",
                        arguments={},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [StreamChunk(type="text_delta", text="Blocked."), StreamChunk(type="done")],
        ]
    )
    res_blk = await TaskPlanner(registry=registry, provider=p_blocked).run_task("Try blocked")
    assert res_blk.goal_verified is False
    assert inspect_called["n"] == 0


@pytest.mark.asyncio
async def test_voice_runner_suppresses_streaming_multichunk_duplicate_confirmation(
    tmp_path: Path,
) -> None:
    """Multi-chunk streaming assistant confirmations repeating after TurnComplete are suppressed."""
    backend = _FakeVoiceBackend()
    audio = _FakeAudioManager()
    emitted: list[Any] = []
    runner = VoiceRunner(
        config=VoiceConfig(),
        data_dir=tmp_path,
        backend_factory=lambda: backend,
        audio_manager=audio,  # type: ignore[arg-type]
        wake_word_detector=MagicMock(),
        enable_hotkey=False,
        on_event=emitted.append,
    )

    await runner.start_call()
    try:
        # Turn 1: incremental streaming chunks -> TurnComplete
        await backend.push(TranscriptOutputEvent(role="assistant", text="Done, I ", final=False))
        await backend.push(TranscriptOutputEvent(role="assistant", text="opened ", final=False))
        await backend.push(TranscriptOutputEvent(role="assistant", text="Notepad.", final=False))
        await backend.push(TurnCompleteEvent())
        await asyncio.sleep(0.05)

        turn1_count = len(
            [e for e in emitted if isinstance(e, TranscriptEvent) and e.data.role == "assistant"]
        )
        assert turn1_count == 3

        # Turn 2 (no user speech): single-shot exact replay -> fully suppressed + audio muted
        await backend.push(
            TranscriptOutputEvent(role="assistant", text="Done, I opened Notepad.", final=True)
        )
        await backend.push(AudioOutputEvent(pcm_bytes=b"\x01\x02" * 40))
        await backend.push(TurnCompleteEvent())
        await asyncio.sleep(0.05)

        after_single_replay = len(
            [e for e in emitted if isinstance(e, TranscriptEvent) and e.data.role == "assistant"]
        )
        assert after_single_replay == turn1_count
        assert len(audio.played) == 0

        # Turn 3 (no user speech): multi-chunk replay -> suppressed once prefix matches
        await backend.push(TranscriptOutputEvent(role="assistant", text="Done, I ", final=False))
        await backend.push(TranscriptOutputEvent(role="assistant", text="opened ", final=False))
        await backend.push(TranscriptOutputEvent(role="assistant", text="Notepad.", final=False))
        await backend.push(AudioOutputEvent(pcm_bytes=b"\x03\x04" * 40))
        await backend.push(TurnCompleteEvent())
        await asyncio.sleep(0.05)

        after_chunk_replay = len(
            [e for e in emitted if isinstance(e, TranscriptEvent) and e.data.role == "assistant"]
        )
        # Chunk 2 ("Done, I opened") & Chunk 3 ("Done, I opened Notepad.") suppressed + audio muted!
        assert after_chunk_replay <= turn1_count + 1
        assert len(audio.played) == 0
    finally:
        await runner.end_call(reason="test_done")
