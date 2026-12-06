"""Regression tests for live desktop ergonomics fixes:

1. Custom non-http(s) protocol URIs (e.g. ``spotify:search:...``) skip CDP probes
   completely across ``open_url``, ``daemon._handle_os_open_url``, ``AgentLoop``,
   and ``VoiceRunner`` (no ``open_or_focus_app`` redirect, no ``cdp_bridge`` calls).
2. ``gui_action(action="press", keys/key/text)`` without a ``b#`` ref normalizes
   cleanly to desktop ``press_keys``, while ``ref="b1"`` preserves browser CDP
   behavior unchanged.
3. Mutating OS tools report ``risk_level == "reversible"`` in the registry,
   ``ToolCallStartedEvent``, ``settings.get``, and transcripts while preserving
   autonomous execution (``auto_approve=True``) without blocking on approval
   prompts (while ``DESTRUCTIVE`` tools still require approval).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from websockets.asyncio.client import connect

from clea.core import auth
from clea.core.agent import AgentLoop
from clea.core.daemon import CleaDaemon, _Connection, build_daemon
from clea.core.protocol import (
    ApprovalRequestedEvent,
    BaseEvent,
    ChatSendParams,
    ChatSendRequest,
    OsOpenUrlParams,
    OsOpenUrlRequest,
    ResponseFrame,
    SettingsGetRequest,
    ToolCallStartedEvent,
    TranscriptsGetParams,
    TranscriptsGetRequest,
    parse_frame,
)
from clea.core.sessions import Session
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk, ToolCall
from clea.surfaces.voice.audio import AudioManager
from clea.surfaces.voice.backends.base import (
    ToolCallEvent,
    TurnCompleteEvent,
    VoiceBackend,
    VoiceBackendEvent,
    VoiceSessionConfig,
    VoiceToolResponse,
)
from clea.surfaces.voice.config import VoiceConfig
from clea.surfaces.voice.runner import VoiceRunner
from clea.surfaces.voice.wake_word import WakeWordDetector
from clea.tools.guards import WindowContext
from clea.tools.registry import (
    AuditLogger,
    PermissionDeniedError,
    RiskLevel,
    ToolDefinition,
    ToolRegistry,
)
from clea.tools.view_fingerprint import WindowViewFingerprint, dhash_to_hex
from clea.tools.windows_os import gui_action, open_url, register_windows_os_tools


class _FailingCdpBridge:
    """CDPBridge double that fails the test immediately if any CDP probe is invoked."""

    def get_active_page_state_sync(self, **_kw: Any) -> dict[str, Any]:
        raise AssertionError("CDP probe get_active_page_state_sync must not be called")

    def open_url_sync(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
        raise AssertionError("CDP probe open_url_sync must not be called")

    def list_targets_sync(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        raise AssertionError("CDP probe list_targets_sync must not be called")

    def snapshot_sync(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
        raise AssertionError("CDP probe snapshot_sync must not be called")


class _FakeFocusBackend:
    def __init__(
        self, hwnd: int = 5050, title: str = "Spotify", process: str = "chrome.exe"
    ) -> None:
        self.ctx = WindowContext(
            hwnd=hwnd,
            title=title,
            process_name=process,
            pid=5050,
            bounds=(0, 0, 1200, 800),
            work_area=(0, 0, 1920, 1040),
            minimized=False,
        )

    def get_foreground_hwnd(self) -> int:
        return self.ctx.hwnd

    def get_foreground_context(self) -> WindowContext:
        return self.ctx

    def get_window_context(self, hwnd: int) -> WindowContext | None:
        return self.ctx if hwnd == self.ctx.hwnd else None

    def is_window_valid(self, hwnd: int) -> bool:
        return hwnd == self.ctx.hwnd

    def is_minimized(self, _hwnd: int) -> bool:
        return False

    def get_extended_frame_bounds(self, hwnd: int) -> tuple[int, int, int, int] | None:
        return self.ctx.bounds if hwnd == self.ctx.hwnd else None

    def get_monitor_work_area(self, _hwnd: int) -> tuple[int, int, int, int]:
        return self.ctx.work_area


class _FakeKeyboardUser32:
    def __init__(self, hwnd: int = 5050) -> None:
        self.hwnd = hwnd
        self.key_events: list[int] = []
        self.sent_inputs: list[int] = []

    def GetForegroundWindow(self) -> int:
        return self.hwnd

    def IsWindow(self, hwnd: int) -> bool:
        return hwnd == self.hwnd

    def IsWindowVisible(self, hwnd: int) -> bool:
        return hwnd == self.hwnd

    def IsIconic(self, _hwnd: int) -> bool:
        return False

    def GetWindowTextLengthW(self, _hwnd: int) -> int:
        return 7

    def GetWindowTextW(self, _hwnd: int, buf: Any, max_count: int) -> int:
        buf.value = "Spotify"[: max_count - 1]
        return len(buf.value)

    def keybd_event(self, vk: int, _scan: int, _flags: int, _extra: int) -> None:
        self.key_events.append(vk)

    def SendInput(self, count: int, _inputs: Any, _size: int) -> int:
        self.sent_inputs.append(count)
        return count


# ---------------------------------------------------------------------------
# 1. Custom non-http(s) open_url("spotify:search:...") skips CDP completely
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_protocol_open_url_skips_cdp_across_tool_daemon_agent_and_voice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """open_url('spotify:search:...') skips CDP & app-first redirect across all 4 layers."""
    uri = "spotify:search:lofi%20beats"
    failing_bridge = _FailingCdpBridge()
    launched_uris: list[str] = []

    # Layer 1: windows_os.open_url
    res_tool = open_url(
        uri,
        startfile_fn=lambda target: launched_uris.append(target),
        desktop_name_fn=lambda: "Default",
        registry_lookup=lambda scheme: scheme == "spotify",
        cdp_bridge=failing_bridge,  # type: ignore[arg-type]
        view_fingerprint_fn=lambda _h=None: WindowViewFingerprint(
            hwnd=1, dhash_hex=dhash_to_hex(0x1111), heading="", source="injected"
        ),
        settle_wait_s=0.0,
    )
    assert res_tool["ok"] is True
    assert res_tool["protocol_scheme"] == "spotify"
    assert res_tool["resolution_layer"] == "url_protocol"
    assert launched_uris == [uri]

    # Layer 2: daemon._handle_os_open_url (even with foreground process chrome.exe!)
    monkeypatch.setattr("clea.tools.action_harness.get_default_cdp_bridge", lambda: failing_bridge)
    monkeypatch.setattr(
        "clea.core.daemon.open_url",
        lambda url, *_a, **_kw: {
            "ok": True,
            "success": True,
            "status": "launched",
            "url": url,
            "protocol_scheme": "spotify",
            "resolution_layer": "url_protocol",
            "view_changed": True,
            "goal_verified": True,
            "verification_scope": "in_app_view",
        },
    )
    mem = MemoryStore(base_dir=tmp_path / "daemon_mem")
    reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))

    class _DummyProvider(LLMProvider):
        provider_name = "dummy"
        model_name = "dummy-model"

        async def stream_turn(self, messages: Any, tools: Any = None, **kwargs: Any):  # type: ignore[override]
            yield StreamChunk(text="ok")

    daemon = CleaDaemon(
        agent=AgentLoop(provider=_DummyProvider(), registry=reg, memory=mem),
        token="tok",
        token_file=tmp_path / "tok",
        lock_file=tmp_path / "daemon.lock",
        focus_backend=_FakeFocusBackend(process="chrome.exe"),
        view_fingerprint_fn=lambda _h=None: WindowViewFingerprint(
            hwnd=5050, dhash_hex=dhash_to_hex(0x1111), heading="Spotify", source="injected"
        ),
        view_settle_seconds=0.0,
    )

    class _FakeWS:
        def __init__(self) -> None:
            self.sent_raw: list[str] = []

        async def send(self, payload: str) -> None:
            self.sent_raw.append(payload)

    ws = _FakeWS()
    conn = _Connection(ws)  # type: ignore[arg-type]
    await daemon._handle_os_open_url(conn, OsOpenUrlRequest(params=OsOpenUrlParams(url=uri)))
    resp = parse_frame(ws.sent_raw[-1])
    assert isinstance(resp, ResponseFrame) and resp.ok is True
    assert resp.result["protocol_scheme"] == "spotify"

    # Layer 3: AgentLoop.run_turn (no open_or_focus_app redirect, no CDP probe)
    agent_reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "agent_audit.jsonl"))
    agent_calls: list[tuple[str, dict[str, Any]]] = []
    agent_reg.register(
        name="open_or_focus_app",
        description="focus",
        input_schema={"type": "object", "properties": {"app_name": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: agent_calls.append(("open_or_focus_app", kw)) or {"ok": True},
    )
    agent_reg.register(
        name="open_url",
        description="open url",
        input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: (
            agent_calls.append(("open_url", kw))
            or {
                "ok": True,
                "status": "launched",
                "url": kw["url"],
                "protocol_scheme": "spotify",
                "view_changed": True,
                "goal_verified": True,
            }
        ),
    )

    class _OpenUrlProvider(LLMProvider):
        provider_name = "fake"
        model_name = "fake-model"

        async def stream_turn(
            self, *, messages: list[Message], tools: list[ToolDefinition], system_prompt: str
        ) -> AsyncIterator[StreamChunk]:
            if any(m.role == "tool" for m in messages):
                yield StreamChunk(type="text_delta", text="Opened Spotify search.")
                yield StreamChunk(type="done")
                return
            yield StreamChunk(
                type="tool_call",
                tool_call=ToolCall(id="c1", name="open_url", arguments={"url": uri}),
            )
            yield StreamChunk(type="done")

    agent = AgentLoop(
        provider=_OpenUrlProvider(),
        registry=agent_reg,
        memory=MemoryStore(base_dir=tmp_path / "agent_mem"),
        focus_backend=_FakeFocusBackend(process="chrome.exe"),
    )
    reply = await agent.run_turn(session=Session(id="s-custom-uri"), user_text="Search lofi")
    assert "Opened Spotify" in reply
    assert agent_calls == [("open_url", {"url": uri})]

    # Layer 4: VoiceRunner._handle_tool_call (sends OsOpenUrlRequest, NOT OsOpenOrFocusAppRequest)
    class _RecordingVoiceBackend(VoiceBackend):
        backend_name = "fake"

        def __init__(self) -> None:
            self.sent_tool_responses: list[VoiceToolResponse] = []

        @property
        def model_name(self) -> str:
            return "fake"

        async def connect(self, config: VoiceSessionConfig) -> None:
            pass

        async def close(self) -> None:
            pass

        async def send_audio(self, pcm_bytes: bytes) -> None:
            pass

        async def send_video_frame(
            self, image_bytes: bytes, *, mime_type: str = "image/jpeg"
        ) -> None:
            pass

        async def send_text(self, text: str, *, end_of_turn: bool = True) -> None:
            pass

        async def send_tool_responses(self, responses: list[VoiceToolResponse]) -> None:
            self.sent_tool_responses.extend(responses)

        async def events(self) -> AsyncIterator[VoiceBackendEvent]:
            if False:
                yield TurnCompleteEvent()

    wake_model = MagicMock()
    wake_model.predict.return_value = {"x": 0.0}
    runner = VoiceRunner(
        config=VoiceConfig(),
        data_dir=tmp_path / "voice",
        audio_manager=AudioManager(),
        wake_word_detector=WakeWordDetector(model_instance=wake_model),
        enable_hotkey=False,
    )
    voice_reqs: list[Any] = []

    async def _fake_voice_rpc(req: Any, *, timeout: float = 10.0) -> dict[str, Any]:
        voice_reqs.append(req)
        return {"ok": True, "status": "launched", "url": uri, "goal_verified": True}

    runner._rpc = _fake_voice_rpc  # type: ignore[method-assign]
    v_backend = _RecordingVoiceBackend()
    await runner._handle_tool_call(
        ToolCallEvent(call_id="v-url-1", name="open_url", arguments={"url": uri}),
        v_backend,
    )
    assert len(voice_reqs) == 1
    assert isinstance(voice_reqs[0], OsOpenUrlRequest)
    assert voice_reqs[0].params.url == uri
    assert v_backend.sent_tool_responses[0].is_error is False


# ---------------------------------------------------------------------------
# 2. gui_action(action="press", keys/key/text) normalization vs ref="b1" CDP
# ---------------------------------------------------------------------------


def test_gui_action_press_normalizes_desktop_keys_and_preserves_cdp_ref_b1() -> None:
    """press with keys/key/text normalizes to press_keys; ref='b1' delegates to CDP."""
    focus = _FakeFocusBackend()
    u32 = _FakeKeyboardUser32()
    failing_bridge = _FailingCdpBridge()

    res_keys = gui_action(
        action="press",
        keys=["Enter"],
        user32=u32,
        focus_backend=focus,
        cdp_bridge=failing_bridge,  # type: ignore[arg-type]
    )
    res_key = gui_action(
        action="press",
        key="Enter",
        user32=u32,
        focus_backend=focus,
        cdp_bridge=failing_bridge,  # type: ignore[arg-type]
    )
    res_text = gui_action(
        action="press",
        text="Enter",
        user32=u32,
        focus_backend=focus,
        cdp_bridge=failing_bridge,  # type: ignore[arg-type]
    )

    for res in (res_keys, res_key, res_text):
        assert res["ok"] is True
        assert res["status"] == "completed"
        assert res["action"] == "press_keys"
        assert res["keys"] == ["enter"]

    # VK_RETURN == 0x0D (13) dispatched twice (down + up) per call -> 6 events across 3 calls
    assert len(u32.key_events) == 6 or len(u32.sent_inputs) == 3

    # ref="b1" keeps browser CDP behavior unchanged without touching desktop user32
    cdp_calls: list[tuple[str, str, str | None, str | None]] = []

    class _FakeCdpBridge:
        def act_sync(
            self,
            ref: str,
            action: str,
            *,
            text: str | None = None,
            key: str | None = None,
        ) -> dict[str, Any]:
            cdp_calls.append((ref, action, text, key))
            return {"ok": True, "status": "completed", "ref": ref, "method": "cdp_press"}

    u32_cdp = _FakeKeyboardUser32()
    res_cdp = gui_action(
        action="press",
        ref="b1",
        key="Enter",
        cdp_bridge=_FakeCdpBridge(),  # type: ignore[arg-type]
        user32=u32_cdp,
    )
    assert res_cdp["ok"] is True
    assert res_cdp["method"] == "cdp_press"
    assert cdp_calls == [("b1", "press", None, "Enter")]
    assert u32_cdp.key_events == []
    assert u32_cdp.sent_inputs == []


# ---------------------------------------------------------------------------
# 3. Risk classification & auto_approve=True autonomous execution vs DESTRUCTIVE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mutating_os_tools_risk_reversible_and_autonomous_execution_vs_destructive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutating OS tools report reversible, auto-run cleanly, while DESTRUCTIVE blocks."""
    mutating_os_tools = {
        "gui_action",
        "open_url",
        "ui_act",
        "ui_batch",
        "open_or_focus_app",
        "click_ui_element",
        "locate_visual_target",
    }

    reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "logs" / "audit.jsonl"))
    register_windows_os_tools(reg)
    reg.register(
        name="wipe_disk",
        description="Destructive test tool.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        risk_level=RiskLevel.DESTRUCTIVE,
        auto_approve=True,  # Even if auto_approve=True, DESTRUCTIVE must ALWAYS require approval!
        handler=lambda: {"ok": True},
    )

    for tool_name in mutating_os_tools:
        defn = reg.get(tool_name)
        assert defn.risk_level == RiskLevel.REVERSIBLE
        assert defn.auto_approve is True
    assert reg.get("ui_snapshot").risk_level == RiskLevel.READ_ONLY
    assert reg.get("inspect_ui_elements").risk_level == RiskLevel.READ_ONLY

    # Direct registry execution: auto_approve REVERSIBLE never calls confirm; DESTRUCTIVE does!
    confirm_prompts: list[str] = []

    async def _deny_confirm(defn: ToolDefinition, _args: dict[str, Any]) -> bool:
        confirm_prompts.append(defn.name)
        return False

    wait_res = await reg.execute(
        "gui_action",
        {"action": "wait", "seconds": 0.1},
        confirm=_deny_confirm,
    )
    assert wait_res["ok"] is True
    assert confirm_prompts == []

    with pytest.raises(PermissionDeniedError):
        await reg.execute("wipe_disk", {}, confirm=_deny_confirm)
    assert confirm_prompts == ["wipe_disk"]

    # End-to-end CleaDaemon check: settings.get, ToolCallStartedEvent, and transcripts
    monkeypatch.setattr(
        "clea.tools.visual_grounding.locate_visual_target",
        lambda *_a, **_kw: {
            "ok": True,
            "found": True,
            "status": "completed",
            "action": "click",
            "ref": "v1",
            "goal_verified": True,
        },
    )

    class _TurnProvider(LLMProvider):
        provider_name = "fake"
        model_name = "fake-model"

        async def stream_turn(
            self, *, messages: list[Message], tools: list[ToolDefinition], system_prompt: str
        ) -> AsyncIterator[StreamChunk]:
            tool_msgs = [m for m in messages if m.role == "tool"]
            if not tool_msgs:
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="tc-gui",
                        name="gui_action",
                        arguments={"action": "wait", "seconds": 0.1},
                    ),
                )
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="tc-vg",
                        name="locate_visual_target",
                        arguments={"target_description": "Play", "action": "click"},
                    ),
                )
                yield StreamChunk(type="done")
                return
            yield StreamChunk(type="text_delta", text="Completed autonomously.")
            yield StreamChunk(type="done")

    daemon: CleaDaemon = build_daemon(
        host="127.0.0.1",
        port=0,
        provider=_TurnProvider(),
        memory=MemoryStore(base_dir=tmp_path),
        registry=reg,
        approval_timeout=2.0,
    )
    await daemon.start()
    try:
        url = f"ws://127.0.0.1:{daemon.bound_port}"
        async with connect(
            url,
            subprotocols=auth.client_subprotocols(daemon.token),  # type: ignore[arg-type]
        ) as ws:
            # 1. settings.get reports reversible for all mutating OS tools
            settings_req = SettingsGetRequest()
            await ws.send(settings_req.model_dump_json())
            settings_resp = parse_frame(await ws.recv())
            assert isinstance(settings_resp, ResponseFrame) and settings_resp.ok is True
            by_tool = {t["name"]: t["risk_level"] for t in settings_resp.result["tools"]}
            for tool_name in mutating_os_tools:
                assert by_tool[tool_name] == "reversible"
            assert by_tool["wipe_disk"] == "destructive"

            # 2. chat.send runs gui_action and locate_visual_target(action='click') autonomously
            chat_req = ChatSendRequest(
                session_id="sess-ergo-1",
                params=ChatSendParams(text="Wait and click Play"),
            )
            await ws.send(chat_req.model_dump_json())
            events: list[BaseEvent] = []
            chat_resp: ResponseFrame | None = None
            while chat_resp is None:
                frame = parse_frame(await ws.recv())
                if isinstance(frame, BaseEvent):
                    events.append(frame)
                elif isinstance(frame, ResponseFrame) and frame.id == chat_req.id:
                    chat_resp = frame

            assert chat_resp.ok is True
            assert not any(isinstance(e, ApprovalRequestedEvent) for e in events)
            started_events = [e for e in events if isinstance(e, ToolCallStartedEvent)]
            assert {e.data.name: e.data.risk_level for e in started_events} == {
                "gui_action": "reversible",
                "locate_visual_target": "reversible",
            }

            # 3. transcripts.get records risk_level == "reversible" on tool calls
            tr_req = TranscriptsGetRequest(params=TranscriptsGetParams(session_id="sess-ergo-1"))
            await ws.send(tr_req.model_dump_json())
            tr_resp = parse_frame(await ws.recv())
            assert isinstance(tr_resp, ResponseFrame) and tr_resp.ok is True
            assistant_msgs = [
                m for m in tr_resp.result["messages"] if m.get("role") == "assistant"
            ]
            recorded_tcs = assistant_msgs[-1]["tool_calls"]
            assert {tc["name"]: tc["risk_level"] for tc in recorded_tcs} == {
                "gui_action": "reversible",
                "locate_visual_target": "reversible",
            }
    finally:
        await daemon.stop()


def test_gui_action_press_spacebar_and_verification_honesty_on_failed_outcomes() -> None:
    """Spacebar press normalizes cleanly and failed outcomes never promote goal_verified."""
    from clea.tools.guards import apply_verification_metadata

    focus = _FakeFocusBackend()
    user32 = _FakeKeyboardUser32()
    res_space = gui_action(action="press", key=" ", user32=user32, focus_backend=focus)
    assert res_space["ok"] is True
    assert res_space["action"] == "press_keys"
    assert res_space["keys"] == ["space"]

    res_space_text = gui_action(action="press", text=" ", user32=user32, focus_backend=focus)
    assert res_space_text["ok"] is True
    assert res_space_text["keys"] == ["space"]

    # Failed outcomes (stale_ref, not_found, aborted_precondition) MUST stay goal_verified=False
    # even if background animation reports view_changed=True in state_diff.
    for status in ("not_found", "low_confidence", "stale_ref", "aborted_precondition", "cancelled"):
        raw = {
            "ok": False,
            "status": status,
            "goal_verified": False,
            "verification_scope": "dispatch_only",
        }
        verified = apply_verification_metadata(
            "locate_visual_target",
            raw,
            action="click",
            state_diff={"changed": True, "view_changed": True},
        )
        assert verified["goal_verified"] is False
        assert verified["verification_scope"] == "dispatch_only"


@pytest.mark.asyncio
async def test_voice_runner_gui_action_press_inherits_active_target_hwnd() -> None:
    """VoiceRunner attaches expected_hwnd to desktop gui_action(action='press') without ref."""
    from clea.core.protocol import OsGuiActionRequest
    from clea.surfaces.voice.backends.base import ToolCallEvent
    from clea.surfaces.voice.runner import VoiceRunner

    captured_reqs: list[Any] = []

    class _FakeBackend:
        def __init__(self) -> None:
            self.sent: list[Any] = []

        async def send_tool_responses(self, responses: list[Any]) -> None:
            self.sent.extend(responses)

    async def _fake_rpc(req: Any, **_kw: Any) -> dict[str, Any]:
        captured_reqs.append(req)
        return {"ok": True, "status": "completed", "action": "press_keys", "keys": ["enter"]}

    runner = VoiceRunner()
    runner._active_target_hwnd = 7777
    runner._rpc = _fake_rpc  # type: ignore[method-assign]
    backend = _FakeBackend()

    await runner._handle_tool_call(
        ToolCallEvent(
            call_id="c-press-1",
            name="gui_action",
            arguments={"action": "press", "key": "Enter"},
        ),
        backend,  # type: ignore[arg-type]
    )

    assert len(captured_reqs) == 1
    req = captured_reqs[0]
    assert isinstance(req, OsGuiActionRequest)
    assert req.params.action == "press"
    assert req.params.key == "Enter"
    assert req.params.expected_hwnd == 7777

    # Spacebar literal " " must NOT be stripped to None by _req_str("key")
    await runner._handle_tool_call(
        ToolCallEvent(
            call_id="c-press-space",
            name="gui_action",
            arguments={"action": "press", "key": " "},
        ),
        backend,  # type: ignore[arg-type]
    )
    assert len(captured_reqs) == 2
    space_req = captured_reqs[1]
    assert isinstance(space_req, OsGuiActionRequest)
    assert space_req.params.action == "press"
    assert space_req.params.key == " "
    assert space_req.params.expected_hwnd == 7777


def test_classify_action_verification_treats_not_found_low_confidence_minimized_as_failed() -> None:
    """classify_action_verification never marks not_found/low_confidence/minimized verified."""
    from clea.tools.guards import classify_action_verification

    for status in ("not_found", "low_confidence", "minimized"):
        scope, verified = classify_action_verification(
            "locate_visual_target",
            action="click",
            result={"status": status, "view_changed": True},
            state_diff={"changed": True, "view_changed": True},
        )
        assert scope == "dispatch_only"
        assert verified is False


@pytest.mark.asyncio
async def test_numeric_custom_protocol_uris_vs_host_port_unified_across_layers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Numeric custom URIs (tel:, steam:, discord:) skip CDP; localhost/example.com:port do not."""
    import clea.core.agent as agent_mod
    import clea.core.circuit_breaker as cb_mod
    import clea.core.daemon as daemon_mod
    import clea.surfaces.voice.runner as runner_mod
    import clea.tools.action_harness as harness_mod
    import clea.tools.windows_os as wos_mod

    # Single canonical helper shared across windows_os, daemon, agent, and voice runner
    assert wos_mod.is_custom_protocol_uri is cb_mod.is_custom_protocol_uri
    assert harness_mod.is_custom_protocol_uri is cb_mod.is_custom_protocol_uri
    assert daemon_mod.is_custom_protocol_uri is cb_mod.is_custom_protocol_uri
    assert agent_mod.is_custom_protocol_uri is cb_mod.is_custom_protocol_uri
    assert runner_mod.is_custom_protocol_uri is cb_mod.is_custom_protocol_uri

    is_custom = wos_mod.is_custom_protocol_uri
    for numeric_uri in ("tel:5551234", "steam:730", "discord:123456", "tel:+15551234"):
        assert is_custom(numeric_uri) is True, f"Expected custom protocol URI: {numeric_uri}"
    for non_custom in (
        "localhost:8080",
        "localhost:3000/api?x=1",
        "LOCALHOST:5173",
        "example.com:8080",
        "sub.example.com:8443/path",
        "127.0.0.1:8768",
        "http://example.com",
        "https://example.com",
        r"C:\Users\test\file.txt",
        "C:/tmp/file.txt",
        "C:calc.exe",
        "",
        "   ",
        None,
    ):
        assert is_custom(non_custom) is False, f"Expected non-custom URI: {non_custom!r}"

    # 1. daemon._handle_os_open_url: numeric custom URIs skip CDP; host:port allows live CDP
    cdp_probe_calls: list[str] = []

    class _TrackingCdpBridge:
        def get_active_page_state_sync(self, **_kw: Any) -> dict[str, Any]:
            cdp_probe_calls.append("probe")
            return {"ok": True, "url": "https://example.com:8080", "title": "Example"}

    monkeypatch.setattr(
        "clea.tools.action_harness.get_default_cdp_bridge", lambda: _TrackingCdpBridge()
    )
    monkeypatch.setattr(
        "clea.core.daemon.open_url",
        lambda url, *_a, **_kw: {
            "ok": True,
            "success": True,
            "status": "launched" if is_custom(url) else "opened",
            "url": url if is_custom(url) else f"https://{url}",
            "view_changed": True,
            "goal_verified": True,
            "verification_scope": "in_app_view",
        },
    )

    class _DummyProvider(LLMProvider):
        provider_name = "dummy"
        model_name = "dummy-model"

        async def stream_turn(self, messages: Any, tools: Any = None, **kwargs: Any):  # type: ignore[override]
            yield StreamChunk(text="ok")

    mem = MemoryStore(base_dir=tmp_path / "num_uri_mem")
    reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "num_uri_audit.jsonl"))
    daemon = CleaDaemon(
        agent=AgentLoop(provider=_DummyProvider(), registry=reg, memory=mem),
        token="tok",
        token_file=tmp_path / "tok",
        lock_file=tmp_path / "daemon.lock",
        focus_backend=_FakeFocusBackend(process="chrome.exe"),
        view_fingerprint_fn=lambda _h=None: WindowViewFingerprint(
            hwnd=5050, dhash_hex=dhash_to_hex(0x1111), heading="App", source="injected"
        ),
        view_settle_seconds=0.0,
    )

    class _FakeWS:
        def __init__(self) -> None:
            self.sent_raw: list[str] = []

        async def send(self, payload: str) -> None:
            self.sent_raw.append(payload)

    ws = _FakeWS()
    conn = _Connection(ws)  # type: ignore[arg-type]

    for uri, expected_scheme in (
        ("tel:5551234", "tel"),
        ("steam:730", "steam"),
        ("discord:123456", "discord"),
    ):
        cdp_probe_calls.clear()
        await daemon._handle_os_open_url(conn, OsOpenUrlRequest(params=OsOpenUrlParams(url=uri)))
        resp = parse_frame(ws.sent_raw[-1])
        assert isinstance(resp, ResponseFrame) and resp.ok is True
        assert resp.result["protocol_scheme"] == expected_scheme
        assert cdp_probe_calls == [], f"CDP must be skipped for {uri}"

    for host_port in ("localhost:8080", "example.com:8080"):
        cdp_probe_calls.clear()
        await daemon._handle_os_open_url(
            conn, OsOpenUrlRequest(params=OsOpenUrlParams(url=host_port))
        )
        resp = parse_frame(ws.sent_raw[-1])
        assert isinstance(resp, ResponseFrame) and resp.ok is True
        assert resp.result.get("protocol_scheme") is None
        assert len(cdp_probe_calls) == 2, f"CDP should run before & after for {host_port}"

    # 2. AgentLoop: numeric custom URI skips app-first redirect and skips CDP before & after
    agent_reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "agent_num.jsonl"))
    agent_calls: list[tuple[str, dict[str, Any]]] = []
    agent_reg.register(
        name="open_or_focus_app",
        description="focus",
        input_schema={"type": "object", "properties": {"app_name": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: agent_calls.append(("open_or_focus_app", kw)) or {"ok": True},
    )
    agent_reg.register(
        name="open_url",
        description="open url",
        input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: (
            agent_calls.append(("open_url", kw))
            or {
                "ok": True,
                "status": "launched",
                "url": kw["url"],
                "protocol_scheme": "steam",
                "view_changed": True,
                "goal_verified": True,
            }
        ),
    )

    class _SteamUriProvider(LLMProvider):
        provider_name = "fake"
        model_name = "fake-model"

        async def stream_turn(
            self, *, messages: list[Message], tools: list[ToolDefinition], system_prompt: str
        ) -> AsyncIterator[StreamChunk]:
            if any(m.role == "tool" for m in messages):
                yield StreamChunk(type="text_delta", text="Launched Steam game.")
                yield StreamChunk(type="done")
                return
            yield StreamChunk(
                type="tool_call",
                tool_call=ToolCall(id="c-steam", name="open_url", arguments={"url": "steam:730"}),
            )
            yield StreamChunk(type="done")

    monkeypatch.setattr(
        "clea.tools.action_harness.get_default_cdp_bridge", lambda: _FailingCdpBridge()
    )
    agent = AgentLoop(
        provider=_SteamUriProvider(),
        registry=agent_reg,
        memory=MemoryStore(base_dir=tmp_path / "agent_num_mem"),
        focus_backend=_FakeFocusBackend(process="chrome.exe"),
    )
    reply = await agent.run_turn(session=Session(id="s-num-uri"), user_text="Launch CS2")
    assert "Launched" in reply
    assert agent_calls == [("open_url", {"url": "steam:730"})]

    # 3. VoiceRunner: numeric custom URIs bypass app-first redirect and send OsOpenUrlRequest
    class _FakeVoiceBackend:
        def __init__(self) -> None:
            self.sent: list[Any] = []

        async def send_tool_responses(self, responses: list[Any]) -> None:
            self.sent.extend(responses)

    voice_reqs: list[Any] = []

    async def _fake_voice_rpc(req: Any, **_kw: Any) -> dict[str, Any]:
        voice_reqs.append(req)
        return {"ok": True, "status": "launched", "url": "discord:123456", "goal_verified": True}

    runner = VoiceRunner(data_dir=tmp_path / "voice_num", enable_hotkey=False)
    runner._rpc = _fake_voice_rpc  # type: ignore[method-assign]
    v_backend = _FakeVoiceBackend()
    await runner._handle_tool_call(
        ToolCallEvent(call_id="v-num-1", name="open_url", arguments={"url": "discord:123456"}),
        v_backend,  # type: ignore[arg-type]
    )
    assert len(voice_reqs) == 1
    assert isinstance(voice_reqs[0], OsOpenUrlRequest)
    assert voice_reqs[0].params.url == "discord:123456"
    assert v_backend.sent[0].is_error is False
    assert runner_mod._is_app_candidate_url("tel:5551234", "tel") is False
    assert runner_mod._is_app_candidate_url("localhost:8080", "localhost") is True


def test_gui_action_press_blank_ref_chord_list_whitespace_fallback_and_arrow_aliases() -> None:
    """press handles blank ref, chord strings inside keys list, whitespace key, and Arrow* keys."""
    focus = _FakeFocusBackend()
    u32 = _FakeKeyboardUser32()

    res_blank_ref = gui_action(
        action="press", ref="", key="Enter", user32=u32, focus_backend=focus
    )
    assert res_blank_ref["ok"] is True
    assert res_blank_ref["action"] == "press_keys"
    assert res_blank_ref["keys"] == ["enter"]

    res_ws_ref = gui_action(
        action="press", ref="   ", key="Escape", user32=u32, focus_backend=focus
    )
    assert res_ws_ref["ok"] is True
    assert res_ws_ref["keys"] == ["escape"]

    res_chord_in_list = gui_action(
        action="press", keys=["ctrl+l"], user32=u32, focus_backend=focus
    )
    assert res_chord_in_list["ok"] is True
    assert res_chord_in_list["keys"] == ["ctrl", "l"]

    res_ws_fallback = gui_action(
        action="press", key="   ", text="Enter", user32=u32, focus_backend=focus
    )
    assert res_ws_fallback["ok"] is True
    assert res_ws_fallback["keys"] == ["enter"]

    for arrow_key, expected in (
        ("ArrowUp", "up"),
        ("ArrowDown", "down"),
        ("ArrowLeft", "left"),
        ("ArrowRight", "right"),
    ):
        res_arrow = gui_action(
            action="press", key=arrow_key, user32=u32, focus_backend=focus
        )
        assert res_arrow["ok"] is True
        assert res_arrow["keys"] == [expected]


