"""Deterministic mocked unit tests for clea.tools.visual_grounding."""

from __future__ import annotations

import io
import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import clea.tools.visual_grounding as vg_mod
import clea.tools.windows_os as windows_os_mod
from clea.providers.gemini import DEFAULT_GEMINI_MODEL
from clea.tools.vision import WindowCapture, WindowInfo
from clea.tools.visual_grounding import (
    MAX_SOM_ELEMENTS,
    GeminiVisionGrounderBackend,
    VisionGrounderBackend,
    VisualGroundResult,
    get_default_vision_grounder_backend,
    locate_visual_target,
    render_som_overlay,
    resolve_vision_ground_model,
    set_default_vision_grounder_backend,
    validate_and_map_box_2d,
)


def _make_png(
    width: int = 400, height: int = 300, color: tuple[int, int, int] = (24, 32, 48)
) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeVisionBackend:
    """Hermetic ScreenVisionBackend double returning deterministic DWM-cropped PNGs."""

    def __init__(
        self,
        *,
        fg_window: WindowInfo | None = None,
        named_windows: dict[str, WindowInfo] | None = None,
        minimized_hwnds: set[int] | None = None,
        width: int = 800,
        height: int = 600,
        capture_bounds: tuple[int, int, int, int] | None = (100, 50, 1700, 1250),
    ) -> None:
        self.fg_window = fg_window
        self.named_windows = named_windows or {}
        self.minimized_hwnds = minimized_hwnds or set()
        self.width = width
        self.height = height
        self.capture_bounds = capture_bounds
        self.capture_calls: list[int] = []

    def get_foreground_window(self) -> WindowInfo | None:
        return self.fg_window

    def find_window(self, query: str) -> WindowInfo | None:
        return self.named_windows.get(query.lower())

    def is_minimized(self, hwnd: int) -> bool:
        return hwnd in self.minimized_hwnds

    def capture_window_png(self, hwnd: int) -> WindowCapture:
        self.capture_calls.append(hwnd)
        title = self.fg_window.title if self.fg_window and self.fg_window.hwnd == hwnd else "Window"
        return WindowCapture(
            png_bytes=_make_png(self.width, self.height),
            width=self.width,
            height=self.height,
            window_title=title,
            process_name="app.exe",
            capture_bounds=self.capture_bounds,
        )


class _FakeGrounderBackend:
    """Hermetic VisionGrounderBackend double capturing inputs and returning canned results."""

    def __init__(self, result: dict[str, Any] | VisualGroundResult) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    def locate(
        self,
        *,
        png_bytes: bytes,
        target_description: str,
        window_title: str = "",
        som_legend: str = "",
        model: str | None = None,
    ) -> dict[str, Any] | VisualGroundResult:
        self.calls.append(
            {
                "png_bytes": png_bytes,
                "target_description": target_description,
                "window_title": window_title,
                "som_legend": som_legend,
                "model": model,
            }
        )
        return self.result


def test_resolve_vision_ground_model_default_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLEA_VISION_GROUND_MODEL", raising=False)
    assert resolve_vision_ground_model() == DEFAULT_GEMINI_MODEL
    assert resolve_vision_ground_model("   ") == DEFAULT_GEMINI_MODEL

    monkeypatch.setenv("CLEA_VISION_GROUND_MODEL", "gemini-2.5-flash")
    assert resolve_vision_ground_model() == "gemini-2.5-flash"
    assert resolve_vision_ground_model("custom-grounder") == "custom-grounder"


def test_default_vision_grounder_backend_accessor_and_setter() -> None:
    prev = get_default_vision_grounder_backend()
    try:
        assert isinstance(prev, GeminiVisionGrounderBackend)
        assert isinstance(prev, VisionGrounderBackend)

        fake = _FakeGrounderBackend({"found": False})
        set_default_vision_grounder_backend(fake)
        assert get_default_vision_grounder_backend() is fake

        set_default_vision_grounder_backend(None)
        reset = get_default_vision_grounder_backend()
        assert isinstance(reset, GeminiVisionGrounderBackend)
    finally:
        set_default_vision_grounder_backend(None)


def test_gemini_vision_grounder_backend_uses_thinking_budget_zero_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("CLEA_VISION_GROUND_MODEL", raising=False)

    created_keys: list[str] = []
    generate_calls: list[dict[str, Any]] = []

    class _FakeModels:
        def generate_content(self, *, model: str, contents: list[Any], config: Any) -> Any:
            generate_calls.append({"model": model, "contents": contents, "config": config})
            if len(generate_calls) == 1 and getattr(config, "thinking_config", None) is not None:
                raise ValueError("thinking_budget is not supported on custom-model")
            return SimpleNamespace(
                parsed=VisualGroundResult(
                    found=True,
                    matched_label="Play button",
                    box_2d=[880, 480, 940, 520],
                    confidence=0.92,
                    reason="Centered green play icon",
                ),
                text=None,
            )

    class _FakeClient:
        def __init__(self, *, api_key: str) -> None:
            created_keys.append(api_key)
            self.models = _FakeModels()

    monkeypatch.setenv("GEMINI_API_KEY", "test-secret-key")
    monkeypatch.setattr(vg_mod.genai, "Client", _FakeClient)

    backend = GeminiVisionGrounderBackend()
    res = backend.locate(
        png_bytes=_make_png(120, 80),
        target_description="Play button",
        window_title="Music App",
        som_legend="e1 [button] 'Home' @(50,50)",
        model="custom-model",
    )

    assert created_keys == ["test-secret-key"]
    assert len(generate_calls) == 2
    first_cfg = generate_calls[0]["config"]
    second_cfg = generate_calls[1]["config"]
    assert first_cfg.thinking_config is not None
    assert first_cfg.thinking_config.thinking_budget == 0
    assert first_cfg.response_mime_type == "application/json"
    assert first_cfg.response_schema is VisualGroundResult
    assert second_cfg.thinking_config is None
    assert generate_calls[1]["model"] == "custom-model"
    assert len(generate_calls[1]["contents"]) == 2
    assert res.found is True
    assert res.box_2d == [880, 480, 940, 520]
    assert res.confidence == pytest.approx(0.92)


def test_gemini_vision_grounder_backend_parses_fenced_json_text() -> None:
    class _FakeModels:
        def generate_content(self, *, model: str, contents: list[Any], config: Any) -> Any:
            payload = {
                "found": True,
                "matched_label": "Settings gear",
                "box_2d": [10, 920, 60, 970],
                "confidence": 0.85,
                "reason": "Top-right icon",
            }
            return SimpleNamespace(parsed=None, text=f"```json\n{json.dumps(payload)}\n```")

    fake_client = SimpleNamespace(models=_FakeModels())
    backend = GeminiVisionGrounderBackend(client=fake_client)
    res = backend.locate(png_bytes=_make_png(100, 100), target_description="Settings gear")
    assert res.found is True
    assert res.matched_label == "Settings gear"
    assert res.box_2d == [10, 920, 60, 970]


def test_gemini_vision_grounder_backend_requires_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    backend = GeminiVisionGrounderBackend()
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        backend.locate(png_bytes=_make_png(64, 64), target_description="Search")


def test_render_som_overlay_ticks_tags_and_cap_40() -> None:
    raw_png = _make_png(500, 400)
    elements: list[dict[str, Any]] = []
    # Add 45 elements: 20 UIA e#, 25 OCR o# -> should cap at 40
    for idx in range(1, 21):
        elements.append(
            {
                "ref": f"e{idx}",
                "role": "button",
                "name": f"Btn {idx}",
                "bounds": {"x": 100 + idx * 10, "y": 50 + idx * 5, "width": 40, "height": 20},
            }
        )
    for idx in range(1, 26):
        elements.append(
            {
                "ref": f"o{idx}",
                "role": "ocr_text",
                "text": f"Word {idx}",
                "bbox": [120 + idx * 8, 220, 160 + idx * 8, 240],
            }
        )
    # Out-of-bounds element should be skipped and not consume cap
    elements.insert(
        0,
        {
            "ref": "e999",
            "role": "button",
            "name": "Offscreen",
            "bounds": {"x": 5000, "y": 5000, "width": 40, "height": 20},
        },
    )

    out_png, legend = render_som_overlay(
        raw_png,
        elements=elements,
        capture_bounds=(100, 50, 1100, 850),
    )

    assert out_png != raw_png
    with Image.open(io.BytesIO(out_png)) as annotated:
        assert annotated.size == (500, 400)
    lines = [line for line in legend.splitlines() if line.strip()]
    assert len(lines) == MAX_SOM_ELEMENTS
    assert "e999" not in legend
    assert "e1 [button] 'Btn 1'" in legend
    assert "o20 [ocr_text] 'Word 20'" in legend
    assert "o21" not in legend


def test_validate_and_map_box_2d_exact_mapping_and_validation() -> None:
    norm, phys_bbox, px, py = validate_and_map_box_2d(
        [250, 500, 750, 1000],
        (-1920, 100, -320, 1100),  # 1600x1000 window on left monitor
    )
    assert norm == [250, 500, 750, 1000]
    # Center x = 750/1000 * 1600 = 1200 -> -1920 + 1200 = -720
    # Center y = 500/1000 * 1000 = 500  -> 100 + 500 = 600
    assert px == -720
    assert py == 600
    assert phys_bbox == (-1120, 350, -320, 850)

    # Edge box [999, 999, 1000, 1000] clamps center inside [left, right-1] x [top, bottom-1]
    _, _, edge_x, edge_y = validate_and_map_box_2d([999, 999, 1000, 1000], (0, 0, 1000, 1000))
    assert 0 <= edge_x < 1000
    assert 0 <= edge_y < 1000

    for bad_box in (
        None,
        [1, 2, 3],
        [1, 2, 3, 4, 5],
        [True, 0, 100, 100],
        [float("nan"), 0, 100, 100],
        [-1, 0, 100, 100],
        [0, 0, 1001, 100],
        [500, 100, 500, 200],  # ymin == ymax
        [100, 400, 200, 300],  # xmin > xmax
    ):
        with pytest.raises(ValueError):
            validate_and_map_box_2d(bad_box, (0, 0, 1000, 1000))


def test_locate_visual_target_locate_registers_ref_and_omits_binary_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = WindowInfo(
        hwnd=4242,
        title="Canvas Studio",
        process_name="canvas.exe",
        bounds=(100, 50, 1700, 1250),
    )
    # Use oversized image (2000x1000) to confirm <= 1568px cap before grounding
    vision = _FakeVisionBackend(
        fg_window=win, width=2000, height=1000, capture_bounds=(100, 50, 1700, 1250)
    )
    grounder = _FakeGrounderBackend(
        {
            "found": True,
            "matched_label": "Export icon",
            "box_2d": [100, 200, 300, 400],
            "confidence": 0.88,
            "reason": "Top toolbar export glyph",
        }
    )

    monkeypatch.setattr(
        windows_os_mod,
        "get_fresh_refs_for_hwnd",
        lambda hwnd: [
            {
                "ref": "e1",
                "role": "button",
                "name": "Save",
                "bounds": {"x": 140, "y": 70, "width": 80, "height": 30},
            }
        ],
        raising=False,
    )
    registered: list[dict[str, Any]] = []

    def _fake_register_ref(**kwargs: Any) -> str:
        registered.append(kwargs)
        return "v1"

    monkeypatch.setattr(
        windows_os_mod,
        "register_visual_target_ref",
        _fake_register_ref,
        raising=False,
    )

    res = locate_visual_target(
        "Export icon",
        action="locate",
        include_som_overlay=True,
        grounder_backend=grounder,
        vision_backend=vision,
    )

    assert vision.capture_calls == [4242]
    assert len(grounder.calls) == 1
    with Image.open(io.BytesIO(grounder.calls[0]["png_bytes"])) as sent_img:
        assert max(sent_img.size) <= 1568
    assert "e1 [button] 'Save'" in grounder.calls[0]["som_legend"]

    assert len(registered) == 1
    assert registered[0]["hwnd"] == 4242
    # Center: xmin=200, xmax=400 -> 300/1000 * 1600 = 480 -> 100 + 480 = 580
    # Center: ymin=100, ymax=300 -> 200/1000 * 1200 = 240 -> 50 + 240 = 290
    assert registered[0]["cx"] == 580
    assert registered[0]["cy"] == 290

    assert res["ok"] is True
    assert res["found"] is True
    assert res["status"] == "located"
    assert res["ref"] == "v1"
    assert res["physical_x"] == 580
    assert res["physical_y"] == 290
    assert res["goal_verified"] is True
    for forbidden_key in ("attachment", "image_base64", "png_bytes"):
        assert forbidden_key not in res
    serialized = json.dumps(res)
    assert "iVBOR" not in serialized


def test_locate_visual_target_rejects_not_found_and_low_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = WindowInfo(hwnd=77, title="Player", process_name="player.exe", bounds=(0, 0, 1000, 800))
    vision = _FakeVisionBackend(
        fg_window=win, width=500, height=400, capture_bounds=(0, 0, 1000, 800)
    )
    monkeypatch.setattr(windows_os_mod, "get_fresh_refs_for_hwnd", lambda _hwnd: [], raising=False)
    monkeypatch.setattr(
        windows_os_mod,
        "register_visual_target_ref",
        lambda **_kw: pytest.fail("Should not register ref on failure"),
        raising=False,
    )

    not_found_grounder = _FakeGrounderBackend(
        VisualGroundResult(found=False, confidence=0.1, reason="Not visible")
    )
    res_nf = locate_visual_target(
        "Missing button",
        action="click",
        include_som_overlay=False,
        grounder_backend=not_found_grounder,
        vision_backend=vision,
    )
    assert res_nf["ok"] is False
    assert res_nf["found"] is False
    assert res_nf["status"] == "not_found"
    assert res_nf["goal_verified"] is False
    assert not_found_grounder.calls[0]["som_legend"] == ""

    low_conf_grounder = _FakeGrounderBackend(
        VisualGroundResult(
            found=True,
            matched_label="Maybe icon",
            box_2d=[100, 100, 200, 200],
            confidence=0.22,
            reason="Uncertain match",
        )
    )
    res_lc = locate_visual_target(
        "Uncertain icon",
        action="click",
        grounder_backend=low_conf_grounder,
        vision_backend=vision,
        min_confidence=0.35,
    )
    assert res_lc["ok"] is False
    assert res_lc["found"] is False
    assert res_lc["status"] == "low_confidence"
    assert res_lc["goal_verified"] is False


def test_locate_visual_target_click_delegates_to_ui_act_with_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = WindowInfo(
        hwnd=9001,
        title="App Window",
        process_name="app.exe",
        bounds=(0, 0, 1200, 800),
    )
    vision = _FakeVisionBackend(
        named_windows={"app": win},
        width=600,
        height=400,
        capture_bounds=(0, 0, 1200, 800),
    )
    grounder = _FakeGrounderBackend(
        VisualGroundResult(
            found=True,
            matched_label="Play",
            box_2d=[500, 500, 600, 600],
            confidence=0.95,
            reason="Exact match",
        )
    )

    monkeypatch.setattr(windows_os_mod, "get_fresh_refs_for_hwnd", lambda _hwnd: [], raising=False)
    monkeypatch.setattr(
        windows_os_mod,
        "register_visual_target_ref",
        lambda **_kw: "v3",
        raising=False,
    )

    ui_act_calls: list[dict[str, Any]] = []

    def _fake_ui_act(**kwargs: Any) -> dict[str, Any]:
        ui_act_calls.append(kwargs)
        return {
            "ok": True,
            "status": "completed",
            "method": "win32_double_click",
            "view_changed": True,
            "visual_delta": 0.14,
            "goal_verified": True,
            "verification_scope": "in_app_view",
        }

    monkeypatch.setattr(windows_os_mod, "ui_act", _fake_ui_act)

    sentinel_focus = object()
    sentinel_u32 = object()
    sentinel_fp = object()
    sentinel_bounds = object()
    sentinel_sleep = object()
    cancel_ev = threading.Event()

    res = locate_visual_target(
        "Play button",
        app_name="app",
        action="double_click",
        grounder_backend=grounder,
        vision_backend=vision,
        focus_backend=sentinel_focus,
        user32=sentinel_u32,
        view_fingerprint_fn=sentinel_fp,
        window_bounds_fn=sentinel_bounds,
        cancel_event=cancel_ev,
        sleep_fn=sentinel_sleep,
    )

    assert len(ui_act_calls) == 1
    call_kw = ui_act_calls[0]
    assert call_kw["ref"] == "v3"
    assert call_kw["action"] == "double_click"
    assert call_kw["focus_backend"] is sentinel_focus
    assert call_kw["user32"] is sentinel_u32
    assert call_kw["view_fingerprint_fn"] is sentinel_fp
    assert call_kw["window_bounds_fn"] is sentinel_bounds
    assert call_kw["cancel_event"] is cancel_ev
    assert call_kw["sleep_fn"] is sentinel_sleep

    assert res["ok"] is True
    assert res["found"] is True
    assert res["status"] == "completed"
    assert res["ref"] == "v3"
    assert res["method"] == "win32_double_click"
    assert res["view_changed"] is True
    assert res["goal_verified"] is True
    assert res["verification_scope"] == "in_app_view"
    for forbidden_key in ("attachment", "image_base64", "png_bytes"):
        assert forbidden_key not in res


def test_locate_visual_target_validates_inputs_and_cancellation() -> None:
    with pytest.raises(ValueError, match="target_description"):
        locate_visual_target("   ")

    with pytest.raises(ValueError, match="Unsupported visual ground action"):
        locate_visual_target("Play", action="hover")  # type: ignore[arg-type]

    cancel_ev = threading.Event()
    cancel_ev.set()
    with pytest.raises(windows_os_mod.ActionCancelledError):
        locate_visual_target("Play", cancel_event=cancel_ev)


# ---------------------------------------------------------------------------
# Integration Tests: Real _UI_REF_STORE, Guarded Click, VoiceRunner, Audit
# ---------------------------------------------------------------------------


def test_locate_visual_target_real_store_v1_and_guarded_click_with_view_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real _UI_REF_STORE registers v1 (preserving e1) and guarded click verifies view_changed."""
    from clea.tools.guards import WindowContext
    from clea.tools.view_fingerprint import WindowViewFingerprint, dhash_to_hex

    windows_os_mod._UI_REF_STORE.clear()
    try:
        win = WindowInfo(
            hwnd=8181,
            title="Canvas Studio",
            process_name="canvas.exe",
            bounds=(100, 50, 1300, 850),
        )
        # Seed real _UI_REF_STORE with e1 for hwnd=8181
        windows_os_mod._UI_REF_STORE.update(
            snapshot_id="snap_existing",
            window_title=win.title,
            hwnd=win.hwnd,
            elements_by_ref={
                "e1": {
                    "ref": "e1",
                    "role": "button",
                    "name": "Save",
                    "bounds": {"x": 140, "y": 80, "width": 60, "height": 28},
                    "center": {"cx": 170, "cy": 94},
                    "x": 170,
                    "y": 94,
                    "hwnd": win.hwnd,
                }
            },
        )

        vision = _FakeVisionBackend(
            fg_window=win,
            width=600,
            height=400,
            capture_bounds=win.bounds,
        )
        grounder = _FakeGrounderBackend(
            VisualGroundResult(
                found=True,
                matched_label="Play icon",
                box_2d=[200, 400, 300, 600],
                confidence=0.94,
                reason="Green play icon",
            )
        )

        # 1. locate registers real v1 and keeps e1 intact
        res_loc = locate_visual_target(
            "Play icon",
            action="locate",
            include_som_overlay=True,
            grounder_backend=grounder,
            vision_backend=vision,
        )
        assert res_loc["ok"] is True
        assert res_loc["ref"] == "v1"
        assert "v1" in windows_os_mod._UI_REF_STORE
        assert "e1" in windows_os_mod._UI_REF_STORE
        assert "e1 [button] 'Save'" in grounder.calls[0]["som_legend"]
        _, _, _, v1_entry = windows_os_mod._UI_REF_STORE.resolve("v1")
        assert v1_entry["role"] == "visual_target"
        assert v1_entry["hwnd"] == win.hwnd
        assert v1_entry["capture_bounds"] == list(win.bounds)

        # 2. action="click" runs through REAL ui_act + PreconditionGuard + WindowViewFingerprint
        class _FakeFocus:
            def get_foreground_hwnd(self) -> int:
                return win.hwnd

            def get_foreground_context(self) -> WindowContext:
                return WindowContext(
                    hwnd=win.hwnd,
                    title=win.title,
                    process_name=win.process_name,
                    pid=8181,
                    bounds=win.bounds,
                    work_area=(0, 0, 1920, 1040),
                    minimized=False,
                )

            def get_window_context(self, hwnd: int) -> WindowContext | None:
                return self.get_foreground_context() if hwnd == win.hwnd else None

            def is_window_valid(self, hwnd: int) -> bool:
                return hwnd == win.hwnd

            def is_minimized(self, _hwnd: int) -> bool:
                return False

            def get_extended_frame_bounds(self, hwnd: int) -> tuple[int, int, int, int] | None:
                return win.bounds if hwnd == win.hwnd else None

            def get_monitor_work_area(self, _hwnd: int) -> tuple[int, int, int, int]:
                return (0, 0, 1920, 1040)

        class _FakeUser32:
            def __init__(self) -> None:
                self.cursor_moves: list[tuple[int, int]] = []
                self.sent_inputs: list[int] = []

            def GetForegroundWindow(self) -> int:
                return win.hwnd

            def IsWindow(self, hwnd: int) -> bool:
                return hwnd == win.hwnd

            def IsWindowVisible(self, hwnd: int) -> bool:
                return hwnd == win.hwnd

            def IsIconic(self, _hwnd: int) -> bool:
                return False

            def GetWindowTextLengthW(self, _hwnd: int) -> int:
                return len(win.title)

            def GetWindowTextW(self, _hwnd: int, buf: Any, max_count: int) -> int:
                buf.value = win.title[: max_count - 1]
                return len(buf.value)

            def SetCursorPos(self, x: int, y: int) -> bool:
                self.cursor_moves.append((x, y))
                return True

            def SendInput(self, count: int, _inputs: Any, _size: int) -> int:
                self.sent_inputs.append(count)
                return count

        u32 = _FakeUser32()
        fps = iter(
            [
                WindowViewFingerprint(
                    hwnd=win.hwnd, dhash_hex=dhash_to_hex(0x1111), heading="Home", source="injected"
                ),
                WindowViewFingerprint(
                    hwnd=win.hwnd,
                    dhash_hex=dhash_to_hex(0xFFFFFFFFFFFFFFFF0000000000000000),
                    heading="Playing",
                    source="injected",
                ),
            ]
        )

        res_click = locate_visual_target(
            "Play icon",
            action="click",
            grounder_backend=grounder,
            vision_backend=vision,
            focus_backend=_FakeFocus(),
            user32=u32,
            view_fingerprint_fn=lambda _h=None: next(fps),
            window_bounds_fn=lambda _h: win.bounds,
            sleep_fn=lambda _s: None,
        )
        assert res_click["ok"] is True
        assert res_click["status"] == "completed"
        assert res_click["ref"] == "v2"
        assert res_click["method"] == "win32_click"
        assert res_click["view_changed"] is True
        assert res_click["goal_verified"] is True
        assert res_click["verification_scope"] == "in_app_view"
        # Center of [200, 400, 300, 600] in (100, 50, 1300, 850):
        # x = 100 + 500/1000 * 1200 = 700; y = 50 + 250/1000 * 800 = 250
        assert u32.cursor_moves == [(700, 250)]
        assert len(u32.sent_inputs) == 1
        for forbidden_key in ("attachment", "image_base64", "png_bytes"):
            assert forbidden_key not in res_click
    finally:
        windows_os_mod._UI_REF_STORE.clear()


@pytest.mark.asyncio
async def test_voice_runner_locate_visual_target_returns_zero_png_bytes(
    tmp_path: Any,
) -> None:
    """VoiceRunner locate_visual_target path uses OsLocateVisualTargetRequest and emits zero PNG."""
    from collections.abc import AsyncIterator
    from unittest.mock import MagicMock

    from clea.core.protocol import OsLocateVisualTargetRequest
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

    class _RecordingBackend(VoiceBackend):
        backend_name = "fake-voice"

        def __init__(self) -> None:
            self.sent_tool_responses: list[VoiceToolResponse] = []
            self.video_frames: list[bytes] = []

        @property
        def model_name(self) -> str:
            return "fake-voice-model"

        async def connect(self, config: VoiceSessionConfig) -> None:
            pass

        async def close(self) -> None:
            pass

        async def send_audio(self, pcm_bytes: bytes) -> None:
            pass

        async def send_video_frame(
            self, image_bytes: bytes, *, mime_type: str = "image/jpeg"
        ) -> None:
            self.video_frames.append(image_bytes)

        async def send_text(self, text: str, *, end_of_turn: bool = True) -> None:
            pass

        async def send_tool_responses(self, responses: list[VoiceToolResponse]) -> None:
            self.sent_tool_responses.extend(responses)

        async def events(self) -> AsyncIterator[VoiceBackendEvent]:
            if False:
                yield TurnCompleteEvent()

    audio = AudioManager()
    wake_model = MagicMock()
    wake_model.predict.return_value = {"x": 0.0}
    runner = VoiceRunner(
        config=VoiceConfig(),
        data_dir=tmp_path,
        audio_manager=audio,
        wake_word_detector=WakeWordDetector(model_instance=wake_model),
        enable_hotkey=False,
    )

    sent_reqs: list[Any] = []

    async def _fake_rpc(req: Any, *, timeout: float = 10.0) -> dict[str, Any]:
        sent_reqs.append(req)
        return {
            "ok": True,
            "found": True,
            "status": "completed",
            "ref": "v1",
            "action": "click",
            "physical_x": 640,
            "physical_y": 360,
            "view_changed": True,
            "goal_verified": True,
            # Defensive test: even if binary fields appeared, VoiceRunner strips them
            "png_bytes": b"\x89PNG\r\n\x1a\n",
            "image_base64": "iVBORw0KGgo=",
            "attachment": {"data": b"raw"},
        }

    runner._rpc = _fake_rpc  # type: ignore[method-assign]
    backend = _RecordingBackend()

    await runner._handle_tool_call(
        ToolCallEvent(
            call_id="vg-voice-1",
            name="locate_visual_target",
            arguments={
                "target_description": "Play button",
                "app_name": "Spotify",
                "action": "click",
            },
        ),
        backend,
    )

    assert len(sent_reqs) == 1
    assert isinstance(sent_reqs[0], OsLocateVisualTargetRequest)
    assert sent_reqs[0].params.target_description == "Play button"
    assert sent_reqs[0].params.app_name == "Spotify"
    assert sent_reqs[0].params.action == "click"

    assert backend.video_frames == []
    assert len(backend.sent_tool_responses) == 1
    tool_resp = backend.sent_tool_responses[0]
    assert tool_resp.is_error is False
    assert tool_resp.media_parts == []
    assert tool_resp.response["ref"] == "v1"
    assert tool_resp.response["goal_verified"] is True
    for forbidden in ("attachment", "image_base64", "png_bytes", "bgra_bytes"):
        assert forbidden not in tool_resp.response
    assert "iVBOR" not in json.dumps(tool_resp.response)


@pytest.mark.asyncio
async def test_daemon_audit_jsonl_logs_locate_visual_target_and_ui_snapshot_ocr(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """audit.jsonl records os_locate_visual_target fields and os_ui_snapshot ocr_element_count."""
    from clea.core.agent import AgentLoop
    from clea.core.daemon import CleaDaemon, _Connection
    from clea.core.protocol import (
        OsLocateVisualTargetParams,
        OsLocateVisualTargetRequest,
        OsUiSnapshotParams,
        OsUiSnapshotRequest,
        ResponseFrame,
        parse_frame,
    )
    from clea.memory.store import MemoryStore
    from clea.providers.base import LLMProvider, StreamChunk
    from clea.tools.guards import WindowContext
    from clea.tools.registry import AuditLogger, ToolRegistry
    from clea.tools.view_fingerprint import WindowViewFingerprint, dhash_to_hex

    class _DummyProvider(LLMProvider):
        provider_name = "dummy"
        model_name = "dummy-model"

        async def stream_turn(self, messages: Any, tools: Any = None, **kwargs: Any):  # type: ignore[override]
            yield StreamChunk(text="ok")

    class _FakeWS:
        def __init__(self) -> None:
            self.sent_raw: list[str] = []

        async def send(self, payload: str) -> None:
            self.sent_raw.append(payload)

    class _FakeFocus:
        def get_foreground_context(self) -> WindowContext:
            return WindowContext(
                hwnd=999,
                title="Canvas",
                process_name="canvas.exe",
                pid=999,
                bounds=(0, 0, 1000, 800),
                work_area=(0, 0, 1920, 1040),
                minimized=False,
            )

    fps = iter(
        [
            WindowViewFingerprint(
                hwnd=999, dhash_hex=dhash_to_hex(0x1111), heading="Home", source="injected"
            ),
            WindowViewFingerprint(
                hwnd=999,
                dhash_hex=dhash_to_hex(0xFFFFFFFFFFFFFFFF0000000000000000),
                heading="Liked",
                source="injected",
            ),
        ]
    )
    audit_path = tmp_path / "logs" / "audit.jsonl"
    reg = ToolRegistry(audit_logger=AuditLogger(log_path=audit_path))
    mem = MemoryStore(base_dir=tmp_path / "memory")
    daemon = CleaDaemon(
        agent=AgentLoop(provider=_DummyProvider(), registry=reg, memory=mem),
        token="test-token",
        token_file=tmp_path / "token",
        lock_file=tmp_path / "daemon.lock",
        focus_backend=_FakeFocus(),
        view_fingerprint_fn=lambda _h=None: next(fps),
        view_settle_seconds=0.0,
    )
    ws = _FakeWS()
    conn = _Connection(ws)  # type: ignore[arg-type]

    # 1. os.ui_snapshot with ocr_element_count
    monkeypatch.setattr(
        "clea.core.daemon.ui_snapshot",
        lambda *_a, **_kw: {
            "ok": True,
            "snapshot_id": "snap_ocr",
            "window_title": "Canvas",
            "count": 4,
            "element_count": 4,
            "ocr_element_count": 4,
            "ocr_available": True,
            "elements": [],
        },
    )
    await daemon._handle_os_ui_snapshot(
        conn,
        OsUiSnapshotRequest(params=OsUiSnapshotParams(include_ocr=True)),
    )
    snap_resp = parse_frame(ws.sent_raw[-1])
    assert isinstance(snap_resp, ResponseFrame) and snap_resp.ok is True

    # 2. os.locate_visual_target with full audit telemetry
    monkeypatch.setattr(
        vg_mod,
        "locate_visual_target",
        lambda *_a, **_kw: {
            "ok": True,
            "found": True,
            "status": "completed",
            "action": "click",
            "ref": "v1",
            "model": "gemini-2.5-flash",
            "confidence": 0.91,
            "physical_x": 450,
            "physical_y": 310,
            "view_changed": True,
            "goal_verified": True,
            "verification_scope": "in_app_view",
            "latency_ms": 42.5,
        },
    )
    await daemon._handle_os_locate_visual_target(
        conn,
        OsLocateVisualTargetRequest(
            params=OsLocateVisualTargetParams(
                target_description="Heart icon",
                action="click",
            )
        ),
    )
    vg_resp = parse_frame(ws.sent_raw[-1])
    assert isinstance(vg_resp, ResponseFrame) and vg_resp.ok is True

    entries = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    snap_audit = next(e for e in entries if e.get("action") == "os_ui_snapshot")
    assert snap_audit["details"]["ocr_element_count"] == 4

    vg_audit = next(e for e in entries if e.get("action") == "os_locate_visual_target")
    vg_details = vg_audit["details"]
    for required_field in (
        "model",
        "found",
        "confidence",
        "ref",
        "action",
        "physical_x",
        "physical_y",
        "view_changed",
        "goal_verified",
        "latency_ms",
    ):
        assert required_field in vg_details, f"Missing audit field {required_field}"
    assert vg_details["model"] == "gemini-2.5-flash"
    assert vg_details["found"] is True
    assert vg_details["confidence"] == pytest.approx(0.91)
    assert vg_details["ref"] == "v1"
    assert vg_details["action"] == "click"
    assert vg_details["physical_x"] == 450
    assert vg_details["physical_y"] == 310
    assert vg_details["view_changed"] is True
    assert vg_details["goal_verified"] is True
    assert vg_details["latency_ms"] == pytest.approx(42.5)


def test_locate_visual_target_passthrough_abort_bounds_and_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """action='click' preserves aborted_precondition, expected/actual bounds, and cancelled."""
    win = WindowInfo(
        hwnd=909,
        title="Canvas App",
        process_name="canvas.exe",
        bounds=(0, 0, 800, 600),
    )
    vision = _FakeVisionBackend(
        fg_window=win,
        width=800,
        height=600,
        capture_bounds=(0, 0, 800, 600),
    )
    grounder = _FakeGrounderBackend(
        VisualGroundResult(
            found=True,
            matched_label="Play",
            box_2d=[200, 200, 400, 400],
            confidence=0.9,
        )
    )
    monkeypatch.setattr(windows_os_mod, "get_fresh_refs_for_hwnd", lambda _h: [])
    monkeypatch.setattr(windows_os_mod, "register_visual_target_ref", lambda **_kw: "v1")

    # 1. aborted_precondition passthrough
    monkeypatch.setattr(
        windows_os_mod,
        "ui_act",
        lambda **_kw: {
            "ok": False,
            "status": "aborted_precondition",
            "goal_verified": False,
            "verification_scope": "dispatch_only",
            "aborted_precondition": {
                "reason": "target_point_occluded",
                "expected_hwnd": 909,
                "actual_hwnd": 111,
                "actual_title": "Popup",
            },
            "error": "Occluded by Popup",
        },
    )
    abort_res = locate_visual_target(
        "Play", action="click", grounder_backend=grounder, vision_backend=vision
    )
    assert abort_res["ok"] is False
    assert abort_res["status"] == "aborted_precondition"
    assert abort_res["aborted_precondition"]["reason"] == "target_point_occluded"
    assert abort_res["cx"] == 240 and abort_res["cy"] == 180

    # 2. stale_ref bounds passthrough
    monkeypatch.setattr(
        windows_os_mod,
        "ui_act",
        lambda **_kw: {
            "ok": False,
            "status": "stale_ref",
            "stale_ref": True,
            "expected_bounds": [0, 0, 800, 600],
            "actual_bounds": [100, 100, 900, 700],
            "goal_verified": False,
            "verification_scope": "dispatch_only",
        },
    )
    stale_res = locate_visual_target(
        "Play", action="click", grounder_backend=grounder, vision_backend=vision
    )
    assert stale_res["status"] == "stale_ref"
    assert stale_res["expected_bounds"] == [0, 0, 800, 600]
    assert stale_res["actual_bounds"] == [100, 100, 900, 700]

    # 3. cancelled passthrough
    monkeypatch.setattr(
        windows_os_mod,
        "ui_act",
        lambda **_kw: {
            "ok": False,
            "status": "cancelled",
            "cancelled": True,
            "error": "os_action_cancelled",
            "goal_verified": False,
            "verification_scope": "dispatch_only",
        },
    )
    cancel_res = locate_visual_target(
        "Play", action="click", grounder_backend=grounder, vision_backend=vision
    )
    assert cancel_res["status"] == "cancelled"
    assert cancel_res["cancelled"] is True
    assert cancel_res["goal_verified"] is False


@pytest.mark.asyncio
async def test_daemon_locate_visual_target_cancellation_and_honest_not_found(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Daemon returns cancelled response on ActionCancelledError and never promotes failed click."""
    from clea.core.agent import AgentLoop
    from clea.core.daemon import CleaDaemon, _Connection
    from clea.core.protocol import (
        OsLocateVisualTargetParams,
        OsLocateVisualTargetRequest,
        ResponseFrame,
        parse_frame,
    )
    from clea.memory.store import MemoryStore
    from clea.providers.base import LLMProvider, StreamChunk
    from clea.tools.registry import AuditLogger, ToolRegistry
    from clea.tools.view_fingerprint import WindowViewFingerprint, dhash_to_hex

    class _DummyProvider(LLMProvider):
        provider_name = "dummy"
        model_name = "dummy-model"

        async def stream_turn(self, messages: Any, tools: Any = None, **kwargs: Any):  # type: ignore[override]
            yield StreamChunk(text="ok")

    class _FakeWs:
        def __init__(self) -> None:
            self.sent_raw: list[str] = []

        async def send(self, payload: str) -> None:
            self.sent_raw.append(payload)

    reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "logs" / "audit.jsonl"))
    agent = AgentLoop(provider=_DummyProvider(), registry=reg, memory=MemoryStore(tmp_path))
    fp_seq = iter(
        [
            WindowViewFingerprint(hwnd=42, dhash_hex=dhash_to_hex(0x0000000000000000), heading="A"),
            WindowViewFingerprint(hwnd=42, dhash_hex=dhash_to_hex(0xFFFFFFFFFFFFFFFF), heading="B"),
        ]
    )
    daemon = CleaDaemon(agent=agent, view_fingerprint_fn=lambda _h=None: next(fp_seq))
    ws = _FakeWs()
    conn = _Connection(ws=ws)  # type: ignore[arg-type]

    # 1. Mid-flight ActionCancelledError returns structured cancelled response (not RPC error)
    def _raise_cancelled(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise windows_os_mod.ActionCancelledError("os_action_cancelled")

    monkeypatch.setattr(vg_mod, "locate_visual_target", _raise_cancelled)
    await daemon._handle_os_locate_visual_target(
        conn,
        OsLocateVisualTargetRequest(
            params=OsLocateVisualTargetParams(target_description="Play", action="click")
        ),
    )
    cancel_resp = parse_frame(ws.sent_raw[-1])
    assert isinstance(cancel_resp, ResponseFrame) and cancel_resp.ok is True
    assert cancel_resp.result["status"] == "cancelled"
    assert cancel_resp.result["cancelled"] is True
    assert cancel_resp.result["goal_verified"] is False

    # 2. Failed not_found on action="click" NEVER promotes goal_verified even if screen animated
    monkeypatch.setattr(
        vg_mod,
        "locate_visual_target",
        lambda *_a, **_kw: {
            "ok": False,
            "found": False,
            "status": "not_found",
            "action": "click",
            "model": "gemini-3.8-flash",
            "confidence": 0.1,
            "goal_verified": False,
            "verification_scope": "dispatch_only",
            "error": "Target not found",
            "latency_ms": 15.0,
        },
    )
    await daemon._handle_os_locate_visual_target(
        conn,
        OsLocateVisualTargetRequest(
            params=OsLocateVisualTargetParams(target_description="Ghost button", action="click")
        ),
    )
    nf_resp = parse_frame(ws.sent_raw[-1])
    assert isinstance(nf_resp, ResponseFrame) and nf_resp.ok is True
    assert nf_resp.result["ok"] is False
    assert nf_resp.result["found"] is False
    assert nf_resp.result["goal_verified"] is False


def test_visual_ground_result_coerces_float_box_nulls_and_rejects_nan_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Float box_2d and null optional fields parse cleanly; NaN confidence is rejected safely."""
    import json
    import math

    # 1. Float box_2d & null strings/confidence coerce cleanly
    parsed_float = VisualGroundResult.model_validate(
        {
            "found": True,
            "matched_label": None,
            "box_2d": [100.4, 200.6, 300.2, 400.8],
            "confidence": 0.91,
            "reason": None,
        }
    )
    assert parsed_float.box_2d == [100, 201, 300, 401]
    assert parsed_float.matched_label == ""
    assert parsed_float.reason == ""

    parsed_nulls = VisualGroundResult.model_validate(
        {
            "found": False,
            "matched_label": None,
            "box_2d": None,
            "confidence": None,
            "reason": None,
        }
    )
    assert parsed_nulls.found is False
    assert parsed_nulls.confidence == 0.0

    # 2. NaN min_confidence raises ValueError
    with pytest.raises(ValueError, match="finite"):
        locate_visual_target("Play", min_confidence=float("nan"))

    # 3. NaN confidence from backend is rejected as low_confidence, NEVER clicks, valid JSON
    win = WindowInfo(hwnd=707, title="Player", process_name="player.exe", bounds=(0, 0, 800, 600))
    vision = _FakeVisionBackend(fg_window=win, width=800, height=600, capture_bounds=win.bounds)
    ui_act_called = False

    def _should_not_click(**_kw: Any) -> dict[str, Any]:
        nonlocal ui_act_called
        ui_act_called = True
        return {"ok": True}

    monkeypatch.setattr(windows_os_mod, "ui_act", _should_not_click)

    nan_grounder = _FakeGrounderBackend(
        VisualGroundResult(
            found=True,
            matched_label="Play",
            box_2d=[200, 200, 300, 300],
            confidence=float("nan"),
            reason="corrupted score",
        )
    )
    nan_res = locate_visual_target(
        "Play",
        action="click",
        grounder_backend=nan_grounder,
        vision_backend=vision,
    )
    assert nan_res["ok"] is False
    assert nan_res["found"] is False
    assert nan_res["status"] == "low_confidence"
    assert nan_res["goal_verified"] is False
    assert math.isfinite(nan_res["confidence"])
    assert ui_act_called is False
    json.dumps(nan_res, allow_nan=False)

    # 4. action="click" where ui_act omits goal_verified must default goal_verified=False
    monkeypatch.setattr(windows_os_mod, "get_fresh_refs_for_hwnd", lambda _h: [], raising=False)
    monkeypatch.setattr(
        windows_os_mod, "register_visual_target_ref", lambda **_kw: "v9", raising=False
    )
    monkeypatch.setattr(
        windows_os_mod,
        "ui_act",
        lambda **_kw: {"ok": True, "status": "completed", "method": "win32_click"},
    )
    ok_grounder = _FakeGrounderBackend(
        VisualGroundResult(
            found=True,
            matched_label="Play",
            box_2d=[200, 200, 300, 300],
            confidence=0.9,
            reason="ok",
        )
    )
    unverified_res = locate_visual_target(
        "Play",
        action="click",
        grounder_backend=ok_grounder,
        vision_backend=vision,
    )
    assert unverified_res["ok"] is True
    assert unverified_res["goal_verified"] is False


@pytest.mark.asyncio
async def test_daemon_ui_snapshot_error_audit_and_locate_no_double_invoke_on_type_error(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ui_snapshot logs error audits; locate_visual_target never double-invokes on TypeError."""
    import json

    import clea.core.daemon as daemon_mod
    import clea.tools.visual_grounding as vg_mod
    from clea.core.agent import AgentLoop
    from clea.core.daemon import CleaDaemon, _Connection
    from clea.core.protocol import (
        OsLocateVisualTargetParams,
        OsLocateVisualTargetRequest,
        OsUiSnapshotParams,
        OsUiSnapshotRequest,
        ResponseFrame,
        parse_frame,
    )
    from clea.memory.store import MemoryStore
    from clea.providers.base import LLMProvider, StreamChunk
    from clea.tools.registry import AuditLogger, ToolRegistry

    class _StubProvider(LLMProvider):
        provider_name = "dummy"
        model_name = "dummy-model"

        async def stream_turn(self, messages: Any, tools: Any = None, **kwargs: Any):  # type: ignore[override]
            yield StreamChunk(text="ok")

    class _FakeWS:
        def __init__(self) -> None:
            self.sent_raw: list[str] = []

        async def send(self, payload: str) -> None:
            self.sent_raw.append(payload)

    audit_path = tmp_path / "logs" / "audit.jsonl"
    memory = MemoryStore(base_dir=tmp_path / "memory")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=audit_path))
    agent = AgentLoop(provider=_StubProvider(), registry=registry, memory=memory)
    daemon = CleaDaemon(agent=agent, token="test-token")
    ws = _FakeWS()
    conn = _Connection(ws=ws)  # type: ignore[arg-type]

    # 1. ui_snapshot exception logs structured error audit
    def _boom_snapshot(
        app_name: str | None = None,
        max_elements: int = 60,
        interactive_only: bool = False,
        include_ocr: bool = False,
    ) -> dict[str, Any]:
        raise RuntimeError("uia_snapshot_exploded")

    monkeypatch.setattr(daemon_mod, "ui_snapshot", _boom_snapshot)
    await daemon._handle_os_ui_snapshot(
        conn,
        OsUiSnapshotRequest(params=OsUiSnapshotParams(app_name="BrokenApp")),
    )
    snap_resp = parse_frame(ws.sent_raw[-1])
    assert isinstance(snap_resp, ResponseFrame) and snap_resp.ok is False

    # 2. Internal TypeError inside locate_visual_target is NOT retried a second time
    locate_calls = 0

    def _internal_type_error(
        target_description: str,
        app_name: str | None = None,
        action: str = "locate",
        include_som_overlay: bool = True,
        **_kw: Any,
    ) -> dict[str, Any]:
        nonlocal locate_calls
        locate_calls += 1
        raise TypeError("internal bug inside grounder")

    monkeypatch.setattr(vg_mod, "locate_visual_target", _internal_type_error)
    await daemon._handle_os_locate_visual_target(
        conn,
        OsLocateVisualTargetRequest(
            params=OsLocateVisualTargetParams(target_description="Play", action="locate")
        ),
    )
    assert locate_calls == 1
    loc_resp = parse_frame(ws.sent_raw[-1])
    assert isinstance(loc_resp, ResponseFrame) and loc_resp.ok is False

    audit_entries = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    snap_err_audits = [
        e
        for e in audit_entries
        if e.get("action") == "os_ui_snapshot" and e.get("details", {}).get("status") == "error"
    ]
    assert len(snap_err_audits) == 1
    assert snap_err_audits[0]["details"]["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_voice_runner_locate_visual_target_handles_overlong_description_cleanly() -> None:
    """VoiceRunner sends clean error tool response when target_description exceeds 500 chars."""
    from clea.surfaces.voice.backends.base import ToolCallEvent
    from clea.surfaces.voice.runner import VoiceRunner

    class _FakeBackend:
        def __init__(self) -> None:
            self.sent: list[Any] = []

        async def send_tool_responses(self, responses: list[Any]) -> None:
            self.sent.extend(responses)

    runner = VoiceRunner()
    backend = _FakeBackend()

    await runner._handle_tool_call(
        ToolCallEvent(
            call_id="c-long-1",
            name="locate_visual_target",
            arguments={"target_description": "x" * 550, "action": "locate"},
        ),
        backend,  # type: ignore[arg-type]
    )

    assert len(backend.sent) == 1
    assert backend.sent[0].is_error is True
    assert "error" in backend.sent[0].response


def test_locate_visual_target_foregrounds_named_app_with_live_win32_focus_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """locate_visual_target(app_name=..., action='click') foregrounds target on live Win32."""
    import ctypes

    from clea.tools.guards import Win32FocusPreconditionBackend
    from clea.tools.vision import Win32ScreenVisionBackend

    class _FakeCDLL(ctypes.CDLL):
        def __init__(self) -> None:
            pass

    class _FakeLiveVision(Win32ScreenVisionBackend):
        def __init__(self) -> None:
            pass

        def find_window(self, query: str) -> WindowInfo:
            return WindowInfo(
                hwnd=8800,
                title=query,
                process_name="spotify.exe",
                bounds=(0, 0, 800, 600),
            )

        def is_minimized(self, _hwnd: int) -> bool:
            return False

        def capture_window_png(self, _hwnd: int) -> WindowCapture:
            return WindowCapture(
                png_bytes=_make_png(800, 600),
                width=800,
                height=600,
                window_title="Spotify",
                process_name="spotify.exe",
                capture_bounds=(0, 0, 800, 600),
            )

    fake_cdll = _FakeCDLL()
    live_focus = Win32FocusPreconditionBackend.__new__(Win32FocusPreconditionBackend)
    live_focus._user32 = fake_cdll

    foreground_calls: list[tuple[int, Any]] = []
    ui_act_kwargs: dict[str, Any] = {}

    monkeypatch.setattr(vg_mod.sys, "platform", "win32")
    monkeypatch.setattr(windows_os_mod, "_check_interactive_desktop", lambda: None)
    monkeypatch.setattr(
        windows_os_mod,
        "_ensure_window_foreground",
        lambda hwnd, u32: foreground_calls.append((hwnd, u32)),
    )
    monkeypatch.setattr(windows_os_mod, "get_fresh_refs_for_hwnd", lambda _h: [])
    monkeypatch.setattr(windows_os_mod, "register_visual_target_ref", lambda **_kw: "v1")

    def _spy_act(**kw: Any) -> dict[str, Any]:
        ui_act_kwargs.update(kw)
        return {
            "ok": True,
            "status": "completed",
            "view_changed": True,
            "goal_verified": True,
            "verification_scope": "in_app_view",
        }

    monkeypatch.setattr(windows_os_mod, "ui_act", _spy_act)

    grounder = _FakeGrounderBackend(
        VisualGroundResult(
            found=True,
            matched_label="Play",
            box_2d=[400, 400, 500, 500],
            confidence=0.95,
        )
    )
    res = locate_visual_target(
        "Play button",
        app_name="Spotify",
        action="click",
        grounder_backend=grounder,
        vision_backend=_FakeLiveVision(),
        focus_backend=live_focus,
    )
    assert res["ok"] is True
    assert foreground_calls == [(8800, fake_cdll)]
    assert ui_act_kwargs["expected_hwnd"] == 8800


@pytest.mark.asyncio
async def test_daemon_locate_visual_target_honest_goal_verified_on_noop_click_after_window_switch(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No-op click on named app must NOT be promoted to goal_verified by cross-window dHash."""
    from clea.core.agent import AgentLoop
    from clea.core.daemon import CleaDaemon, _Connection
    from clea.core.protocol import (
        OsLocateVisualTargetParams,
        OsLocateVisualTargetRequest,
        ResponseFrame,
        parse_frame,
    )
    from clea.memory.store import MemoryStore
    from clea.providers.base import LLMProvider, StreamChunk
    from clea.tools.guards import WindowContext
    from clea.tools.registry import AuditLogger, ToolRegistry
    from clea.tools.view_fingerprint import WindowViewFingerprint, dhash_to_hex

    class _DummyProvider(LLMProvider):
        provider_name = "dummy"
        model_name = "dummy-model"

        async def stream_turn(self, messages: Any, tools: Any = None, **kwargs: Any):  # type: ignore[override]
            yield StreamChunk(text="ok")

    class _TwoWindowFocus:
        def __init__(self) -> None:
            self.fg = 100

        def get_foreground_hwnd(self) -> int:
            return self.fg

        def get_foreground_context(self) -> WindowContext:
            return self.get_window_context(self.fg)

        def get_window_context(self, hwnd: int) -> WindowContext:
            return WindowContext(
                hwnd=hwnd,
                title="Chrome" if hwnd == 100 else "Spotify",
                process_name="chrome.exe" if hwnd == 100 else "spotify.exe",
                pid=hwnd,
                bounds=(0, 0, 800, 600),
                work_area=(0, 0, 1920, 1040),
                minimized=False,
            )

        def is_window_valid(self, hwnd: int) -> bool:
            return hwnd in (100, 200)

        def is_minimized(self, _hwnd: int) -> bool:
            return False

        def get_extended_frame_bounds(self, _hwnd: int) -> tuple[int, int, int, int]:
            return (0, 0, 800, 600)

        def get_monitor_work_area(self, _hwnd: int) -> tuple[int, int, int, int]:
            return (0, 0, 1920, 1040)

    focus = _TwoWindowFocus()
    fp_calls: list[int | None] = []

    def _fp_fn(hwnd: int | None = None) -> WindowViewFingerprint:
        eff_h = hwnd or focus.fg
        fp_calls.append(eff_h)
        dh = (
            dhash_to_hex(0x1111)
            if eff_h == 100
            else dhash_to_hex(0xFFFFFFFFFFFFFFFF0000000000000000)
        )
        return WindowViewFingerprint(
            hwnd=eff_h,
            dhash_hex=dh,
            heading="Chrome" if eff_h == 100 else "Spotify",
            source="injected",
        )

    reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    daemon = CleaDaemon(
        agent=AgentLoop(provider=_DummyProvider(), registry=reg, memory=MemoryStore(tmp_path)),
        focus_backend=focus,
        view_fingerprint_fn=_fp_fn,
        view_settle_seconds=0.0,
    )

    def _fake_locate_noop(
        target_description: str,
        app_name: str | None = None,
        action: str = "locate",
        include_som_overlay: bool = True,
        *,
        view_fingerprint_fn: Any = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        focus.fg = 200
        if view_fingerprint_fn is not None:
            view_fingerprint_fn(200)
            view_fingerprint_fn(200)
        return {
            "ok": True,
            "found": True,
            "status": "completed",
            "action": action,
            "ref": "v1",
            "hwnd": 200,
            "model": "gemini-3.8-flash",
            "confidence": 0.92,
            "physical_x": 400,
            "physical_y": 300,
            "view_changed": False,
            "visual_delta": 0.0,
            "goal_verified": False,
            "verification_scope": "dispatch_only",
            "latency_ms": 21.0,
        }

    monkeypatch.setattr(vg_mod, "locate_visual_target", _fake_locate_noop)

    class _FakeWS:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, payload: str) -> None:
            self.sent.append(payload)

    ws = _FakeWS()
    await daemon._handle_os_locate_visual_target(
        _Connection(ws),  # type: ignore[arg-type]
        OsLocateVisualTargetRequest(
            params=OsLocateVisualTargetParams(
                target_description="Dead spot",
                app_name="Spotify",
                action="click",
            )
        ),
    )
    resp = parse_frame(ws.sent[-1])
    assert isinstance(resp, ResponseFrame) and resp.ok is True
    assert resp.result["view_changed"] is False
    assert resp.result["goal_verified"] is False
    assert resp.result["verification_scope"] == "dispatch_only"
    assert (resp.result.get("state_diff") or {}).get("view_changed") is False
    # Exact 2 same-window fingerprint captures (before/after click inside locate_visual_target)
    assert fp_calls == [200, 200]

