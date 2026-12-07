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
