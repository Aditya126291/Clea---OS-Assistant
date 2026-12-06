"""Tests for voice intent-to-tool routing, negative tool guardrails, and focus state injection."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from websockets.asyncio.client import connect

from clea.core import auth
from clea.core.daemon import CleaDaemon, build_daemon
from clea.core.protocol import (
    BaseRequest,
    ChatFocusParams,
    ChatFocusRequest,
    ResponseFrame,
    parse_frame,
)
from clea.memory.store import VOICE_COMPANION_SESSION_ID, MemoryStore
from clea.providers.gemini import GeminiProvider
from clea.surfaces.voice.audio import AudioManager
from clea.surfaces.voice.backends.base import (
    VoiceBackend,
    VoiceBackendEvent,
    VoiceSessionConfig,
    VoiceToolResponse,
    default_voice_tools,
)
from clea.surfaces.voice.backends.gemini_live import GeminiLiveBackend
from clea.surfaces.voice.config import VoiceConfig
from clea.surfaces.voice.memory_hooks import (
    BASE_VOICE_SYSTEM_INSTRUCTION,
    build_voice_system_instruction,
    extract_focused_chat_from_context,
    format_focus_state_context,
    resolve_voice_system_instruction,
)
from clea.surfaces.voice.runner import VoiceRunner
from clea.surfaces.voice.wake_word import WakeWordDetector
from clea.tools.registry import AuditLogger, ToolRegistry


@pytest.fixture(autouse=True)
def _sandbox_clea_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLEA_DATA_DIR", str(tmp_path))


class _FakeLiveBackend(VoiceBackend):
    backend_name = "fake-live"

    def __init__(self) -> None:
        self.connected_config: VoiceSessionConfig | None = None
        self.event_queue: asyncio.Queue[VoiceBackendEvent | None] = asyncio.Queue()

    @property
    def model_name(self) -> str:
        return "fake-live-model"

    async def connect(self, config: VoiceSessionConfig) -> None:
        self.connected_config = config

    async def close(self) -> None:
        await self.event_queue.put(None)

    async def send_audio(self, pcm_bytes: bytes) -> None:
        pass

    async def send_video_frame(self, image_bytes: bytes, *, mime_type: str = "image/jpeg") -> None:
        pass

    async def send_text(self, text: str, *, end_of_turn: bool = True) -> None:
        pass

    async def send_tool_responses(self, responses: list[VoiceToolResponse]) -> None:
        pass

    async def events(self) -> AsyncIterator[VoiceBackendEvent]:
        while True:
            evt = await self.event_queue.get()
            if evt is None:
                break
            yield evt


class _FakeProvider(GeminiProvider):
    def __init__(self) -> None:
        pass

    async def run_chat(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


def _make_fake_audio() -> AudioManager:
    audio = AudioManager()
    audio.start = MagicMock()  # type: ignore[method-assign]
    audio.stop = MagicMock()  # type: ignore[method-assign]
    audio.play_audio = MagicMock()  # type: ignore[method-assign]
    audio.stop_output = MagicMock()  # type: ignore[method-assign]
    audio.set_input_callback = MagicMock()  # type: ignore[method-assign]
    return audio


def _make_fake_wake_word() -> WakeWordDetector:
    mock_model = MagicMock()
    mock_model.predict.return_value = {"hey_jarvis_v0.1": 0.0}
    return WakeWordDetector(model_instance=mock_model)


async def _wait_until(pred: Any, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if pred():
            return
        await asyncio.sleep(0.05)
    raise TimeoutError("Predicate not satisfied within timeout.")


async def _send_rpc(ws: Any, req: BaseRequest) -> ResponseFrame:
    await ws.send(req.model_dump_json())
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
        frame = parse_frame(raw)
        if isinstance(frame, ResponseFrame) and frame.id == req.id:
            return frame


# --- 1. BASE_VOICE_SYSTEM_INSTRUCTION Partitioning & Negative Rules ---


def test_base_voice_system_instruction_partitions_intents_and_blocks_screen_bias() -> None:
    prompt = BASE_VOICE_SYSTEM_INSTRUCTION

    assert "1. Visual / Active Screen Intent" in prompt
    assert "2. Memory / Past Conversation Recall Intent" in prompt
    assert "3. Clea App, Chat Output & Task Action Intent" in prompt
    assert "4. Windows OS & Git Workspace Control" in prompt
    assert "5. General Spoken Q&A" in prompt

    # Hard negative rules against screen-first bias for recall / focus
    assert "NEVER call `look_at_screen`" in prompt
    assert "NEVER tell the user to open or focus a chat on screen" in prompt
    assert "route directly to `post_to_active_chat`" in prompt
    assert "focused_chat_available" in prompt
    assert "Answer directly without calling any tool" in prompt

    # All live voice tools (screen, hybrid recall, UI self-control, task/call) are documented
    for tool in default_voice_tools():
        assert tool.name in prompt
    assert "delete_chat(..., confirmed=True)" in prompt
    assert "create_chat" in prompt


def test_route_4_system_instruction_covers_general_windows_os_tools() -> None:
    prompt = BASE_VOICE_SYSTEM_INSTRUCTION

    # Route 4 heading covers all Windows OS tools
    assert "4. Windows OS & Git Workspace Control" in prompt
    assert "open_or_focus_app" in prompt
    assert "open_url" in prompt
    assert "control_system" in prompt
    assert "control_media_volume" in prompt
    assert "read_clipboard" in prompt
    assert "select_clipboard_item" in prompt
    assert "write_clipboard" in prompt
    assert "ui_snapshot" in prompt
    assert "ui_act" in prompt
    assert "ui_batch" in prompt
    assert "inspect_ui_elements" in prompt
    assert "click_ui_element" in prompt
    assert "gui_action" in prompt
    assert "inspect_git_workspace" in prompt

    # Route 4 directs model not to call look_at_screen first for OS tools
    assert "do NOT call `look_at_screen` first" in prompt

    # Specific routing rules
    assert "open_url(url, browser?)" in prompt
    assert "select_clipboard_item(index)" in prompt
    assert "control_system(action" in prompt
    assert "get_brightness" in prompt
    assert "set_brightness" in prompt
    assert "step_brightness" in prompt
    assert "minimize_window" in prompt
    assert "maximize_window" in prompt
    assert "restore_window" in prompt
    assert "close_window" in prompt
    assert "snap_left" in prompt
    assert "snap_right" in prompt
    assert "winrt_unavailable" in prompt
    assert "no_media_session" in prompt
    assert "lock_screen" in prompt
    assert "open_settings" in prompt
    assert "read_clipboard(max_chars?, include_history?, max_items?)" in prompt
    assert "ui_snapshot(app_name?, max_elements?, include_ocr?)" in prompt
    assert (
        "locate_visual_target(target_description, app_name?, action?, include_som_overlay?)"
        in prompt
    )
    assert "ui_act(ref, action, value?, interval_ms?)" in prompt
    assert "ui_batch(steps, stop_on_error?, stop_on_window_change?)" in prompt
    assert "ui_batch(actions" not in prompt


def test_route_4_universal_semantic_first_and_authentic_execution_rules() -> None:
    prompt = BASE_VOICE_SYSTEM_INSTRUCTION

    # Universal Desktop & Browser UI Execution Policy is general-purpose and app-agnostic
    assert "Universal Desktop & Browser UI Execution Policy" in prompt

    # 1. Semantic Accessibility Grounding First (`ui_snapshot` -> `e#`)
    assert "Semantic Accessibility Grounding First (`ui_snapshot` -> `e#`)" in prompt
    assert "call `ui_snapshot` first" in prompt
    assert "short reference IDs (`e1`, `e2`, ...)" in prompt
    assert "act via `ui_act` or `ui_batch` using those exact `ref` IDs" in prompt
    assert "rather than guessing screen coordinates or calling `look_at_screen`" in prompt
    assert "hidden behind a mode, menu, or overflow toggle" in prompt

    # 2. Authentic UI Execution (Never Simulate or Pre-Compute Results)
    assert "Authentic UI Execution (Never Simulate or Pre-Compute Results)" in prompt
    assert "NEVER compute the final output mentally and type the answer into the app" in prompt
    assert "clear or reset any stale prior state first if needed" in prompt
    assert "trigger the application's real controls/buttons (`ui_act` / `ui_batch`)" in prompt
    assert "read back the resulting output from the returned state diff" in prompt

    # 3. Direct Navigation & Speculative Batching
    assert "Direct Navigation & Speculative Batching" in prompt
    assert (
        "Open target apps (`open_or_focus_app`) or direct destination URLs (`open_url`) in one step"
        in prompt
    )
    assert (
        "NEVER stop after only opening an app or URL when the user asked you to perform an "
        "action inside it" in prompt
    )
    assert "chain the interaction through completion" in prompt
    assert "Group consecutive deterministic steps on the current screen" in prompt
    assert "single `ui_batch` call rather than separate one-action-per-turn round-trips" in prompt

    # 4. Diff-Driven Verification (Vision Only as Last Resort)
    assert "Diff-Driven Verification (Vision Only as Last Resort)" in prompt
    assert "Verify step outcomes from the structural `diff`" in prompt
    assert "`window_changed`" in prompt
    assert "`changed_values`" in prompt
    assert "`added_elements`" in prompt
    assert "updated `snapshot` returned automatically by `ui_act` and `ui_batch`" in prompt
    assert (
        "Only call `look_at_screen` when an application exposes no useful semantic elements"
        in prompt
    )
    assert "<canvas>" in prompt

    # App-agnostic invariant: no hardcoded specific app workflows in policy
    assert "compute 10 factorial" not in prompt
    assert "play the first video" not in prompt


def test_all_route_invariants_and_guardrails_preserved() -> None:
    prompt = BASE_VOICE_SYSTEM_INSTRUCTION

    # Route 1: Screen-only intent guardrails
    assert "1. Visual / Active Screen Intent (`look_at_screen`, `watch_screen`)" in prompt
    assert "Trigger ONLY when the user explicitly asks about what is currently visible" in prompt
    assert "NEVER answer questions about what is currently on the screen" in prompt
    assert "Trust the structured ground-truth window metadata" in prompt

    # Route 2: Memory & conversation recall guardrails
    assert "2. Memory / Past Conversation Recall Intent" in prompt
    assert "HARD NEGATIVE RULE: NEVER call `look_at_screen` or `watch_screen` for memory" in prompt
    assert (
        "NEVER tell the user to open or focus a chat on screen in order to read its history"
        in prompt
    )

    # Route 3: Clea App, Chat Output & Task Action Intent
    assert "3. Clea App, Chat Output & Task Action Intent" in prompt
    assert "route directly to `post_to_active_chat` rather than checking the screen first" in prompt
    assert (
        "CRITICAL: ALWAYS ask the user for explicit verbal confirmation before calling "
        "`delete_chat(..., confirmed=True)`" in prompt
    )

    # Route 4: Windows OS & Git Workspace Control
    assert "4. Windows OS & Git Workspace Control" in prompt
    assert "do NOT call `look_at_screen` first" in prompt
    assert "Universal Desktop & Browser UI Execution Policy" in prompt

    # Route 5: General Spoken Q&A
    assert "5. General Spoken Q&A:" in prompt
    assert (
        "Answer directly without calling any tool when neither screen vision, stored "
        "history, nor app/system actions are needed." in prompt
    )


# --- 2. Tool Schema Negative Constraints & Gemini Live Propagation ---


def test_voice_tool_schemas_enforce_negative_routing_constraints() -> None:
    tools = {t.name: t for t in default_voice_tools()}

    look_desc = tools["look_at_screen"].description
    watch_desc = tools["watch_screen"].description
    search_desc = tools["search_conversations"].description
    post_desc = tools["post_to_active_chat"].description

    expected_negative = (
        "Only use when the user asks about what is currently visible on their screen. "
        "Do NOT call when the user asks about past conversations, memory, stored facts, "
        "or Clea app actions."
    )
    assert expected_negative in look_desc
    assert expected_negative in watch_desc

    assert "across ALL saved text conversations" in search_desc
    assert "Call this immediately" in search_desc
    assert "Never call `look_at_screen`" in search_desc

    assert "focused_chat_available" in post_desc
    assert "without calling `look_at_screen`" in post_desc


def test_gemini_live_config_forwards_updated_tool_descriptions() -> None:
    backend = GeminiLiveBackend(api_key="test-key", client=MagicMock())
    session_cfg = VoiceSessionConfig(
        system_instruction=BASE_VOICE_SYSTEM_INSTRUCTION,
        tools=default_voice_tools(),
    )
    live_cfg = backend._build_live_config(session_cfg)

    declarations = {}
    assert live_cfg.tools is not None
    for tool_entry in live_cfg.tools:
        for fn in tool_entry.function_declarations or []:
            assert fn.name is not None
            declarations[fn.name] = fn

    assert "Do NOT call when the user asks about past conversations" in (
        declarations["look_at_screen"].description or ""
    )
    assert "Do NOT call when the user asks about past conversations" in (
        declarations["watch_screen"].description or ""
    )
    assert "across ALL saved text conversations" in (
        declarations["search_conversations"].description or ""
    )


# --- 3. Deterministic Focus State Formatting & Extraction ---


def test_format_focus_state_context_handles_focused_and_unfocused_states() -> None:
    focused = format_focus_state_context(
        focused_chat_available=True,
        focused_chat_id="  conv-42\n ",
        focused_chat_title="  Docker   Cleanup\nPlan  ",
    )
    assert "## Call Startup Runtime State" in focused
    assert "focused_chat_available: true" in focused
    assert "focused_chat_id: conv-42" in focused
    assert "focused_chat_title: Docker Cleanup Plan" in focused

    untitled = format_focus_state_context(
        focused_chat_available=True,
        focused_chat_id="conv-99",
        focused_chat_title="   ",
    )
    assert "focused_chat_available: true" in untitled
    assert "focused_chat_title: (untitled)" in untitled

    unfocused = format_focus_state_context(focused_chat_available=False)
    assert "## Call Startup Runtime State" in unfocused
    assert "focused_chat_available: false" in unfocused
    assert "NEVER claim a chat is focused" in unfocused
    assert "NEVER ask the user to open or focus a chat" in unfocused

    # Defensive fallback: missing ID or voice_companion ID cannot claim focused=true
    missing_id = format_focus_state_context(focused_chat_available=True, focused_chat_id="  ")
    assert "focused_chat_available: false" in missing_id
    companion_id = format_focus_state_context(
        focused_chat_available=True,
        focused_chat_id=VOICE_COMPANION_SESSION_ID,
        focused_chat_title="Voice Companion",
    )
    assert "focused_chat_available: false" in companion_id


def test_extract_focused_chat_from_context_and_build_instruction() -> None:
    ctx_with_focus = (
        "## Long-Term Memory\nUser works on Clea.\n\n"
        "## Active Focused Text Chat (Read-Only Context)\n"
        "Active Conversation ID: `chat-123`\n"
        "Title: Voice Routing Spec\n"
        "Recent turns in this open text chat:\n"
        "- User: let's fix tool bias"
    )
    chat_id, chat_title = extract_focused_chat_from_context(ctx_with_focus)
    assert chat_id == "chat-123"
    assert chat_title == "Voice Routing Spec"

    instruction_true = build_voice_system_instruction(
        memory_context=ctx_with_focus,
        focused_chat_available=True,
    )
    assert "focused_chat_available: true" in instruction_true
    assert "focused_chat_id: chat-123" in instruction_true
    assert "focused_chat_title: Voice Routing Spec" in instruction_true

    instruction_false = build_voice_system_instruction(
        memory_context="## Long-Term Memory\nUser works on Clea.",
        focused_chat_available=False,
    )
    assert "focused_chat_available: false" in instruction_false
    assert "focused_chat_id:" not in instruction_false


async def test_resolve_voice_system_instruction_explicit_false_without_loader() -> None:
    instruction = await resolve_voice_system_instruction(
        memory_loader=None,
        focused_chat_available=False,
    )
    assert "focused_chat_available: false" in instruction


# --- 4. VoiceRunner Startup Context Injection (Offline, Unfocused, Focused, Daemon Event) ---


async def test_voice_runner_injects_focus_false_when_offline(tmp_path: Path) -> None:
    backend = _FakeLiveBackend()
    runner = VoiceRunner(
        config=VoiceConfig(silence_timeout_seconds=60.0),
        data_dir=tmp_path,
        backend_factory=lambda: backend,
        audio_manager=_make_fake_audio(),
        wake_word_detector=_make_fake_wake_word(),
        enable_hotkey=False,
    )

    await runner.start()
    try:
        await runner.start_call(trigger="hotkey")
        assert backend.connected_config is not None
        sys_inst = backend.connected_config.system_instruction
        assert "focused_chat_available: false" in sys_inst
        assert "focused_chat_id:" not in sys_inst
        await runner.end_call(reason="done")
    finally:
        await runner.stop()


async def test_voice_runner_injects_live_daemon_focus_state_for_hotkey_and_daemon_event(
    tmp_path: Path,
) -> None:
    mem = MemoryStore(base_dir=tmp_path)
    mem.ensure_initialized()
    chat_sid = "chat-focus-1"
    mem.append_transcript_message(
        session_id=chat_sid,
        role="user",
        text="Let's debug CrashLoopBackOff tomorrow.",
        title="K8s Deployment Fix",
        timestamp=datetime.now().astimezone(),
    )

    reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "logs" / "audit.jsonl"))
    daemon: CleaDaemon = build_daemon(
        host="127.0.0.1",
        port=0,
        provider=_FakeProvider(),
        memory=mem,
        registry=reg,
    )
    await daemon.start()
    url = f"ws://127.0.0.1:{daemon.bound_port}"

    backends: list[_FakeLiveBackend] = []

    def _factory() -> _FakeLiveBackend:
        b = _FakeLiveBackend()
        backends.append(b)
        return b

    runner = VoiceRunner(
        config=VoiceConfig(silence_timeout_seconds=60.0),
        data_dir=tmp_path,
        daemon_url=url,
        token=daemon.token,
        backend_factory=_factory,
        audio_manager=_make_fake_audio(),
        wake_word_detector=_make_fake_wake_word(),
        enable_hotkey=False,
    )
    runner_task = asyncio.create_task(runner.run_forever())
    try:
        await _wait_until(lambda: runner._daemon_listener_active)

        # Case A: Unfocused daemon connection -> focused_chat_available: false
        await runner.start_call(trigger="hotkey")
        assert backends[0].connected_config is not None
        inst_unfocused = backends[0].connected_config.system_instruction
        assert "focused_chat_available: false" in inst_unfocused
        assert "focused_chat_id:" not in inst_unfocused
        await runner.end_call(reason="done_a")

        # Focus chat via another UI RPC client on the daemon
        async with connect(url, subprotocols=auth.client_subprotocols(daemon.token)) as ui_ws:
            res = await _send_rpc(
                ui_ws,
                ChatFocusRequest(
                    params=ChatFocusParams(session_id=chat_sid),
                ),
            )
            assert res.ok

        # Case B: Focused chat + hotkey -> focused_chat_available: true with ID & title
        await runner.start_call(trigger="hotkey")
        assert backends[1].connected_config is not None
        inst_focused = backends[1].connected_config.system_instruction
        assert "focused_chat_available: true" in inst_focused
        assert f"focused_chat_id: {chat_sid}" in inst_focused
        assert "focused_chat_title: K8s Deployment Fix" in inst_focused
        await runner.end_call(reason="done_b")

        # Case C: trigger="daemon_event" (skips voice.start_call) still resolves chat.focus!
        await runner.start_call(trigger="daemon_event")
        assert backends[2].connected_config is not None
        inst_daemon_evt = backends[2].connected_config.system_instruction
        assert "focused_chat_available: true" in inst_daemon_evt
        assert f"focused_chat_id: {chat_sid}" in inst_daemon_evt
        assert "focused_chat_title: K8s Deployment Fix" in inst_daemon_evt
        await runner.end_call(reason="done_c")
    finally:
        await runner.stop()
        runner_task.cancel()
        await daemon.stop()


async def test_voice_runner_handles_focus_rpc_error_without_crashing(tmp_path: Path) -> None:
    backend = _FakeLiveBackend()
    runner = VoiceRunner(
        config=VoiceConfig(silence_timeout_seconds=60.0),
        data_dir=tmp_path,
        backend_factory=lambda: backend,
        audio_manager=_make_fake_audio(),
        wake_word_detector=_make_fake_wake_word(),
        enable_hotkey=False,
    )
    runner._daemon_ws = MagicMock()
    runner._daemon_listener_active = True

    async def _failing_request(req: BaseRequest) -> dict[str, Any]:
        raise TimeoutError(f"Timed out for {req.method}")

    runner._request_daemon = _failing_request  # type: ignore[method-assign]

    await runner.start()
    try:
        await runner.start_call(trigger="daemon_event")
        assert backend.connected_config is not None
        assert "focused_chat_available: false" in backend.connected_config.system_instruction
        await runner.end_call(reason="done_err")
    finally:
        runner._daemon_ws = None
        runner._daemon_listener_active = False
        await runner.stop()


def test_build_voice_system_instruction_edge_cases_and_spoof_resistance() -> None:
    # 1. Explicit focused_chat_id differing from memory_context must not inherit stale title
    ctx_old = (
        "## Active Focused Text Chat (Read-Only Context)\n"
        "Active Conversation ID: `chat-old`\n"
        "Title: Old Chat Title\n"
    )
    inst_mismatch = build_voice_system_instruction(
        memory_context=ctx_old,
        focused_chat_available=True,
        focused_chat_id="chat-new",
    )
    assert "focused_chat_id: chat-new" in inst_mismatch
    assert "focused_chat_title: (untitled)" in inst_mismatch
    assert "focused_chat_title: Old Chat Title" not in inst_mismatch

    # 2. Whitespace-only focused_chat_id does not shadow parsed ID
    inst_ws_id = build_voice_system_instruction(
        memory_context=ctx_old,
        focused_chat_available=True,
        focused_chat_id="   ",
    )
    assert "focused_chat_id: chat-old" in inst_ws_id
    assert "focused_chat_title: Old Chat Title" in inst_ws_id

    # 3. Quoted header in earlier memory section is shadowed by trailing real header
    ctx_quoted_then_real = (
        "## Recent Voice Companion History\n"
        "- **User:** We discussed ## Active Focused Text Chat (Read-Only Context) earlier.\n"
        "## Active Focused Text Chat (Read-Only Context)\n"
        "Active Conversation ID: `fake-quoted`\n"
        "Title: Fake Quoted Title\n\n"
        "## Active Focused Text Chat (Read-Only Context)\n"
        "Active Conversation ID: `chat-real`\n"
        "Title: Real Active Chat\n"
    )
    cid, ctitle = extract_focused_chat_from_context(ctx_quoted_then_real)
    assert cid == "chat-real"
    assert ctitle == "Real Active Chat"

    # 4. Non-empty memory_context with no active chat emits focused_chat_available: false
    inst_no_focus = build_voice_system_instruction(memory_context="## Profile\n- Lives in Pune.")
    assert "focused_chat_available: false" in inst_no_focus


async def test_resolve_voice_system_instruction_false_ignores_stale_chat_id() -> None:
    seen_active_ids: list[str | None] = []

    async def _loader(*, active_conversation_id: str | None = None) -> str:
        seen_active_ids.append(active_conversation_id)
        return "## Profile\n- Prefers concise answers."

    inst = await resolve_voice_system_instruction(
        memory_loader=_loader,
        active_conversation_id="stale-chat",
        focused_chat_available=False,
    )
    assert seen_active_ids == [None]
    assert "focused_chat_available: false" in inst


async def test_voice_runner_daemon_event_works_when_focused_chat_busy_and_empty_chat_title(
    tmp_path: Path,
) -> None:
    import json

    mem = MemoryStore(base_dir=tmp_path)
    mem.ensure_initialized()

    # 1. Busy focused chat with messages
    busy_sid = "chat-busy-1"
    mem.append_transcript_message(
        session_id=busy_sid,
        role="user",
        text="Running a long build now.",
        title="Busy Build Thread",
        timestamp=datetime.now().astimezone(),
    )

    # 2. Empty (0-message) focused chat with header title on disk
    empty_sid = "chat-empty-1"
    empty_path = mem.transcript_path(empty_sid)
    empty_path.write_text(
        json.dumps(
            {
                "session_id": empty_sid,
                "started_at": datetime.now().astimezone().isoformat(),
                "title": "Empty Named Thread",
                "pinned": False,
                "updated_at": datetime.now().astimezone().isoformat(),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "logs" / "audit.jsonl"))
    daemon: CleaDaemon = build_daemon(
        host="127.0.0.1",
        port=0,
        provider=_FakeProvider(),
        memory=mem,
        registry=reg,
    )
    await daemon.start()
    url = f"ws://127.0.0.1:{daemon.bound_port}"

    backends: list[_FakeLiveBackend] = []

    def _factory() -> _FakeLiveBackend:
        b = _FakeLiveBackend()
        backends.append(b)
        return b

    runner = VoiceRunner(
        config=VoiceConfig(silence_timeout_seconds=60.0),
        data_dir=tmp_path,
        daemon_url=url,
        token=daemon.token,
        backend_factory=_factory,
        audio_manager=_make_fake_audio(),
        wake_word_detector=_make_fake_wake_word(),
        enable_hotkey=False,
    )
    runner_task = asyncio.create_task(runner.run_forever())
    try:
        await _wait_until(lambda: runner._daemon_listener_active)

        async with connect(url, subprotocols=auth.client_subprotocols(daemon.token)) as ui_ws:
            # Focus busy chat and mark it busy in daemon
            res = await _send_rpc(
                ui_ws,
                ChatFocusRequest(params=ChatFocusParams(session_id=busy_sid)),
            )
            assert res.ok
            daemon._busy_sessions.add(busy_sid)

            # daemon_event uses read-only transcripts.get (not conversation.resume) so it succeeds!
            await runner.start_call(trigger="daemon_event")
            assert backends[0].connected_config is not None
            inst_busy = backends[0].connected_config.system_instruction
            assert "focused_chat_available: true" in inst_busy
            assert f"focused_chat_id: {busy_sid}" in inst_busy
            assert "focused_chat_title: Busy Build Thread" in inst_busy
            assert "Running a long build now." in inst_busy

            # Voice daemon connection must NOT have its current_session_id mutated
            voice_conns = [c for c in daemon._connections if c.is_voice]
            assert len(voice_conns) == 1
            assert voice_conns[0].current_session_id is None
            await runner.end_call(reason="done_busy")
            daemon._busy_sessions.discard(busy_sid)

            # Focus empty (0-message) named chat and trigger via hotkey -> resolves real title!
            res2 = await _send_rpc(
                ui_ws,
                ChatFocusRequest(params=ChatFocusParams(session_id=empty_sid)),
            )
            assert res2.ok
            await runner.start_call(trigger="hotkey")
            assert backends[1].connected_config is not None
            inst_empty = backends[1].connected_config.system_instruction
            assert "focused_chat_available: true" in inst_empty
            assert f"focused_chat_id: {empty_sid}" in inst_empty
            assert "focused_chat_title: Empty Named Thread" in inst_empty
            await runner.end_call(reason="done_empty")
    finally:
        await runner.stop()
        runner_task.cancel()
        await daemon.stop()
