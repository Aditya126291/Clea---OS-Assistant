"""Targeted regression tests for Batch 1 live integration hotfixes (Bugs 1-5)."""

from __future__ import annotations

import asyncio
import io
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import clea.tools.visual_grounding as vg_mod
import clea.tools.windows_os as windows_os_mod
from clea.core.agent import AgentLoop
from clea.core.daemon import CleaDaemon, _Connection
from clea.core.protocol import (
    OsCancelInflightParams,
    OsCancelInflightRequest,
    OsGuiActionParams,
    OsGuiActionRequest,
    OsLocateVisualTargetParams,
    OsLocateVisualTargetRequest,
    OsOpenUrlParams,
    OsOpenUrlRequest,
    OsUiActParams,
    OsUiActRequest,
    OsUiBatchRequest,
    OsUiSnapshotParams,
    OsUiSnapshotRequest,
    ResponseFrame,
    parse_frame,
)
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, StreamChunk, ToolCall
from clea.surfaces.voice.backends.base import (
    ToolCallEvent,
    VoiceSessionConfig,
    VoiceToolResponse,
    default_voice_tools,
)
from clea.surfaces.voice.memory_hooks import BASE_VOICE_SYSTEM_INSTRUCTION
from clea.surfaces.voice.runner import VoiceRunner
from clea.tools.cdp_bridge import CDPBridge, set_default_cdp_bridge
from clea.tools.extension_bridge import (
    ExtensionBridge,
    ExtensionCommandError,
    set_default_extension_bridge,
)
from clea.tools.registry import AuditLogger, RiskLevel, ToolRegistry
from clea.tools.vision import WindowCapture, WindowInfo
from clea.tools.visual_grounding import (
    GeminiVisionGrounderBackend,
    VisualGroundResult,
    locate_visual_target,
    resolve_vision_ground_model,
    set_default_vision_grounder_backend,
)


def _make_png(width: int = 120, height: int = 80) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (20, 30, 40)).save(buf, format="PNG")
    return buf.getvalue()


class _FakeVisionBackend:
    def __init__(self, hwnd: int = 777, title: str = "Spotify Free") -> None:
        self._win = WindowInfo(
            hwnd=hwnd,
            title=title,
            process_name="Spotify.exe",
            bounds=(100, 100, 900, 700),
        )

    def find_window(self, _query: str) -> WindowInfo:
        return self._win

    def get_foreground_window(self) -> WindowInfo:
        return self._win

    def is_minimized(self, _hwnd: int) -> bool:
        return False

    def capture_window_png(self, _hwnd: int) -> WindowCapture:
        return WindowCapture(
            png_bytes=_make_png(800, 600),
            width=800,
            height=600,
            window_title=self._win.title,
            hwnd=self._win.hwnd,
            capture_bounds=self._win.bounds,
        )


class _DummyProvider(LLMProvider):
    provider_name = "dummy"
    model_name = "dummy-model"

    def __init__(self, turns: list[list[StreamChunk]] | None = None) -> None:
        self._turns = list(turns or [])
        self._idx = 0

    async def stream_turn(self, messages: Any, tools: Any = None, **kwargs: Any):  # type: ignore[override]
        chunks = (
            self._turns[self._idx]
            if self._idx < len(self._turns)
            else [StreamChunk(type="done")]
        )
        self._idx += 1
        for chunk in chunks:
            yield chunk


class _FakeWs:
    def __init__(self) -> None:
        self.sent_raw: list[str] = []

    async def send(self, payload: str) -> None:
        self.sent_raw.append(payload)

    def parsed_frames(self) -> list[Any]:
        return [parse_frame(raw) for raw in self.sent_raw]


# ---------------------------------------------------------------------------
# Bug 1: locate_visual_target timeout, lock-free execution, cancel_inflight,
#        and Voice 20s RPC timeout
# ---------------------------------------------------------------------------


def test_visual_grounding_model_falls_back_to_clea_model_and_sets_http_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLEA_VISION_GROUND_MODEL", raising=False)
    monkeypatch.setenv("CLEA_MODEL", "gemini-3.5-flash-lite")
    assert resolve_vision_ground_model() == "gemini-3.5-flash-lite"

    monkeypatch.setenv("CLEA_VISION_GROUND_MODEL", "gemini-custom-vision")
    assert resolve_vision_ground_model() == "gemini-custom-vision"

    client_init_kwargs: list[dict[str, Any]] = []
    generate_configs: list[Any] = []

    class _FakeModels:
        def generate_content(self, *, model: str, contents: list[Any], config: Any) -> Any:
            generate_configs.append(config)
            return SimpleNamespace(
                parsed=VisualGroundResult(
                    found=True,
                    matched_label="Shuffle",
                    box_2d=[850, 350, 910, 410],
                    confidence=0.91,
                    reason="Shuffle icon",
                ),
                text=None,
            )

    class _FakeClientWithHttpOpts:
        def __init__(self, *, api_key: str, http_options: Any = None) -> None:
            client_init_kwargs.append({"api_key": api_key, "http_options": http_options})
            self.models = _FakeModels()

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(vg_mod.genai, "Client", _FakeClientWithHttpOpts)

    backend = GeminiVisionGrounderBackend(timeout_s=12.0)
    res = backend.locate(png_bytes=_make_png(), target_description="Shuffle icon")
    assert res.found is True
    assert len(client_init_kwargs) == 1
    client_opts = client_init_kwargs[0]["http_options"]
    assert client_opts is not None
    assert client_opts.timeout == 12000
    assert client_opts.retry_options.attempts == 1
    assert len(generate_configs) == 1
    req_opts = getattr(generate_configs[0], "http_options", None)
    assert req_opts is not None
    assert 100 <= req_opts.timeout <= 12000
    assert req_opts.retry_options.attempts == 1


def test_locate_visual_target_aborts_cleanly_at_hard_timeout() -> None:
    unblock = threading.Event()

    class _StallingGrounder:
        def locate(self, **_kw: Any) -> VisualGroundResult:
            unblock.wait(timeout=5.0)
            return VisualGroundResult(found=False)

    t0 = time.perf_counter()
    try:
        res = locate_visual_target(
            "Shuffle icon",
            app_name="Spotify",
            action="click",
            grounder_backend=_StallingGrounder(),
            vision_backend=_FakeVisionBackend(),
            timeout_s=0.18,
        )
        elapsed = time.perf_counter() - t0
    finally:
        unblock.set()

    assert res["ok"] is False
    assert res["found"] is False
    assert res["status"] == "timeout"
    assert res["goal_verified"] is False
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_daemon_locate_visual_target_never_holds_os_lock_during_cloud_call_and_cancel_evicts(
    tmp_path: Path,
) -> None:
    """Slow locate_visual_target must not block gui_action, and cancel_inflight resets count."""
    started = asyncio.Event()
    release_cloud = asyncio.Event()

    class _SlowAsyncGrounder:
        def locate(self, **_kw: Any) -> VisualGroundResult:
            return VisualGroundResult(found=False)

        async def locate_async(self, **_kw: Any) -> VisualGroundResult:
            started.set()
            await release_cloud.wait()
            return VisualGroundResult(found=False)

    reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "logs" / "audit.jsonl"))
    agent = AgentLoop(provider=_DummyProvider(), registry=reg, memory=MemoryStore(tmp_path))
    daemon = CleaDaemon(agent=agent)
    daemon.screen_vision_service = SimpleNamespace(backend=_FakeVisionBackend())  # type: ignore[assignment]

    ws = _FakeWs()
    conn = _Connection(ws=ws)  # type: ignore[arg-type]

    set_default_vision_grounder_backend(_SlowAsyncGrounder())
    try:
        locate_req = OsLocateVisualTargetRequest(
            id="req-locate-1",
            params=OsLocateVisualTargetParams(
                target_description="Shuffle icon",
                app_name="Spotify",
                action="click",
            ),
        )
        locate_task = daemon._spawn_os_rpc_task(conn, locate_req)
        await asyncio.wait_for(started.wait(), timeout=2.0)

        # While locate_visual_target is in its cloud call, _os_input_exec_lock MUST be free
        assert daemon._os_input_exec_lock.locked() is False

        # A concurrent gui_action must complete immediately without waiting on locate_visual_target
        gui_req = OsGuiActionRequest(
            id="req-gui-fast",
            params=OsGuiActionParams(action="wait", seconds=0.1),
        )
        t0 = time.perf_counter()
        gui_task = daemon._spawn_os_rpc_task(conn, gui_req)
        await asyncio.wait_for(gui_task, timeout=1.5)
        assert time.perf_counter() - t0 < 1.0

        gui_responses = [
            f
            for f in ws.parsed_frames()
            if isinstance(f, ResponseFrame) and f.id == "req-gui-fast"
        ]
        assert len(gui_responses) == 1
        assert gui_responses[0].ok is True

        # Now cancel inflight: must evict the stalled locate task and reset count to 0
        cancel1 = OsCancelInflightRequest(
            id="req-cancel-1",
            params=OsCancelInflightParams(reason="rpc_timeout"),
        )
        await daemon._handle_os_cancel_inflight(conn, cancel1)
        await asyncio.wait_for(locate_task, timeout=1.5)

        cancel1_resp = [
            f for f in ws.parsed_frames() if isinstance(f, ResponseFrame) and f.id == "req-cancel-1"
        ][-1]
        assert cancel1_resp.ok is True
        assert cancel1_resp.result["cancelled_count"] == 1
        assert len(daemon._os_inflight_tasks) == 0

        # A second cancel_inflight immediately after MUST report cancelled_count == 0
        cancel2 = OsCancelInflightRequest(
            id="req-cancel-2",
            params=OsCancelInflightParams(reason="rpc_timeout"),
        )
        await daemon._handle_os_cancel_inflight(conn, cancel2)
        cancel2_resp = [
            f for f in ws.parsed_frames() if isinstance(f, ResponseFrame) and f.id == "req-cancel-2"
        ][-1]
        assert cancel2_resp.ok is True
        assert cancel2_resp.result["cancelled_count"] == 0
    finally:
        release_cloud.set()
        set_default_vision_grounder_backend(None)


@pytest.mark.asyncio
async def test_voice_runner_uses_20s_timeout_for_locate_visual_target_and_ui_batch(
    tmp_path: Path,
) -> None:
    recorded_timeouts: list[tuple[str, float]] = []

    class _FakeBackend:
        def __init__(self) -> None:
            self.sent: list[VoiceToolResponse] = []

        async def send_tool_responses(self, responses: list[VoiceToolResponse]) -> None:
            self.sent.extend(responses)

    runner = VoiceRunner(data_dir=tmp_path)
    backend = _FakeBackend()

    async def _fake_rpc(req: Any, *, timeout: float = 10.0) -> dict[str, Any]:
        recorded_timeouts.append((req.method, timeout))
        if isinstance(req, OsLocateVisualTargetRequest):
            return {
                "ok": True,
                "found": True,
                "status": "located",
                "ref": "v1",
                "action": "locate",
                "goal_verified": True,
            }
        if isinstance(req, OsUiBatchRequest):
            return {
                "ok": True,
                "status": "completed",
                "steps_executed": 1,
                "goal_verified": True,
            }
        return {"ok": True}

    runner._rpc = _fake_rpc  # type: ignore[method-assign]

    await runner._handle_tool_call(
        ToolCallEvent(
            call_id="call-v1",
            name="locate_visual_target",
            arguments={
                "target_description": "Shuffle icon",
                "app_name": "Spotify",
                "action": "click",
            },
        ),
        backend,  # type: ignore[arg-type]
    )
    await runner._handle_tool_call(
        ToolCallEvent(
            call_id="call-b1",
            name="ui_batch",
            arguments={"steps": [{"op": "wait", "seconds": 0.1}]},
        ),
        backend,  # type: ignore[arg-type]
    )

    by_method = dict(recorded_timeouts)
    assert by_method["os.locate_visual_target"] == 20.0
    assert by_method["os.ui_batch"] == 20.0


# ---------------------------------------------------------------------------
# Bug 2: Desktop gui_action(action="type") without b# ref normalizes to type_text
# ---------------------------------------------------------------------------


def test_gui_action_type_without_ref_normalizes_to_type_text_and_preserves_browser_ref() -> None:
    sent_calls: list[int] = []

    class _FakeUser32:
        def GetForegroundWindow(self) -> int:
            return 1234

        def GetAsyncKeyState(self, _vk: int) -> int:
            return 0

        def SendInput(self, count: int, _inputs: Any, _size: int) -> int:
            sent_calls.append(count)
            return count

    res = windows_os_mod.gui_action(
        "type",
        text="Batch 1 verified",
        user32=_FakeUser32(),
        require_foreground=False,
    )
    assert res["ok"] is True
    assert res["action"] == "type_text"
    assert res["char_count"] == len("Batch 1 verified")
    assert sum(sent_calls) > 0

    # Blank ref string also normalizes cleanly to desktop type_text
    res_blank = windows_os_mod.gui_action(
        "type",
        ref="   ",
        text="OK",
        user32=_FakeUser32(),
        require_foreground=False,
    )
    assert res_blank["ok"] is True
    assert res_blank["action"] == "type_text"

    # Empty text without ref still fails cleanly
    with pytest.raises(ValueError, match="non-empty string"):
        windows_os_mod.gui_action("type", text="", user32=_FakeUser32(), require_foreground=False)

    # Browser ref 'b1' preserves CDP/MV3 browser ref typing unchanged
    act_calls: list[tuple[str, str, str | None]] = []

    class _FakeBridge:
        def act_sync(
            self,
            ref: str,
            action: str,
            *,
            text: str | None = None,
            key: str | None = None,
        ) -> dict[str, Any]:
            act_calls.append((ref, action, text))
            return {"ok": True, "ref": ref, "action": action, "transport": "mv3_extension"}

    res_browser = windows_os_mod.gui_action(
        "type",
        ref="b1",
        text="search query",
        cdp_bridge=_FakeBridge(),  # type: ignore[arg-type]
    )
    assert res_browser["ok"] is True
    assert res_browser["transport"] == "mv3_extension"
    assert act_calls == [("b1", "type", "search query")]


# ---------------------------------------------------------------------------
# Bug 3: AgentLoop recovery after unknown tool / failed UI call + gui_batch audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_loop_recovers_after_unknown_gui_batch_and_ui_failure(tmp_path: Path) -> None:
    reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "logs" / "audit.jsonl"))
    reg.register(
        name="gui_action",
        description="Desktop GUI action",
        input_schema={"type": "object", "properties": {"action": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: {"ok": True, "status": "completed", "action": kw.get("action")},
    )
    reg.register(
        name="ui_batch",
        description="Batch UI actions",
        input_schema={"type": "object", "properties": {"steps": {"type": "array"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **_kw: {"ok": False, "status": "partial_error", "error": "stale_ref"},
    )

    # 1. Unknown `gui_batch` followed by valid `gui_action` -> NO false override
    provider_recover_unknown = _DummyProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="c1", name="gui_batch", arguments={"steps": []}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c2",
                        name="gui_action",
                        arguments={"action": "type_text", "text": "Batch 1 verified"},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(type="text_delta", text="Typed 'Batch 1 verified' into Notepad."),
                StreamChunk(type="done"),
            ],
        ]
    )
    agent1 = AgentLoop(
        provider=provider_recover_unknown,
        registry=reg,
        memory=MemoryStore(tmp_path / "m1"),
    )
    sess1 = agent1.memory.new_session() if hasattr(agent1.memory, "new_session") else None
    from clea.core.sessions import Session

    s1 = sess1 or Session()
    reply1 = await agent1.run_turn(session=s1, user_text="Type Batch 1 verified in Notepad")
    assert reply1 == "Typed 'Batch 1 verified' into Notepad."
    assert "could not complete or verify" not in reply1

    # 2. Model calls `ui_batch` (fails), recovers with `gui_action` -> NO false override
    provider_recover_ui = _DummyProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="u1", name="ui_batch", arguments={"steps": [{"op": "wait"}]}
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="u2",
                        name="gui_action",
                        arguments={"action": "press_keys", "keys": ["ctrl", "s"]},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(type="text_delta", text="Saved the file in Notepad."),
                StreamChunk(type="done"),
            ],
        ]
    )
    agent2 = AgentLoop(
        provider=provider_recover_ui, registry=reg, memory=MemoryStore(tmp_path / "m2")
    )
    reply2 = await agent2.run_turn(session=Session(), user_text="Save Notepad")
    assert reply2 == "Saved the file in Notepad."

    # 3. Unknown `gui_batch` with NO subsequent recovery -> STILL overrides false "Done!"
    provider_unrecovered = _DummyProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id="x1", name="gui_batch", arguments={"steps": []}),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(type="text_delta", text="Done! Finished typing."),
                StreamChunk(type="done"),
            ],
        ]
    )
    agent3 = AgentLoop(
        provider=provider_unrecovered, registry=reg, memory=MemoryStore(tmp_path / "m3")
    )
    reply3 = await agent3.run_turn(session=Session(), user_text="Type in Notepad")
    assert "could not complete or verify" in reply3
    assert "gui_batch" in reply3


def test_no_accidental_gui_batch_mentions_in_src() -> None:
    src_root = Path(__file__).resolve().parents[1] / "src" / "clea"
    hits = [
        str(p.relative_to(src_root))
        for p in src_root.rglob("*.py")
        if "gui_batch" in p.read_text(encoding="utf-8")
    ]
    assert hits == []


# ---------------------------------------------------------------------------
# Bug 4: MV3 Extension-First Routing (zero CDP attach) + Active-Tab Freshness
#        + explicit transport field on RPC responses
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mv3_extension_first_zero_cdp_attach_and_active_tab_freshness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    # Guarantee zero live Win32 window enumeration / foreground hooks in this unit test.
    monkeypatch.setattr(windows_os_mod, "_enumerate_windows_ctypes", lambda *_a, **_kw: [])

    ext_test_path = Path(__file__).resolve().parent / "test_extension_bridge.py"
    spec = importlib.util.spec_from_file_location("_ext_bridge_helpers", ext_test_path)
    assert spec is not None and spec.loader is not None
    ext_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ext_mod)
    FakeMV3ExtensionClient = ext_mod.FakeMV3ExtensionClient

    token_path = tmp_path / "extension_bridge.token"
    ext_client = FakeMV3ExtensionClient(browser="chrome")
    # Two Chrome windows/tabs; Clea HUD has OS focus so NEITHER Chrome window has focused=True.
    # Tab 101 (Gmail) appears FIRST in tabs.list; Tab 202 (Hacker News) appears SECOND.
    ext_client.tabs = {
        101: {
            "id": 101,
            "windowId": 10,
            "windowType": "normal",
            "windowState": "normal",
            "title": "Inbox - Gmail",
            "url": "https://mail.google.com/mail/u/0/#inbox",
            "active": True,
            "focused": False,
            "audible": False,
            "isPwa": False,
            "history": [
                {"url": "https://mail.google.com/mail/u/0/#inbox", "title": "Inbox - Gmail"}
            ],
            "history_idx": 0,
            "elements": [{"ref": "b1", "role": "button", "tag": "button", "name": "Compose"}],
            "text": "Gmail Inbox messages should NOT be returned for Hacker News",
        },
        202: {
            "id": 202,
            "windowId": 20,
            "windowType": "normal",
            "windowState": "normal",
            "title": "Hacker News",
            "url": "https://news.ycombinator.com/",
            "active": True,
            "focused": False,
            "audible": False,
            "isPwa": False,
            "history": [{"url": "https://news.ycombinator.com/", "title": "Hacker News"}],
            "history_idx": 0,
            "elements": [
                {
                    "ref": "b1",
                    "role": "link",
                    "tag": "a",
                    "name": "new",
                    "href": "https://news.ycombinator.com/newest",
                    "nav_url": "https://news.ycombinator.com/newest",
                    "nav_title": "New Links | Hacker News",
                }
            ],
            "text": "HN Front Page",
        },
    }

    cdp_connect_attempts: list[str] = []

    async def _forbid_cdp_connect(url: str, **_kw: Any) -> Any:
        cdp_connect_attempts.append(url)
        raise AssertionError(f"CDP MUST NOT attach while MV3 extension is connected: {url}")

    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("9333\n/devtools/browser/should-never-attach\n", encoding="utf-8")

    async with ExtensionBridge(host="127.0.0.1", port=0, token_file=token_path) as ext_bridge:
        await ext_client.connect(ext_bridge.bound_port, ext_bridge.token)
        cdp_bridge = CDPBridge(
            devtools_port_path=port_file,
            env={},
            ws_connector=_forbid_cdp_connect,
            extension_bridge=ext_bridge,
        )
        set_default_extension_bridge(ext_bridge)
        set_default_cdp_bridge(cdp_bridge)
        try:
            # 1. open_url WITHOUT browser=... routes through connected MV3 extension (zero CDP!)
            open_res = await asyncio.to_thread(
                windows_os_mod.open_url,
                "https://news.ycombinator.com/newest",
                cdp_bridge=cdp_bridge,
                app_catalog_fetcher=list,
                window_enumerator=list,
            )
            assert open_res["ok"] is True
            assert open_res["transport"] == "mv3_extension"
            assert open_res["url"] == "https://news.ycombinator.com/newest"
            assert cdp_connect_attempts == []

            nav_tab_id = int(open_res["target_id"])
            assert nav_tab_id != 101
            # Simulate fresh page text & elements on the navigated tab (still NOT OS-focused!)
            ext_client.tabs[nav_tab_id]["focused"] = False
            ext_client.tabs[nav_tab_id]["text"] = "Fresh Hacker News /newest stories"
            ext_client.tabs[nav_tab_id]["title"] = "New Links | Hacker News"
            ext_client.tabs[nav_tab_id]["elements"] = [
                {
                    "ref": "b1",
                    "role": "link",
                    "tag": "a",
                    "name": "newest story",
                    "href": "https://news.ycombinator.com/item?id=1",
                    "nav_url": "https://news.ycombinator.com/item?id=1",
                    "nav_title": "Story 1 | Hacker News",
                }
            ]

            # 2. Subsequent read_page_text / state / snapshot with NO target_id
            #    MUST pick freshly navigated tab (NOT Tab 101 Gmail!)
            page_state = await cdp_bridge.cdp_get_active_page_state()
            assert page_state["ok"] is True
            assert page_state["transport"] == "mv3_extension"
            assert page_state["target_id"] == str(nav_tab_id)
            assert page_state["url"] == "https://news.ycombinator.com/newest"

            page_txt = await cdp_bridge.read_page_text()
            assert page_txt["ok"] is True
            assert page_txt["transport"] == "mv3_extension"
            assert page_txt["target_id"] == str(nav_tab_id)
            assert "Fresh Hacker News /newest stories" in page_txt["text"]

            snap = await cdp_bridge.cdp_snapshot()
            assert snap["ok"] is True
            assert snap["transport"] == "mv3_extension"
            assert snap["target_id"] == str(nav_tab_id)

            # 3. Daemon OS RPCs explicitly surface "transport": "mv3_extension"
            reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "logs" / "audit.jsonl"))
            agent = AgentLoop(provider=_DummyProvider(), registry=reg, memory=MemoryStore(tmp_path))
            daemon = CleaDaemon(agent=agent, extension_bridge=ext_bridge)
            ws = _FakeWs()
            conn = _Connection(ws=ws)  # type: ignore[arg-type]

            # 3a. Daemon os.ui_snapshot immediately targets the freshly navigated tab (301)
            await daemon._handle_os_ui_snapshot(
                conn,
                OsUiSnapshotRequest(
                    id="rpc-snap-fresh",
                    params=OsUiSnapshotParams(app_name="chrome"),
                ),
            )
            fresh_snap_resp = [
                f
                for f in ws.parsed_frames()
                if isinstance(f, ResponseFrame) and f.id == "rpc-snap-fresh"
            ][-1]
            assert fresh_snap_resp.ok is True
            assert fresh_snap_resp.result["transport"] == "mv3_extension"
            assert fresh_snap_resp.result["target_id"] == str(nav_tab_id)

            # 3b. Explicit daemon os.open_url + os.ui_snapshot + os.ui_act surface mv3_extension
            await daemon._handle_os_open_url(
                conn,
                OsOpenUrlRequest(
                    id="rpc-open",
                    params=OsOpenUrlParams(
                        url="https://news.ycombinator.com/newest",
                        browser="chrome",
                    ),
                ),
            )
            open_rpc_resp = [
                f for f in ws.parsed_frames() if isinstance(f, ResponseFrame) and f.id == "rpc-open"
            ][-1]
            assert open_rpc_resp.ok is True
            assert open_rpc_resp.result["transport"] == "mv3_extension"
            rpc_nav_tab_id = str(open_rpc_resp.result["target_id"])

            await daemon._handle_os_ui_snapshot(
                conn,
                OsUiSnapshotRequest(
                    id="rpc-snap",
                    params=OsUiSnapshotParams(app_name="chrome"),
                ),
            )
            snap_rpc_resp = [
                f for f in ws.parsed_frames() if isinstance(f, ResponseFrame) and f.id == "rpc-snap"
            ][-1]
            assert snap_rpc_resp.ok is True
            assert snap_rpc_resp.result["transport"] == "mv3_extension"
            assert snap_rpc_resp.result["target_id"] == rpc_nav_tab_id

            await daemon._handle_os_ui_act(
                conn,
                OsUiActRequest(
                    id="rpc-act",
                    params=OsUiActParams(ref="b1", action="click"),
                ),
            )
            act_rpc_resp = [
                f for f in ws.parsed_frames() if isinstance(f, ResponseFrame) and f.id == "rpc-act"
            ][-1]
            assert act_rpc_resp.ok is True
            assert act_rpc_resp.result["transport"] == "mv3_extension"

            # Zero CDP attaches across the entire workflow!
            assert cdp_connect_attempts == []

            # 4. Non-restricted ExtensionCommandError on http(s) tab does NOT probe CDP
            async def _raise_cmd_err(*_a: Any, **_kw: Any) -> dict[str, Any]:
                raise ExtensionCommandError("dom.snapshot", "scripting_error", "transient error")

            orig_snap = ext_bridge.snapshot
            ext_bridge.snapshot = _raise_cmd_err  # type: ignore[method-assign]
            try:
                err_res = await cdp_bridge.cdp_snapshot()
                assert err_res["ok"] is False
                assert err_res["transport"] == "mv3_extension"
                assert err_res["status"] == "extension_error"
                assert cdp_connect_attempts == []
            finally:
                ext_bridge.snapshot = orig_snap  # type: ignore[method-assign]
        finally:
            set_default_extension_bridge(None)
            set_default_cdp_bridge(None)
            await ext_client.disconnect()
            await cdp_bridge.aclose()


# ---------------------------------------------------------------------------
# Bug 5: Voice anti-narration, modal dismissal & visual grounding prompt/tools
# ---------------------------------------------------------------------------


def test_voice_system_prompt_and_tool_declarations_enforce_batch1_rules() -> None:
    prompt = BASE_VOICE_SYSTEM_INSTRUCTION.lower()
    # Anti-narration discipline
    assert "zero play-by-play narration" in prompt
    assert "on it." in prompt
    assert "silently" in prompt
    # Modal / promotional overlay self-sufficiency
    assert "promotional overlay" in prompt
    assert "dismiss" in prompt
    # Icon-only visual grounding escalation
    assert "locate_visual_target" in prompt
    assert "shuffle" in prompt
    assert "icon-only" in prompt

    # locate_visual_target is registered in default Voice tool declarations
    tools = {t.name: t for t in default_voice_tools()}
    assert "locate_visual_target" in tools
    decl = tools["locate_visual_target"]
    assert "icon-only" in decl.description.lower()
    assert "target_description" in decl.parameters_schema.get("required", [])
    cfg = VoiceSessionConfig(system_instruction=BASE_VOICE_SYSTEM_INSTRUCTION)
    assert any(t.name == "locate_visual_target" for t in cfg.tools)
    # Keep the anti-narration rule app-agnostic (no hardcoded Spotify)
    assert "opening spotify" not in prompt


# ---------------------------------------------------------------------------
# Review-Pass Deep Regressions (Real SDK timeout, ActionCancelledError, Tab Freshness)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_genai_sdk_stalled_http_reports_timeout_status_sync_and_async() -> None:
    """Real google-genai Client against a hanging TCP socket fails fast with status='timeout'."""
    import socket

    from google import genai

    from clea.tools.visual_grounding import _build_http_options, locate_visual_target_async

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(5)
    accepted: list[socket.socket] = []
    stop = threading.Event()

    def _accept_forever() -> None:
        srv.settimeout(0.1)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
                accepted.append(conn)
            except TimeoutError:
                continue
            except OSError:
                break

    t = threading.Thread(target=_accept_forever, daemon=True)
    t.start()
    try:
        opts = _build_http_options(0.35)
        opts.base_url = f"http://127.0.0.1:{port}"
        client = genai.Client(api_key="test-key", http_options=opts)
        backend = GeminiVisionGrounderBackend(client=client, timeout_s=0.35)
        vision = _FakeVisionBackend()

        t0 = time.perf_counter()
        sync_res = locate_visual_target(
            "Shuffle icon",
            action="locate",
            grounder_backend=backend,
            vision_backend=vision,
            timeout_s=0.35,
        )
        sync_dt = time.perf_counter() - t0
        assert sync_res["ok"] is False
        assert sync_res["status"] == "timeout"
        assert sync_res["goal_verified"] is False
        assert sync_dt < 2.0

        t1 = time.perf_counter()
        async_res, _ = await locate_visual_target_async(
            "Shuffle icon",
            action="locate",
            grounder_backend=backend,
            vision_backend=vision,
            timeout_s=0.35,
        )
        async_dt = time.perf_counter() - t1
        assert async_res["ok"] is False
        assert async_res["status"] == "timeout"
        assert async_res["goal_verified"] is False
        assert async_dt < 2.0
    finally:
        stop.set()
        for c in accepted:
            c.close()
        srv.close()
        t.join(timeout=1.0)


@pytest.mark.asyncio
async def test_daemon_cooperative_action_cancelled_error_returns_structured_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ActionCancelledError in gui_action/ui_act/ui_batch yields status='cancelled', never error."""
    from clea.core import daemon as daemon_mod
    from clea.core.protocol import OsUiBatchParams, UiBatchStep
    from clea.tools.windows_os import ActionCancelledError

    reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "logs" / "audit.jsonl"))
    agent = AgentLoop(provider=_DummyProvider(), registry=reg, memory=MemoryStore(tmp_path))
    daemon = CleaDaemon(agent=agent)
    ws = _FakeWs()
    conn = _Connection(ws=ws)  # type: ignore[arg-type]

    state_diff_calls: list[str] = []
    orig_attach = daemon._attach_state_diff

    async def _spy_attach(res: Any, *args: Any, **kwargs: Any) -> Any:
        state_diff_calls.append(str(res.get("action") if isinstance(res, dict) else ""))
        return await orig_attach(res, *args, **kwargs)

    daemon._attach_state_diff = _spy_attach  # type: ignore[method-assign]

    def _cancel_gui(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise ActionCancelledError("cancelled gui")

    def _cancel_act(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise ActionCancelledError("cancelled act")

    def _cancel_batch(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise ActionCancelledError("cancelled batch")

    monkeypatch.setattr(daemon_mod, "gui_action", _cancel_gui)
    monkeypatch.setattr(daemon_mod, "ui_act", _cancel_act)
    monkeypatch.setattr(daemon_mod, "ui_batch", _cancel_batch)

    await daemon._dispatch_request(
        conn,
        OsGuiActionRequest(id="c-gui", params=OsGuiActionParams(action="type_text", text="x")),
    )
    await daemon._dispatch_request(
        conn,
        OsUiActRequest(id="c-act", params=OsUiActParams(ref="e1", action="click")),
    )
    await daemon._dispatch_request(
        conn,
        OsUiBatchRequest(
            id="c-batch",
            params=OsUiBatchParams(steps=[UiBatchStep(op="wait", seconds=0.1)]),
        ),
    )

    by_id = {f.id: f for f in ws.parsed_frames() if isinstance(f, ResponseFrame)}
    for rid in ("c-gui", "c-act", "c-batch"):
        resp = by_id[rid]
        assert resp.ok is True, f"{rid} unexpectedly errored: {resp.error}"
        assert resp.result["ok"] is False
        assert resp.result["status"] == "cancelled"
        assert resp.result["cancelled"] is True
        assert resp.result["goal_verified"] is False
    # Cancelled gui_action and ui_batch must not run post-action _attach_state_diff
    assert state_diff_calls == []


@pytest.mark.asyncio
async def test_extension_tab_selection_active_beats_inactive_and_chrome_app_ignores_win32_newtab(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Active tab beats inactive _last_tab_id; active preferred non-blank beats focused newtab;
    ui_snapshot/os.inspect_ui_elements(app_name='chrome') ignores Win32 'New Tab' title."""
    import importlib.util

    from clea.core import daemon as daemon_mod
    from clea.core.protocol import OsInspectUiElementsParams, OsInspectUiElementsRequest
    from clea.tools.extension_bridge import ExtensionTabInfo
    from clea.tools.windows_os import EnumeratedWindow, inspect_ui_elements, ui_snapshot

    monkeypatch.setattr(windows_os_mod, "_enumerate_windows_ctypes", lambda *_a, **_kw: [])

    # 1. Active tab in same window beats stale inactive _last_tab_id
    tabs_switched = [
        ExtensionTabInfo(
            id=10,
            window_id=1,
            window_type="normal",
            window_state="normal",
            title="New Links | Hacker News",
            url="https://news.ycombinator.com/newest",
            active=False,
            focused=False,
            audible=False,
        ),
        ExtensionTabInfo(
            id=11,
            window_id=1,
            window_type="normal",
            window_state="normal",
            title="Example Domain",
            url="https://example.com/",
            active=True,
            focused=False,
            audible=False,
        ),
    ]
    selector_bridge = ExtensionBridge(host="127.0.0.1", port=0, token_file=tmp_path / "sel.token")
    chosen_active = selector_bridge.select_tab(tabs_switched, preferred_tab_id=10)
    assert chosen_active is not None and chosen_active.id == 11

    # 2. Active preferred non-blank tab beats focused blank chrome://newtab in another window
    tabs_blank_focus = [
        ExtensionTabInfo(
            id=20,
            window_id=2,
            window_type="normal",
            window_state="normal",
            title="New Tab",
            url="chrome://newtab/",
            active=True,
            focused=True,
            audible=False,
        ),
        ExtensionTabInfo(
            id=10,
            window_id=1,
            window_type="normal",
            window_state="normal",
            title="New Links | Hacker News",
            url="https://news.ycombinator.com/newest",
            active=True,
            focused=False,
            audible=False,
        ),
    ]
    chosen_non_blank = selector_bridge.select_tab(tabs_blank_focus, preferred_tab_id=10)
    assert chosen_non_blank is not None and chosen_non_blank.id == 10

    # 3. ui_snapshot(app_name="chrome") and os.inspect_ui_elements(app_name="chrome") ignore
    #    arbitrary Win32 "New Tab - Google Chrome" window title when MV3 extension is connected.
    ext_test_path = Path(__file__).resolve().parent / "test_extension_bridge.py"
    spec = importlib.util.spec_from_file_location("_ext_bridge_helpers_review", ext_test_path)
    assert spec is not None and spec.loader is not None
    ext_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ext_mod)
    ext_client = ext_mod.FakeMV3ExtensionClient(browser="chrome")
    ext_client.tabs = {
        101: {
            "id": 101,
            "windowId": 10,
            "windowType": "normal",
            "windowState": "normal",
            "title": "New Tab",
            "url": "chrome://newtab/",
            "active": True,
            "focused": True,
            "audible": False,
            "isPwa": False,
            "elements": [],
            "text": "",
        },
        202: {
            "id": 202,
            "windowId": 20,
            "windowType": "normal",
            "windowState": "normal",
            "title": "New Links | Hacker News",
            "url": "https://news.ycombinator.com/newest",
            "active": True,
            "focused": False,
            "audible": False,
            "isPwa": False,
            "elements": [{"ref": "b1", "role": "link", "tag": "a", "name": "Fresh HN Story"}],
            "text": "Fresh HN Story on /newest",
        },
    }

    token_file = tmp_path / "ext_win32_title.token"
    cdp_attempts: list[str] = []

    async def _fail_cdp(url: str, **_kw: Any) -> Any:
        cdp_attempts.append(url)
        raise AssertionError(f"CDP must not attach when extension is connected: {url}")

    async with ExtensionBridge(host="127.0.0.1", port=0, token_file=token_file) as ext_bridge:
        await ext_client.connect(ext_bridge.bound_port, ext_bridge.token)
        cdp_bridge = CDPBridge(
            ws_connector=_fail_cdp,
            env={},
            extension_bridge=ext_bridge,
        )
        set_default_extension_bridge(ext_bridge)
        set_default_cdp_bridge(cdp_bridge)
        try:
            ext_bridge._last_tab_id = 202

            fake_windows = [
                EnumeratedWindow(
                    hwnd=9001,
                    title="New Tab - Google Chrome",
                    process_name="chrome.exe",
                )
            ]
            snap = await asyncio.to_thread(
                ui_snapshot,
                "chrome",
                cdp_bridge=cdp_bridge,
                window_enumerator=lambda: fake_windows,
            )
            assert snap["ok"] is True
            assert snap["transport"] == "mv3_extension"
            assert snap["url"] == "https://news.ycombinator.com/newest"
            assert cdp_attempts == []

            insp = await asyncio.to_thread(
                inspect_ui_elements,
                "chrome",
                cdp_bridge=cdp_bridge,
                window_enumerator=lambda: fake_windows,
            )
            assert insp["ok"] is True
            assert insp["transport"] == "mv3_extension"

            reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "logs" / "audit_insp.jsonl"))
            agent = AgentLoop(
                provider=_DummyProvider(), registry=reg, memory=MemoryStore(tmp_path)
            )
            daemon = CleaDaemon(agent=agent)
            daemon.extension_bridge = ext_bridge
            ws = _FakeWs()
            conn = _Connection(ws=ws)  # type: ignore[arg-type]

            def _stub_inspect(app_name: str | None = None, max_elements: int = 60) -> Any:
                return inspect_ui_elements(
                    app_name,
                    max_elements,
                    cdp_bridge=cdp_bridge,
                    window_enumerator=lambda: fake_windows,
                )

            monkeypatch.setattr(daemon_mod, "inspect_ui_elements", _stub_inspect)
            await daemon._dispatch_request(
                conn,
                OsInspectUiElementsRequest(
                    id="rpc-insp",
                    params=OsInspectUiElementsParams(app_name="chrome"),
                ),
            )

            insp_resp = [
                f for f in ws.parsed_frames() if isinstance(f, ResponseFrame) and f.id == "rpc-insp"
            ][-1]
            assert insp_resp.ok is True
            assert insp_resp.result["transport"] == "mv3_extension"
            assert cdp_attempts == []
        finally:
            set_default_extension_bridge(None)
            set_default_cdp_bridge(None)
            await ext_client.disconnect()
            await cdp_bridge.aclose()


@pytest.mark.asyncio
async def test_cdp_bridge_read_only_timeouts_stay_on_mv3_while_connected(
    tmp_path: Path,
) -> None:
    """Connected MV3 read-only timeouts never probe CDP; only disconnect/restricted falls back."""
    import importlib.util

    ext_test_path = Path(__file__).resolve().parent / "test_extension_bridge.py"
    spec = importlib.util.spec_from_file_location("_ext_timeout_helpers", ext_test_path)
    assert spec is not None and spec.loader is not None
    ext_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ext_mod)
    FakeMV3ExtensionClient = ext_mod.FakeMV3ExtensionClient
    _MinimalCDPState = ext_mod._MinimalCDPState

    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("9333\n/devtools/browser/timeout-guard\n", encoding="utf-8")
    cdp_state = _MinimalCDPState()
    cdp_connect_calls: list[str] = []
    real_connector = cdp_state.connector()

    async def _tracking_connector(url: str, **kw: Any) -> Any:
        cdp_connect_calls.append(url)
        return await real_connector(url, **kw)

    ext_client = FakeMV3ExtensionClient(browser="chrome")
    token_file = tmp_path / "ext_timeout_guard.token"

    async with ExtensionBridge(
        host="127.0.0.1",
        port=0,
        token_file=token_file,
        command_timeout=0.12,
    ) as ext_bridge:
        await ext_client.connect(ext_bridge.bound_port, ext_bridge.token)
        cdp_bridge = CDPBridge(
            devtools_port_path=port_file,
            env={},
            ws_connector=_tracking_connector,
            extension_bridge=ext_bridge,
        )
        try:
            # 1. While connected, timeouts on all 5 read-only methods stay on mv3_extension
            ext_client.hang_methods.update({"tabs.list", "dom.snapshot", "dom.read_text"})
            assert ext_bridge.is_connected is True

            targets = await cdp_bridge.list_targets()
            assert targets == []
            assert cdp_bridge.last_transport == "mv3_extension"

            tabs_res = await cdp_bridge.list_tabs()
            assert tabs_res["ok"] is False
            assert tabs_res["status"] == "timeout"
            assert tabs_res["transport"] == "mv3_extension"

            state_res = await cdp_bridge.cdp_get_active_page_state()
            assert state_res["ok"] is False
            assert state_res["status"] == "timeout"
            assert state_res["transport"] == "mv3_extension"

            snap_res = await cdp_bridge.cdp_snapshot()
            assert snap_res["ok"] is False
            assert snap_res["status"] == "timeout"
            assert snap_res["transport"] == "mv3_extension"

            text_res = await cdp_bridge.read_page_text()
            assert text_res["ok"] is False
            assert text_res["status"] == "timeout"
            assert text_res["transport"] == "mv3_extension"

            assert cdp_connect_calls == []

            # 2. Explicit restricted_page still falls back cleanly to CDP
            ext_client.hang_methods.clear()
            ext_client.force_restricted_tabs.add(202)
            restricted_snap = await cdp_bridge.cdp_snapshot(target_id="202")
            assert restricted_snap["ok"] is True
            assert restricted_snap["transport"] == "cdp"
            assert len(cdp_connect_calls) >= 1

            # 3. Once disconnected, all 5 read-only methods fall back cleanly to CDP
            await ext_client.disconnect()
            assert ext_bridge.is_connected is False

            fb_targets = await cdp_bridge.list_targets()
            assert len(fb_targets) >= 1
            assert cdp_bridge.last_transport == "cdp"

            fb_tabs = await cdp_bridge.list_tabs()
            assert fb_tabs["ok"] is True
            assert fb_tabs["transport"] == "cdp"

            fb_state = await cdp_bridge.cdp_get_active_page_state()
            assert fb_state["ok"] is True
            assert fb_state["transport"] == "cdp"

            fb_snap = await cdp_bridge.cdp_snapshot()
            assert fb_snap["ok"] is True
            assert fb_snap["transport"] == "cdp"

            fb_text = await cdp_bridge.read_page_text()
            assert fb_text["ok"] is True
            assert fb_text["transport"] == "cdp"
        finally:
            await ext_client.disconnect()
            await cdp_bridge.aclose()


@pytest.mark.asyncio
async def test_ui_batch_propagates_browser_transport_on_steps_and_after_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ui_batch and daemon._handle_os_ui_batch preserve transport on steps and top-level dict."""
    import importlib.util

    from clea.core.protocol import OsUiBatchParams

    monkeypatch.setattr(windows_os_mod, "_enumerate_windows_ctypes", lambda *_a, **_kw: [])

    ext_test_path = Path(__file__).resolve().parent / "test_extension_bridge.py"
    spec = importlib.util.spec_from_file_location("_ext_batch_helpers", ext_test_path)
    assert spec is not None and spec.loader is not None
    ext_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ext_mod)
    FakeMV3ExtensionClient = ext_mod.FakeMV3ExtensionClient

    ext_client = FakeMV3ExtensionClient(browser="chrome")
    ext_client.tabs = {
        202: {
            "id": 202,
            "windowId": 20,
            "windowType": "normal",
            "windowState": "normal",
            "title": "Hacker News",
            "url": "https://news.ycombinator.com/",
            "active": True,
            "focused": True,
            "audible": False,
            "isPwa": False,
            "history": [{"url": "https://news.ycombinator.com/", "title": "Hacker News"}],
            "history_idx": 0,
            "elements": [
                {
                    "ref": "b1",
                    "role": "link",
                    "tag": "a",
                    "name": "new",
                    "href": "https://news.ycombinator.com/newest",
                    "nav_url": "https://news.ycombinator.com/newest",
                    "nav_title": "New Links | Hacker News",
                }
            ],
            "text": "HN Front Page",
        }
    }

    cdp_connect_attempts: list[str] = []

    async def _forbid_cdp(url: str, **_kw: Any) -> Any:
        cdp_connect_attempts.append(url)
        raise AssertionError(f"CDP must not attach when MV3 extension is connected: {url}")

    token_file = tmp_path / "ext_batch.token"
    async with ExtensionBridge(host="127.0.0.1", port=0, token_file=token_file) as ext_bridge:
        await ext_client.connect(ext_bridge.bound_port, ext_bridge.token)
        cdp_bridge = CDPBridge(
            ws_connector=_forbid_cdp,
            env={},
            extension_bridge=ext_bridge,
        )
        set_default_extension_bridge(ext_bridge)
        set_default_cdp_bridge(cdp_bridge)
        try:
            # Prime snapshot so b1 exists in extension ref cache
            snap = await cdp_bridge.cdp_snapshot(target_id="202")
            assert snap["ok"] is True
            assert snap["transport"] == "mv3_extension"
            windows_os_mod._record_cdp_snapshot_state(snap)

            def _browser_snap(**_kw: Any) -> dict[str, Any]:
                return cdp_bridge.snapshot_sync(target_id="202")

            # 1. Direct ui_batch with b# step preserves transport on step_results[0] and top-level
            direct_res = await asyncio.to_thread(
                windows_os_mod.ui_batch,
                [{"op": "act", "ref": "b1", "action": "click"}],
                ui_snapshot_fn=_browser_snap,
                gui_action_fn=lambda **_kw: {"ok": True, "status": "completed"},
                window_title_fn=lambda: "Hacker News",
                cdp_bridge=cdp_bridge,
            )
            assert direct_res["ok"] is True
            assert direct_res["transport"] == "mv3_extension"
            assert direct_res["step_results"][0]["transport"] == "mv3_extension"
            assert cdp_connect_attempts == []

            # 2. Direct ui_batch with wait + browser after_snapshot preserves top-level transport
            wait_res = await asyncio.to_thread(
                windows_os_mod.ui_batch,
                [{"op": "wait", "seconds": 0.0}],
                ui_snapshot_fn=_browser_snap,
                gui_action_fn=lambda **_kw: {"ok": True, "status": "completed"},
                window_title_fn=lambda: "Hacker News",
                cdp_bridge=cdp_bridge,
            )
            assert wait_res["ok"] is True
            assert wait_res["transport"] == "mv3_extension"
            assert wait_res["snapshot"]["transport"] == "mv3_extension"

            # 3. Direct ui_batch error on browser b# step preserves transport on error & top-level
            orig_ui_act = windows_os_mod.ui_act

            def _failing_cdp_act(*_a: Any, **_kw: Any) -> dict[str, Any]:
                return {
                    "ok": False,
                    "transport": "cdp",
                    "status": "cdp_error",
                    "error": "stale node",
                }

            monkeypatch.setattr(windows_os_mod, "ui_act", _failing_cdp_act)
            try:
                err_batch = await asyncio.to_thread(
                    windows_os_mod.ui_batch,
                    [{"op": "act", "ref": "b1", "action": "click"}],
                    ui_snapshot_fn=lambda **_kw: {
                        "ok": True,
                        "window_title": "Test",
                        "elements": [],
                    },
                    gui_action_fn=lambda **_kw: {"ok": True, "status": "completed"},
                    window_title_fn=lambda: "Test",
                    cdp_bridge=cdp_bridge,
                )
            finally:
                monkeypatch.setattr(windows_os_mod, "ui_act", orig_ui_act)
            assert err_batch["status"] == "partial_error"
            assert err_batch["step_results"][0]["status"] == "error"
            assert err_batch["step_results"][0]["transport"] == "cdp"
            assert err_batch["transport"] == "cdp"

            # 4. Daemon _handle_os_ui_batch surfaces "transport": "mv3_extension" in RPC response
            #    (and audit log) when executing browser b# steps
            snap2 = await cdp_bridge.cdp_snapshot(target_id="202")
            windows_os_mod._record_cdp_snapshot_state(snap2)

            audit_path = tmp_path / "logs" / "audit_batch.jsonl"
            reg = ToolRegistry(audit_logger=AuditLogger(audit_path))
            agent = AgentLoop(provider=_DummyProvider(), registry=reg, memory=MemoryStore(tmp_path))
            daemon = CleaDaemon(agent=agent, extension_bridge=ext_bridge)
            ws = _FakeWs()
            conn = _Connection(ws=ws)  # type: ignore[arg-type]

            import clea.core.daemon as daemon_mod

            orig_batch = daemon_mod.ui_batch

            def _stub_batch(
                steps: list[dict[str, Any]],
                stop_on_error: bool = True,
                stop_on_window_change: bool = True,
                **kw: Any,
            ) -> dict[str, Any]:
                kw.pop("focus_backend", None)
                return orig_batch(
                    steps,
                    stop_on_error,
                    stop_on_window_change,
                    ui_snapshot_fn=_browser_snap,
                    gui_action_fn=lambda **_gkw: {"ok": True, "status": "completed"},
                    window_title_fn=lambda: "Hacker News",
                    cdp_bridge=cdp_bridge,
                    cancel_event=kw.get("cancel_event"),
                )

            monkeypatch.setattr(daemon_mod, "ui_batch", _stub_batch)
            await daemon._handle_os_ui_batch(
                conn,
                OsUiBatchRequest(
                    id="rpc-batch-ext",
                    params=OsUiBatchParams(steps=[{"op": "act", "ref": "b1", "action": "click"}]),
                ),
            )
            batch_resp = [
                f
                for f in ws.parsed_frames()
                if isinstance(f, ResponseFrame) and f.id == "rpc-batch-ext"
            ][-1]
            assert batch_resp.ok is True
            assert batch_resp.result["transport"] == "mv3_extension"
            assert batch_resp.result["step_results"][0]["transport"] == "mv3_extension"
            assert cdp_connect_attempts == []
        finally:
            set_default_extension_bridge(None)
            set_default_cdp_bridge(None)
            await ext_client.disconnect()
            await cdp_bridge.aclose()


# ===========================================================================
# Review-Pass Regression Tests (Edge Cases in Bugs 1, 2, 3, and 4)
# ===========================================================================


@pytest.mark.asyncio
async def test_agent_read_only_locate_or_wait_does_not_clear_unrecovered_mutating_failure(
    tmp_path: Path,
) -> None:
    """Read-only locate_visual_target(action='locate') and gui_action(action='wait') must NOT
    clear an earlier unrecovered mutating UI failure in AgentLoop."""
    from clea.core.agent import _is_mutating_tool
    from clea.core.sessions import Session

    assert _is_mutating_tool("locate_visual_target", {"action": "locate"}) is False
    assert _is_mutating_tool("locate_visual_target", {}) is False
    assert _is_mutating_tool("locate_visual_target", {"action": "click"}) is True
    assert _is_mutating_tool("gui_action", {"action": "wait"}) is False
    assert _is_mutating_tool("gui_action", {"action": "type", "text": "hi"}) is True

    reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    reg.register(
        name="gui_action",
        description="gui_action",
        input_schema={"type": "object", "properties": {}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: (
            {"ok": True, "status": "completed", "action": "wait"}
            if kw.get("action") == "wait"
            else {"ok": False, "status": "error", "error": "click failed"}
        ),
    )
    reg.register(
        name="locate_visual_target",
        description="locate_visual_target",
        input_schema={"type": "object", "properties": {}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **_kw: {
            "ok": True,
            "found": True,
            "status": "located",
            "ref": "v1",
            "action": "locate",
        },
    )

    provider = _DummyProvider(
        turns=[
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c1",
                        name="gui_action",
                        arguments={"action": "click_at", "x": 10, "y": 10},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c2",
                        name="locate_visual_target",
                        arguments={"target_description": "Shuffle", "action": "locate"},
                    ),
                ),
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c3",
                        name="gui_action",
                        arguments={"action": "wait", "seconds": 0.2},
                    ),
                ),
                StreamChunk(type="done"),
            ],
            [
                StreamChunk(type="text_delta", text="All done, clicked it!"),
                StreamChunk(type="done"),
            ],
        ]
    )

    loop = AgentLoop(provider=provider, registry=reg, memory=MemoryStore(tmp_path))
    reply = await loop.run_turn(session=Session(), user_text="Click Shuffle")
    # Must NOT accept the false success claim because no mutating action recovered the click failure
    assert "All done" not in reply
    assert "gui_action" in reply


@pytest.mark.asyncio
async def test_voice_gui_action_type_attaches_expected_hwnd_focus_guard(tmp_path: Path) -> None:
    """VoiceRunner attaches expected_hwnd for desktop gui_action(action='type') without ref."""
    captured_reqs: list[Any] = []

    class _FakeVoiceBackend:
        def __init__(self) -> None:
            self.responses: list[Any] = []

        async def send_tool_responses(self, responses: Any) -> None:
            self.responses.extend(responses)

    runner = VoiceRunner(data_dir=tmp_path)
    runner._active_target_hwnd = 77777

    async def _fake_rpc(req: Any, *, timeout: float = 10.0) -> dict[str, Any]:
        captured_reqs.append(req)
        return {"ok": True, "status": "completed", "action": "type_text", "goal_verified": True}

    runner._rpc = _fake_rpc  # type: ignore[method-assign]
    backend = _FakeVoiceBackend()

    await runner._handle_tool_call(
        ToolCallEvent(
            call_id="v-type-1",
            name="gui_action",
            arguments={"action": "type", "text": "Batch 1 verified"},
        ),
        backend,  # type: ignore[arg-type]
    )

    gui_reqs = [r for r in captured_reqs if isinstance(r, OsGuiActionRequest)]
    assert len(gui_reqs) == 1
    assert gui_reqs[0].params.action == "type"
    assert gui_reqs[0].params.text == "Batch 1 verified"
    assert gui_reqs[0].params.expected_hwnd == 77777


@pytest.mark.asyncio
async def test_ui_snapshot_default_app_none_and_capture_desktop_state_avoid_stale_chrome_title_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default ui_snapshot()/inspect_ui_elements() (app_name=None), registered inspect_ui_elements
    tool handler, and capture_desktop_state() must not match 'New Tab - Google Chrome' over the
    active non-blank / recently navigated MV3 tab, and must perform zero CDP connects."""
    import importlib.util

    from clea.tools.action_harness import capture_desktop_state
    from clea.tools.windows_os import (
        EnumeratedWindow,
        register_windows_os_tools,
        ui_snapshot,
    )

    ext_test_path = Path(__file__).resolve().parent / "test_extension_bridge.py"
    spec = importlib.util.spec_from_file_location("_ext_bridge_helpers_rev2", ext_test_path)
    assert spec is not None and spec.loader is not None
    ext_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ext_mod)

    ext_client = ext_mod.FakeMV3ExtensionClient(browser="chrome")
    ext_client.tabs = {
        101: {
            "id": 101,
            "windowId": 10,
            "windowType": "normal",
            "windowState": "normal",
            "title": "New Tab",
            "url": "chrome://newtab/",
            "active": True,
            "focused": True,
            "audible": False,
            "isPwa": False,
            "elements": [],
            "text": "",
        },
        102: {
            "id": 102,
            "windowId": 11,
            "windowType": "normal",
            "windowState": "normal",
            "title": "New Links | Hacker News",
            "url": "https://news.ycombinator.com/newest",
            "active": True,
            "focused": False,
            "audible": False,
            "isPwa": False,
            "elements": [
                {"ref": "b1", "role": "link", "tag": "a", "name": "Ask HN", "enabled": True}
            ],
            "text": "Ask HN on newest",
        },
    }

    cdp_connects: list[str] = []

    async def _forbid_cdp(url: str, **_kw: Any) -> Any:
        cdp_connects.append(url)
        raise AssertionError("Live CDP must never be probed while MV3 extension is connected")

    async with ExtensionBridge(
        host="127.0.0.1", port=0, token_file=tmp_path / "ext_rev2.token"
    ) as ext_bridge:
        await ext_client.connect(ext_bridge.bound_port, ext_bridge.token)
        assert ext_bridge.is_connected
        ext_bridge._last_tab_id = 102

        cdp_bridge = CDPBridge(
            ws_url="ws://127.0.0.1:19999/devtools/browser/fake",
            ws_connector=_forbid_cdp,
            extension_bridge=ext_bridge,
        )
        try:
            # Fake Win32 foreground window showing "New Tab - Google Chrome"
            monkeypatch.setattr(
                windows_os_mod,
                "_resolve_target_hwnd_optional",
                lambda *_a, **_kw: 5555,
            )
            monkeypatch.setattr(
                windows_os_mod,
                "_resolve_target_process_info",
                lambda **_kw: ("chrome.exe", "New Tab - Google Chrome", False),
            )
            monkeypatch.setattr(
                windows_os_mod,
                "_enumerate_windows_ctypes",
                lambda *_a, **_kw: [
                    EnumeratedWindow(
                        hwnd=5555,
                        title="New Tab - Google Chrome",
                        pid=1234,
                        process_name="chrome.exe",
                    )
                ],
            )

            # 1. Default ui_snapshot() with app_name=None picks Tab 102 via MV3, never New Tab/CDP
            snap_default = await asyncio.to_thread(ui_snapshot, None, cdp_bridge=cdp_bridge)
            assert snap_default["ok"] is True
            assert snap_default["transport"] == "mv3_extension"
            assert snap_default["url"] == "https://news.ycombinator.com/newest"

            # 2. Registered inspect_ui_elements tool forwards injected cdp_bridge and picks Tab 102
            reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit_insp.jsonl"))
            register_windows_os_tools(reg, cdp_bridge=cdp_bridge)
            insp_res = await reg.execute("inspect_ui_elements", {})
            assert insp_res["ok"] is True
            assert insp_res["transport"] == "mv3_extension"
            assert insp_res["window_title"] == "New Links | Hacker News"

            # 3. capture_desktop_state() on regular Chrome window avoids New Tab title hijack
            class _FakeFocusBackend:
                def get_foreground_context(self) -> Any:
                    return SimpleNamespace(
                        hwnd=5555,
                        title="New Tab - Google Chrome",
                        process_name="chrome.exe",
                    )

            desk = await asyncio.to_thread(
                capture_desktop_state,
                focus_backend=_FakeFocusBackend(),
                cdp_bridge=cdp_bridge,
                include_media=False,
            )
            assert desk["url"] == "https://news.ycombinator.com/newest"
            assert desk["page_title"] == "New Links | Hacker News"
            assert cdp_connects == []
        finally:
            await ext_client.disconnect()
            await cdp_bridge.aclose()


@pytest.mark.asyncio
async def test_visual_grounding_async_custom_backend_and_late_worker_error() -> None:
    """locate_visual_target_async supports locate_async backends without timeout_s, and
    _run_sync_callable_async handles late worker exceptions after timeout cleanly."""
    from clea.tools.visual_grounding import (
        _run_sync_callable_async,
        locate_visual_target_async,
    )

    class _CustomAsyncBackend:
        async def locate_async(
            self,
            *,
            png_bytes: bytes,
            target_description: str,
            window_title: str = "",
            som_legend: str = "",
            model: str | None = None,
        ) -> VisualGroundResult:
            assert png_bytes
            return VisualGroundResult(
                found=True,
                matched_label=target_description,
                box_2d=[100, 200, 150, 260],
                confidence=0.92,
                reason="ok",
            )

        def locate(self, **_kw: Any) -> VisualGroundResult:
            raise AssertionError("Should use locate_async")

    res, _ = await locate_visual_target_async(
        "Shuffle icon",
        action="locate",
        grounder_backend=_CustomAsyncBackend(),
        vision_backend=_FakeVisionBackend(),
        timeout_s=2.0,
    )
    assert res["ok"] is True
    assert res["found"] is True
    assert res["ref"].startswith("v")

    # Late exception raised on daemon thread after timeout must not leak unretrieved future error
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _l, ctx: loop_errors.append(ctx))
    try:
        release = threading.Event()

        def _late_fail() -> None:
            release.wait(timeout=1.0)
            raise RuntimeError("late boom after timeout")

        with pytest.raises(TimeoutError):
            await _run_sync_callable_async(_late_fail, timeout_s=0.06)

        release.set()
        await asyncio.sleep(0.1)
    finally:
        loop.set_exception_handler(prev_handler)
    assert loop_errors == []


def test_ui_batch_propagates_transport_on_early_abort_and_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ui_batch preserves top-level 'transport' when a later step aborts or cancels."""
    from clea.tools.windows_os import ActionCancelledError

    calls = {"n": 0}

    def _fake_ui_act(ref: str, action: str, value: Any = None, **_kw: Any) -> dict[str, Any]:
        calls["n"] += 1
        return {
            "ok": True,
            "status": "completed",
            "ref": ref,
            "action": action,
            "transport": "mv3_extension",
        }

    monkeypatch.setattr(windows_os_mod, "ui_act", _fake_ui_act)

    # 1. Step 0 uses mv3_extension, step 1 returns aborted_precondition
    abort_out = windows_os_mod.ui_batch(
        [
            {"op": "act", "ref": "b1", "action": "click"},
            {"op": "press_keys", "keys": ["enter"]},
        ],
        stop_on_window_change=False,
        ui_snapshot_fn=lambda **_kw: {"ok": True, "window_title": "Chrome", "elements": []},
        gui_action_fn=lambda **_kw: {
            "ok": False,
            "status": "aborted_precondition",
            "reason": "focus_lost",
        },
        window_title_fn=lambda: "Chrome",
    )
    assert abort_out["status"] == "aborted_precondition"
    assert abort_out["transport"] == "mv3_extension"

    # 2. Step 0 uses mv3_extension, step 1 raises ActionCancelledError
    def _cancel_runner(**_kw: Any) -> dict[str, Any]:
        raise ActionCancelledError("user_cancelled")

    cancel_out = windows_os_mod.ui_batch(
        [
            {"op": "act", "ref": "b1", "action": "click"},
            {"op": "press_keys", "keys": ["enter"]},
        ],
        stop_on_window_change=False,
        ui_snapshot_fn=lambda **_kw: {"ok": True, "window_title": "Chrome", "elements": []},
        gui_action_fn=_cancel_runner,
        window_title_fn=lambda: "Chrome",
    )
    assert cancel_out["status"] == "cancelled"
    assert cancel_out["transport"] == "mv3_extension"
