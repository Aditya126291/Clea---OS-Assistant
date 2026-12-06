"""Deterministic mocked unit tests for WinRT OCR, BGRA capture, and UIA wake-up probes.

All tests are strictly mocked: zero live desktop windows, zero real WinRT/COM hooks.
"""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from PIL import Image

import clea.tools.ocr_winrt as ocr_mod
from clea.tools.ocr_winrt import (
    OcrBackend,
    OcrLine,
    OcrResult,
    WinRTOcrBackend,
    get_default_ocr_backend,
    has_explicit_default_ocr_backend,
    scale_ocr_box_to_physical,
    set_default_ocr_backend,
)
from clea.tools.uia_com import (
    CHROME_ONLY_GUIDANCE,
    OBJID_CLIENT,
    SMTO_ABORTIFHUNG,
    WM_GETOBJECT,
    clear_woken_hwnd_cache,
    wake_lazy_accessibility_tree,
)
from clea.tools.vision import BgraWindowCapture, Win32ScreenVisionBackend


def _build_fake_winrt_modules(
    *,
    profile_engine: Any = None,
    fallback_engine: Any = None,
    profile_exc: BaseException | None = None,
    fallback_exc: BaseException | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """Create deterministic WinRT module doubles tracking SoftwareBitmap calls."""
    bitmap_calls: list[dict[str, Any]] = []
    requested_languages: list[str] = []

    class _FakeBitmapPixelFormat:
        BGRA8 = 87

    class _FakeBitmapAlphaMode:
        PREMULTIPLIED = 0
        STRAIGHT = 1
        IGNORE = 2

    class _FakeSoftwareBitmap:
        def __init__(self, source: Any, fmt: int, w: int, h: int, alpha: int) -> None:
            self.source = source
            self.fmt = fmt
            self.width = w
            self.height = h
            self.alpha = alpha
            self.closed = False

        def close(self) -> None:
            self.closed = True

        @classmethod
        def create_copy_from_buffer(
            cls,
            source: bytes,
            fmt: int,
            width: int,
            height: int,
            alpha: int,
        ) -> _FakeSoftwareBitmap:
            sb = cls(source, fmt, width, height, alpha)
            bitmap_calls.append(
                {
                    "source": source,
                    "fmt": fmt,
                    "width": width,
                    "height": height,
                    "alpha": alpha,
                    "instance": sb,
                }
            )
            return sb

    class _FakeLanguage:
        def __init__(self, tag: str) -> None:
            self.language_tag = tag
            requested_languages.append(tag)

    class _FakeOcrEngine:
        @staticmethod
        def try_create_from_user_profile_languages() -> Any:
            if profile_exc is not None:
                raise profile_exc
            return profile_engine

        @staticmethod
        def try_create_from_language(_lang: Any) -> Any:
            if fallback_exc is not None:
                raise fallback_exc
            return fallback_engine

    ocr_mod_double = SimpleNamespace(OcrEngine=_FakeOcrEngine)
    imaging_mod_double = SimpleNamespace(
        SoftwareBitmap=_FakeSoftwareBitmap,
        BitmapPixelFormat=_FakeBitmapPixelFormat,
        BitmapAlphaMode=_FakeBitmapAlphaMode,
    )
    glob_mod_double = SimpleNamespace(Language=_FakeLanguage)

    modules = {
        "winrt.windows.media.ocr": ocr_mod_double,
        "winrt.windows.graphics.imaging": imaging_mod_double,
        "winrt.windows.globalization": glob_mod_double,
    }
    return modules, bitmap_calls, requested_languages


def _make_fake_word(text: str, x: float, y: float, width: float, height: float) -> Any:
    return SimpleNamespace(
        text=text,
        bounding_rect=SimpleNamespace(x=x, y=y, width=width, height=height),
    )


def _make_fake_ocr_engine(
    lines: list[Any],
    *,
    language_tag: str = "en-US",
) -> Any:
    class _Engine:
        recognizer_language = SimpleNamespace(language_tag=language_tag)

        async def recognize_async(self, _sb: Any) -> Any:
            return SimpleNamespace(lines=lines)

    return _Engine()


# ---------------------------------------------------------------------------
# 1. scale_ocr_box_to_physical Tests
# ---------------------------------------------------------------------------


def test_scale_ocr_box_to_physical_exact_formula_dpi_and_downscale() -> None:
    """Verify exact formula mapping bitmap boxes to physical capture_bounds coordinates."""
    # 1:1 scale with non-zero window origin
    bbox1, px1, py1 = scale_ocr_box_to_physical(
        10.0,
        20.0,
        100.0,
        40.0,
        bmp_w=1000,
        bmp_h=800,
        capture_bounds=(100, 200, 1100, 1000),
    )
    # cx=60 -> 100 + 60 = 160; cy=40 -> 200 + 40 = 240
    assert (px1, py1) == (160, 240)
    assert bbox1 == (110, 220, 210, 260)

    # 2x downscaled / DPI-scaled bitmap (bmp 500x400 -> physical 1500x1200, i.e. 3x)
    bbox2, px2, py2 = scale_ocr_box_to_physical(
        50.0,
        40.0,
        100.0,
        20.0,
        bmp_w=500,
        bmp_h=400,
        capture_bounds=(200, 100, 1700, 1300),
    )
    # cx = 50 + 50 = 100 -> 200 + round(100 * 3) = 500
    # cy = 40 + 10 = 50  -> 100 + round(50 * 3)  = 250
    assert (px2, py2) == (500, 250)
    assert bbox2 == (350, 220, 650, 280)

    # Fractional 125% DPI rounding: bmp 800x600 -> physical 1000x750 (1.25x)
    bbox3, px3, py3 = scale_ocr_box_to_physical(
        15.0,
        11.0,
        40.0,
        16.0,
        bmp_w=800,
        bmp_h=600,
        capture_bounds=(40, 80, 1040, 830),
    )
    # cx = 35 -> 40 + round(35 * 1.25) = 40 + 44 = 84
    # cy = 19 -> 80 + round(19 * 1.25) = 80 + 24 = 104
    assert (px3, py3) == (84, 104)
    assert bbox3 == (59, 94, 109, 114)


def test_scale_ocr_box_to_physical_clamps_within_capture_bounds() -> None:
    """Ensure out-of-range OCR coordinates clamp safely inside capture_bounds."""
    bbox, px, py = scale_ocr_box_to_physical(
        495.0,
        395.0,
        40.0,
        40.0,
        bmp_w=500,
        bmp_h=400,
        capture_bounds=(100, 200, 600, 600),
    )
    assert 100 <= px < 600
    assert 200 <= py < 600
    assert px == 599
    assert py == 599
    assert bbox == (595, 595, 600, 600)

    bbox_neg, px_neg, py_neg = scale_ocr_box_to_physical(
        -20.0,
        -10.0,
        10.0,
        4.0,
        bmp_w=500,
        bmp_h=400,
        capture_bounds=(100, 200, 600, 600),
    )
    assert px_neg == 100
    assert py_neg == 200
    assert bbox_neg == (100, 200, 100, 200)


# ---------------------------------------------------------------------------
# 2. WinRTOcrBackend Tests
# ---------------------------------------------------------------------------


def test_winrt_ocr_software_bitmap_bgra_union_and_sorting() -> None:
    """Verify BGRA SoftwareBitmap conversion, word union bbox, sorting, and max_lines."""
    # Intentionally unsorted lines (bottom line first, right column before left column)
    raw_lines = [
        SimpleNamespace(
            text="Save Changes",
            words=[
                _make_fake_word("Save", 100.0, 200.0, 40.0, 20.0),
                _make_fake_word("Changes", 150.0, 202.0, 70.0, 22.0),
            ],
        ),
        SimpleNamespace(
            text="Settings",
            words=[_make_fake_word("Settings", 120.0, 20.0, 60.0, 20.0)],
        ),
        SimpleNamespace(
            text="File",
            words=[_make_fake_word("File", 20.0, 20.0, 30.0, 20.0)],
        ),
        SimpleNamespace(
            text="   ",
            words=[_make_fake_word("", 0.0, 0.0, 10.0, 10.0)],
        ),
    ]
    engine = _make_fake_ocr_engine(raw_lines, language_tag="en-GB")
    modules, bitmap_calls, _ = _build_fake_winrt_modules(profile_engine=engine)

    backend = WinRTOcrBackend(module_loader=lambda name: modules[name])
    assert isinstance(backend, OcrBackend)
    assert backend.is_available() is True

    w, h = 400, 300
    bgra = bytes([10, 20, 30, 255]) * (w * h)
    res = backend.recognize_bgra(
        bgra,
        w,
        h,
        capture_bounds=(1000, 500, 1800, 1100),  # 2x scale
        max_lines=10,
    )

    assert isinstance(res, OcrResult)
    assert res.ocr_available is True
    assert res.language == "en-GB"
    assert res.capture_bounds == (1000, 500, 1800, 1100)
    assert res.image_size == (400, 300)
    assert res.error is None

    # Verify SoftwareBitmap.create_copy_from_buffer received exact BGRA8 + PREMULTIPLIED + bytes
    assert len(bitmap_calls) == 1
    call = bitmap_calls[0]
    assert call["source"] is bgra
    assert call["fmt"] == 87  # BitmapPixelFormat.BGRA8
    assert call["alpha"] == 0  # BitmapAlphaMode.PREMULTIPLIED
    assert call["width"] == w
    assert call["height"] == h
    assert call["instance"].closed is True

    # Sorted top-to-bottom, then left-to-right: File (20,20), Settings (120,20), Save (y=200)
    assert [ln.text for ln in res.lines] == ["File", "Settings", "Save Changes"]

    # Check word union on "Save Changes": x=[100..220] (w=120), y=[200..224] (h=24)
    # 2x scale + origin (1000, 500): bbox=(1200, 900, 1440, 948), center=(1320, 924)
    save_line = res.lines[2]
    assert isinstance(save_line, OcrLine)
    assert save_line.bbox == (1200, 900, 1440, 948)
    assert (save_line.cx, save_line.cy) == (1320, 924)

    # Check max_lines cap preserves top-most lines
    capped = backend.recognize_bgra(
        bgra,
        w,
        h,
        capture_bounds=(1000, 500, 1800, 1100),
        max_lines=2,
    )
    assert [ln.text for ln in capped.lines] == ["File", "Settings"]


@pytest.mark.asyncio
async def test_winrt_ocr_runs_safely_inside_running_asyncio_loop() -> None:
    """Calling recognize_bgra inside an active asyncio event loop delegates to worker thread."""
    raw_lines = [
        SimpleNamespace(
            text="Play",
            words=[_make_fake_word("Play", 10.0, 10.0, 40.0, 20.0)],
        )
    ]
    engine = _make_fake_ocr_engine(raw_lines, language_tag="en-US")
    modules, _, requested_langs = _build_fake_winrt_modules(
        profile_engine=None,
        fallback_engine=engine,
    )

    backend = WinRTOcrBackend(module_loader=lambda name: modules[name])
    # Also verifies Language("en-US") fallback when user profile languages returns None
    res = backend.recognize_bgra(
        bytes([0, 0, 0, 255]) * (100 * 50),
        100,
        50,
        capture_bounds=(0, 0, 100, 50),
    )
    assert asyncio.get_running_loop().is_running()
    assert res.ocr_available is True
    assert res.language == "en-US"
    assert requested_langs == ["en-US"]
    assert len(res.lines) == 1
    assert res.lines[0].text == "Play"
    assert (res.lines[0].cx, res.lines[0].cy) == (30, 20)


def test_winrt_ocr_graceful_degradation_non_windows_and_missing_packs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Degrade gracefully (ocr_available=False, lines=[]) on non-Windows or missing packs."""
    # 1. Non-Windows platform with default module_loader
    monkeypatch.setattr(ocr_mod.sys, "platform", "linux")
    non_win_backend = WinRTOcrBackend()
    assert non_win_backend.is_available() is False
    res_non_win = non_win_backend.recognize_bgra(
        b"\xff" * 400,
        10,
        10,
        capture_bounds=(0, 0, 10, 10),
    )
    assert res_non_win.ocr_available is False
    assert res_non_win.lines == []
    assert res_non_win.error == "non_windows"

    res_win_hwnd = non_win_backend.recognize_window(1234)
    assert res_win_hwnd.ocr_available is False
    assert res_win_hwnd.lines == []

    # 2. ImportError when WinRT OCR packages are absent
    def _missing_loader(_name: str) -> Any:
        raise ImportError("No module named 'winrt.windows.media.ocr'")

    import_err_backend = WinRTOcrBackend(module_loader=_missing_loader)
    assert import_err_backend.is_available() is False
    res_import = import_err_backend.recognize_bgra(
        b"\xff" * 400,
        10,
        10,
        capture_bounds=(0, 0, 10, 10),
    )
    assert res_import.ocr_available is False
    assert res_import.lines == []
    assert res_import.error == "winrt_ocr_unavailable"

    # 3. Missing language packs (both user profile and en-US fallback return None)
    modules_no_pack, _, requested = _build_fake_winrt_modules(
        profile_engine=None,
        fallback_engine=None,
    )
    no_pack_backend = WinRTOcrBackend(module_loader=lambda name: modules_no_pack[name])
    assert no_pack_backend.is_available() is False
    assert requested == ["en-US"]
    res_no_pack = no_pack_backend.recognize_bgra(
        b"\xff" * 400,
        10,
        10,
        capture_bounds=(0, 0, 10, 10),
    )
    assert res_no_pack.ocr_available is False
    assert res_no_pack.lines == []
    assert res_no_pack.error == "no_ocr_language_pack"


def test_winrt_ocr_recognize_window_uses_capture_window_bgra() -> None:
    """recognize_window calls vision_backend.capture_window_bgra without PNG encoding."""
    raw_lines = [
        SimpleNamespace(
            text="Inbox",
            words=[_make_fake_word("Inbox", 20.0, 10.0, 50.0, 20.0)],
        )
    ]
    engine = _make_fake_ocr_engine(raw_lines, language_tag="en-US")
    modules, bitmap_calls, _ = _build_fake_winrt_modules(profile_engine=engine)

    fake_vision = MagicMock()
    bgra = bytes([12, 34, 56, 255]) * (200 * 100)
    fake_vision.capture_window_bgra.return_value = BgraWindowCapture(
        bgra_bytes=bgra,
        width=200,
        height=100,
        capture_bounds=(300, 400, 500, 500),
        window_title="Mail",
        process_name="Mail.exe",
    )

    backend = WinRTOcrBackend(
        vision_backend=fake_vision,
        module_loader=lambda name: modules[name],
    )
    res = backend.recognize_window(777)

    fake_vision.capture_window_bgra.assert_called_once_with(777)
    fake_vision.capture_window_png.assert_not_called()
    assert len(bitmap_calls) == 1
    assert res.ocr_available is True
    assert res.capture_bounds == (300, 400, 500, 500)
    assert res.lines[0].text == "Inbox"
    # (300 + 45, 400 + 20)
    assert (res.lines[0].cx, res.lines[0].cy) == (345, 420)


def test_default_ocr_backend_singleton_accessors() -> None:
    """Verify get/set/has_explicit default OCR backend accessors."""
    try:
        set_default_ocr_backend(None)
        assert has_explicit_default_ocr_backend() is False
        default_inst = get_default_ocr_backend()
        assert isinstance(default_inst, WinRTOcrBackend)

        custom = MagicMock(spec=OcrBackend)
        set_default_ocr_backend(custom)
        assert has_explicit_default_ocr_backend() is True
        assert get_default_ocr_backend() is custom
    finally:
        set_default_ocr_backend(None)


# ---------------------------------------------------------------------------
# 3. Win32ScreenVisionBackend.capture_window_bgra Tests
# ---------------------------------------------------------------------------


def test_win32_capture_window_bgra_dwm_crop_and_alpha_promotion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify capture_window_bgra crops to DWM bounds, promotes BGRX alpha, and skips PNG."""
    mock_user32 = MagicMock()
    mock_gdi32 = MagicMock()
    mock_dwmapi = MagicMock()

    # Window rect: (92, 100, 122, 120) -> 30x20 (includes 8px left/right/bottom shadows)
    # DWM rect: (100, 100, 114, 112) -> 14x12 visible frame
    def fake_get_rect(_hwnd: int, ptr: Any) -> int:
        r = getattr(ptr, "_obj", getattr(ptr, "contents", None))
        r.left, r.top, r.right, r.bottom = 92, 100, 122, 120
        return 1

    def fake_dwm(_hwnd: int, _attr: int, ptr: Any, _size: int) -> int:
        r = getattr(ptr, "_obj", getattr(ptr, "contents", None))
        r.left, r.top, r.right, r.bottom = 100, 100, 114, 112
        return 0

    mock_user32.GetWindowRect.side_effect = fake_get_rect
    mock_user32.GetDC.return_value = 100
    mock_user32.GetForegroundWindow.return_value = 999
    mock_gdi32.CreateCompatibleDC.return_value = 200
    mock_gdi32.CreateCompatibleBitmap.return_value = 300
    mock_gdi32.SelectObject.return_value = 400
    mock_user32.PrintWindow.return_value = 1
    mock_dwmapi.DwmGetWindowAttribute.side_effect = fake_dwm

    # Top-down 30x20 BGRX buffer with all-zero alpha: pixel (B=15, G=25, R=35, X=0)
    full_w, full_h = 30, 20
    bgrx_payload = bytes([15, 25, 35, 0]) * (full_w * full_h)

    def fake_get_dibits(
        _dc: Any, _bmp: Any, _start: int, lines: int, buf: Any, _bmi: Any, _u: int
    ) -> int:
        buf.raw = bgrx_payload
        return lines

    mock_gdi32.GetDIBits.side_effect = fake_get_dibits

    import clea.tools.vision as vision_mod

    monkeypatch.setattr(vision_mod, "get_window_title", lambda _h: "Custom App")
    monkeypatch.setattr(vision_mod, "get_window_process_name", lambda _h: "custom.exe")

    backend = Win32ScreenVisionBackend(
        user32=mock_user32,
        gdi32=mock_gdi32,
        dwmapi=mock_dwmapi,
    )

    # Ensure capture_window_bgra performs zero PIL Image / PNG encode work
    def _fail_image_open(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("PNG/PIL should not be used by capture_window_bgra")

    monkeypatch.setattr(vision_mod.Image, "frombuffer", _fail_image_open)

    bgra_cap = backend.capture_window_bgra(777)
    assert isinstance(bgra_cap, BgraWindowCapture)
    assert bgra_cap.width == 14
    assert bgra_cap.height == 12
    assert bgra_cap.capture_bounds == (100, 100, 114, 112)
    assert bgra_cap.window_title == "Custom App"
    assert bgra_cap.process_name == "custom.exe"
    assert len(bgra_cap.bgra_bytes) == 14 * 12 * 4
    # First pixel promoted to opaque BGRA (15, 25, 35, 255)
    assert bgra_cap.bgra_bytes[:4] == bytes([15, 25, 35, 255])
    assert bgra_cap.bgra_bytes[-4:] == bytes([15, 25, 35, 255])

    # Restore Image.frombuffer and verify capture_window_png matches identically
    monkeypatch.undo()
    monkeypatch.setattr(vision_mod, "get_window_title", lambda _h: "Custom App")
    monkeypatch.setattr(vision_mod, "get_window_process_name", lambda _h: "custom.exe")
    png_cap = backend.capture_window_png(777)
    assert png_cap.width == 14
    assert png_cap.height == 12
    assert png_cap.capture_bounds == (100, 100, 114, 112)
    with Image.open(io.BytesIO(png_cap.png_bytes)) as img:
        assert img.mode == "RGBA"
        assert img.getpixel((0, 0)) == (35, 25, 15, 255)


def test_win32_capture_window_bgra_preserves_genuine_premultiplied_alpha() -> None:
    """Genuine premultiplied BGRA (A=0 only on RGB=(0,0,0)) keeps alpha intact."""
    mock_user32 = MagicMock()
    mock_gdi32 = MagicMock()

    def fake_get_rect(_hwnd: int, ptr: Any) -> int:
        r = getattr(ptr, "_obj", getattr(ptr, "contents", None))
        r.left, r.top, r.right, r.bottom = 0, 0, 2, 1
        return 1

    mock_user32.GetWindowRect.side_effect = fake_get_rect
    mock_user32.GetDC.return_value = 100
    mock_user32.GetForegroundWindow.return_value = 999
    mock_gdi32.CreateCompatibleDC.return_value = 200
    mock_gdi32.CreateCompatibleBitmap.return_value = 300
    mock_gdi32.SelectObject.return_value = 400
    mock_user32.PrintWindow.return_value = 1

    # Pixel 0: genuine transparent (0, 0, 0, 0); Pixel 1: opaque (10, 20, 30, 255)
    payload = bytes([0, 0, 0, 0, 10, 20, 30, 255])
    mock_gdi32.GetDIBits.side_effect = lambda _dc, _b, _s, lines, buf, _bmi, _u: (
        setattr(buf, "raw", payload) or lines
    )

    backend = Win32ScreenVisionBackend(user32=mock_user32, gdi32=mock_gdi32, dwmapi=None)
    cap = backend.capture_window_bgra(555)
    assert cap.bgra_bytes == payload


# ---------------------------------------------------------------------------
# 4. wake_lazy_accessibility_tree & CHROME_ONLY_GUIDANCE Tests
# ---------------------------------------------------------------------------


def test_wake_lazy_accessibility_tree_caching_and_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify bounded WM_GETOBJECT(OBJID_CLIENT) probe, per-HWND caching, and never-raise."""
    clear_woken_hwnd_cache()
    try:
        calls: list[tuple[Any, ...]] = []
        mock_u32 = MagicMock()

        def fake_send_msg_timeout(
            hwnd: Any,
            msg: int,
            wparam: int,
            lparam: Any,
            flags: int,
            timeout: int,
            _res_ptr: Any,
        ) -> int:
            calls.append((hwnd, msg, wparam, lparam, flags, timeout))
            return 1

        mock_u32.SendMessageTimeoutW.side_effect = fake_send_msg_timeout

        # First probe dispatches WM_GETOBJECT(OBJID_CLIENT) with SMTO_ABORTIFHUNG and caches HWND
        assert wake_lazy_accessibility_tree(4242, user32=mock_u32, timeout_ms=120) is True
        assert len(calls) == 1
        assert calls[0] == (4242, WM_GETOBJECT, 0, OBJID_CLIENT, SMTO_ABORTIFHUNG, 120)

        # Second probe for same HWND hits _WOKEN_HWNDS cache and skips SendMessageTimeoutW
        assert wake_lazy_accessibility_tree(4242, user32=mock_u32, timeout_ms=120) is False
        assert len(calls) == 1

        # force=True bypasses cache
        assert (
            wake_lazy_accessibility_tree(4242, user32=mock_u32, timeout_ms=80, force=True) is True
        )
        assert len(calls) == 2
        assert calls[1][5] == 80

        # Clearing cache allows re-probing
        clear_woken_hwnd_cache()
        assert wake_lazy_accessibility_tree(4242, user32=mock_u32) is True
        assert len(calls) == 3

        # Timeout (SendMessageTimeoutW returns 0) still caches HWND and returns False
        timeout_u32 = MagicMock()
        timeout_u32.SendMessageTimeoutW.return_value = 0
        assert wake_lazy_accessibility_tree(5151, user32=timeout_u32) is False
        assert wake_lazy_accessibility_tree(5151, user32=timeout_u32) is False
        assert timeout_u32.SendMessageTimeoutW.call_count == 1

        # Invalid HWNDs never raise and never probe
        assert wake_lazy_accessibility_tree(0, user32=mock_u32) is False
        assert wake_lazy_accessibility_tree(-5, user32=mock_u32) is False

        # Exceptions inside user32 never raise
        broken_u32 = MagicMock()
        broken_u32.SendMessageTimeoutW.side_effect = OSError("boom")
        assert wake_lazy_accessibility_tree(6161, user32=broken_u32) is False

        # Non-Windows without user32 degrades safely to False
        import clea.tools.uia_com as uia_com_mod

        monkeypatch.setattr(uia_com_mod.sys, "platform", "linux")
        assert wake_lazy_accessibility_tree(7171) is False
    finally:
        clear_woken_hwnd_cache()


def test_chrome_only_guidance_references_ocr_and_visual_grounding() -> None:
    """CHROME_ONLY_GUIDANCE mentions OCR o# refs, locate_visual_target (v#), and inspect_screen."""
    assert "o#" in CHROME_ONLY_GUIDANCE
    assert "locate_visual_target" in CHROME_ONLY_GUIDANCE
    assert "v#" in CHROME_ONLY_GUIDANCE
    assert "inspect_screen" in CHROME_ONLY_GUIDANCE


# ---------------------------------------------------------------------------
# 5. ui_snapshot + ui_act(ref="o#") Integration Tests
# ---------------------------------------------------------------------------


class _FakeWindowForOcr:
    def __init__(
        self,
        *,
        hwnd: int = 4242,
        title: str = "Spotify",
        process_name: str = "Spotify.exe",
        bounds: tuple[int, int, int, int] = (100, 100, 900, 700),
    ) -> None:
        self.hwnd = hwnd
        self.title = title
        self.process_name = process_name
        self.pid = 4242
        self.bounds = bounds
        self.work_area = (0, 0, 1920, 1040)
        self.minimized = False
        self.valid = True


class _FakeFocusBackendForOcr:
    def __init__(self, win: _FakeWindowForOcr) -> None:
        self.win = win

    def get_foreground_hwnd(self) -> int:
        return self.win.hwnd

    def get_foreground_context(self) -> Any:
        from clea.tools.guards import WindowContext

        return WindowContext(
            hwnd=self.win.hwnd,
            title=self.win.title,
            process_name=self.win.process_name,
            pid=self.win.pid,
            bounds=self.win.bounds,
            work_area=self.win.work_area,
            minimized=self.win.minimized,
        )

    def get_window_context(self, hwnd: int) -> Any:
        if hwnd == self.win.hwnd and self.win.valid:
            return self.get_foreground_context()
        return None

    def is_window_valid(self, hwnd: int) -> bool:
        return hwnd == self.win.hwnd and self.win.valid

    def is_minimized(self, hwnd: int) -> bool:
        return hwnd == self.win.hwnd and self.win.minimized

    def get_extended_frame_bounds(self, hwnd: int) -> tuple[int, int, int, int] | None:
        if hwnd == self.win.hwnd:
            return self.win.bounds
        return None

    def get_monitor_work_area(self, hwnd: int) -> tuple[int, int, int, int] | None:
        return self.win.work_area


class _FakeUser32ForOcr:
    def __init__(self, win: _FakeWindowForOcr) -> None:
        self.win = win
        self.sent_inputs: list[int] = []
        self.cursor_moves: list[tuple[int, int]] = []
        self.key_events: list[int] = []

    def GetForegroundWindow(self) -> int:
        return self.win.hwnd

    def IsWindow(self, hwnd: int) -> bool:
        return hwnd == self.win.hwnd and self.win.valid

    def IsWindowVisible(self, hwnd: int) -> bool:
        return hwnd == self.win.hwnd and self.win.valid

    def IsIconic(self, hwnd: int) -> bool:
        return self.win.minimized

    def GetWindowTextLengthW(self, hwnd: int) -> int:
        return len(self.win.title) if hwnd == self.win.hwnd else 0

    def GetWindowTextW(self, hwnd: int, buf: Any, max_count: int) -> int:
        buf.value = self.win.title[: max_count - 1] if hwnd == self.win.hwnd else ""
        return len(buf.value)

    def SetForegroundWindow(self, _hwnd: int) -> bool:
        return True

    def SetCursorPos(self, x: int, y: int) -> bool:
        self.cursor_moves.append((x, y))
        return True

    def SendInput(self, count: int, _inputs: Any, _size: int) -> int:
        self.sent_inputs.append(count)
        return count


def test_ui_snapshot_auto_emits_ocr_on_chrome_only_and_sparse_with_include_ocr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ui_snapshot auto-emits o1..oN on chrome_only, and on sparse only when include_ocr=True."""
    import clea.tools.windows_os as wos

    wos._UI_REF_STORE.clear()
    try:
        win = _FakeWindowForOcr(hwnd=4242, title="Electron App", process_name="electron.exe")

        class _FakeUiaEngine:
            def __init__(self, coverage: str) -> None:
                self.coverage = coverage
                self.calls = 0

            def is_available(self) -> bool:
                return True

            def snapshot(self, **_kw: Any) -> dict[str, Any]:
                self.calls += 1
                elems = []
                by_ref = {}
                if self.coverage == "sparse":
                    elem = {
                        "ref": "e1",
                        "role": "button",
                        "name": "Close",
                        "value": None,
                        "enabled": True,
                        "focused": False,
                        "bounds": {"x": 850, "y": 110, "width": 30, "height": 20},
                        "center": {"cx": 865, "cy": 120},
                        "x": 865,
                        "y": 120,
                        "control_type": "Button",
                    }
                    elems.append(
                        {"ref": "e1", "role": "button", "name": "Close", "enabled": True}
                    )
                    by_ref["e1"] = elem
                return {
                    "ok": True,
                    "snapshot_id": f"snap_{self.calls}",
                    "hwnd": win.hwnd,
                    "window_title": win.title,
                    "elements": elems,
                    "elements_by_ref": by_ref,
                    "accessibility_coverage": self.coverage,
                    "content_element_count": 0 if self.coverage == "chrome_only" else 1,
                }

        class _FakeOcrBackend:
            def __init__(self) -> None:
                self.calls: list[int] = []

            def is_available(self) -> bool:
                return True

            def recognize_window(self, hwnd: int, *, max_lines: int = 80) -> OcrResult:
                self.calls.append(hwnd)
                return OcrResult(
                    ocr_available=True,
                    lines=[
                        OcrLine(text="Liked Songs", bbox=(140, 200, 260, 230), cx=200, cy=215),
                        OcrLine(text="Play", bbox=(300, 200, 360, 230), cx=330, cy=215),
                    ][:max_lines],
                    capture_bounds=win.bounds,
                    image_size=(800, 600),
                    language="en-US",
                )

        monkeypatch.setattr(
            wos,
            "_resolve_target_process_info",
            lambda **_kw: ("electron.exe", win.title, False),
        )

        # 1. chrome_only -> auto-emits o1..o2 even with include_ocr=False
        ocr_backend = _FakeOcrBackend()
        res_chrome = wos.ui_snapshot(
            uia_backend=_FakeUiaEngine("chrome_only"),  # type: ignore[arg-type]
            ocr_backend=ocr_backend,
            wake_accessibility_fn=lambda _h: False,
            _target_hwnd=win.hwnd,
        )
        assert res_chrome["ok"] is True
        assert res_chrome["accessibility_coverage"] == "chrome_only"
        assert res_chrome["ocr_element_count"] == 2
        assert res_chrome["ocr_available"] is True
        assert [el["ref"] for el in res_chrome["elements"]] == ["o1", "o2"]
        assert res_chrome["elements"][0]["role"] == "ocr_text"
        assert res_chrome["elements"][0]["text"] == "Liked Songs"
        assert "o1..o2" in res_chrome["hint"]
        assert "o1" in wos._UI_REF_STORE and "o2" in wos._UI_REF_STORE
        assert ocr_backend.calls == [4242]

        # 2. sparse with include_ocr=False -> does NOT run OCR
        ocr_sparse_off = _FakeOcrBackend()
        res_sparse_off = wos.ui_snapshot(
            include_ocr=False,
            uia_backend=_FakeUiaEngine("sparse"),  # type: ignore[arg-type]
            ocr_backend=ocr_sparse_off,
            _target_hwnd=win.hwnd,
        )
        assert res_sparse_off["accessibility_coverage"] == "sparse"
        assert "ocr_element_count" not in res_sparse_off
        assert [el["ref"] for el in res_sparse_off["elements"]] == ["e1"]
        assert ocr_sparse_off.calls == []

        # 3. sparse with include_ocr=True -> emits e1 plus o1..o2
        ocr_sparse_on = _FakeOcrBackend()
        res_sparse_on = wos.ui_snapshot(
            include_ocr=True,
            uia_backend=_FakeUiaEngine("sparse"),  # type: ignore[arg-type]
            ocr_backend=ocr_sparse_on,
            _target_hwnd=win.hwnd,
        )
        assert res_sparse_on["accessibility_coverage"] == "sparse"
        assert res_sparse_on["ocr_element_count"] == 2
        assert res_sparse_on["ocr_available"] is True
        assert [el["ref"] for el in res_sparse_on["elements"]] == ["e1", "o1", "o2"]
        assert ocr_sparse_on.calls == [4242]
    finally:
        wos._UI_REF_STORE.clear()


def test_ui_snapshot_wm_getobject_wake_up_probe_retries_once_on_chrome_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """chrome_only dispatches one WM_GETOBJECT wake-up probe and re-runs COM UIA snapshot once."""
    import clea.tools.windows_os as wos

    wos._UI_REF_STORE.clear()
    try:
        monkeypatch.setattr(
            wos,
            "_resolve_target_process_info",
            lambda **_kw: ("spotify.exe", "Spotify", False),
        )

        # Case A: wake probe awakens rich UIA tree -> re-run succeeds, OCR skipped
        snapshot_attempts = 0

        class _AwakeningUiaEngine:
            def is_available(self) -> bool:
                return True

            def snapshot(self, **_kw: Any) -> dict[str, Any]:
                nonlocal snapshot_attempts
                snapshot_attempts += 1
                if snapshot_attempts == 1:
                    return {
                        "ok": True,
                        "snapshot_id": "snap_1",
                        "hwnd": 7001,
                        "window_title": "Spotify",
                        "elements": [],
                        "elements_by_ref": {},
                        "accessibility_coverage": "chrome_only",
                        "content_element_count": 0,
                    }
                return {
                    "ok": True,
                    "snapshot_id": "snap_2",
                    "hwnd": 7001,
                    "window_title": "Spotify",
                    "elements": [{"ref": "e1", "role": "button", "name": "Play", "enabled": True}],
                    "elements_by_ref": {
                        "e1": {
                            "ref": "e1",
                            "role": "button",
                            "name": "Play",
                            "bounds": {"x": 200, "y": 500, "width": 40, "height": 40},
                            "center": {"cx": 220, "cy": 520},
                            "x": 220,
                            "y": 520,
                        }
                    },
                    "accessibility_coverage": "rich",
                    "content_element_count": 1,
                }

        wake_calls: list[int] = []
        ocr_calls: list[int] = []

        class _NeverCalledOcr:
            def is_available(self) -> bool:
                return True

            def recognize_window(self, hwnd: int, **_kw: Any) -> OcrResult:
                ocr_calls.append(hwnd)
                return OcrResult(ocr_available=True, lines=[])

        res_woken = wos.ui_snapshot(
            uia_backend=_AwakeningUiaEngine(),  # type: ignore[arg-type]
            ocr_backend=_NeverCalledOcr(),
            wake_accessibility_fn=lambda h: wake_calls.append(h) or True,
            _target_hwnd=7001,
        )
        assert wake_calls == [7001]
        assert snapshot_attempts == 2
        assert res_woken["accessibility_coverage"] == "rich"
        assert [el["ref"] for el in res_woken["elements"]] == ["e1"]
        assert ocr_calls == []

        # Case B: wake probe returns True but tree stays chrome_only -> only 1 retry, then OCR
        still_chrome_attempts = 0

        class _StubbornChromeUiaEngine:
            def is_available(self) -> bool:
                return True

            def snapshot(self, **_kw: Any) -> dict[str, Any]:
                nonlocal still_chrome_attempts
                still_chrome_attempts += 1
                return {
                    "ok": True,
                    "snapshot_id": f"stubborn_{still_chrome_attempts}",
                    "hwnd": 7002,
                    "window_title": "Canvas",
                    "elements": [],
                    "elements_by_ref": {},
                    "accessibility_coverage": "chrome_only",
                    "content_element_count": 0,
                }

        wake_calls_2: list[int] = []

        class _FallbackOcr:
            def is_available(self) -> bool:
                return True

            def recognize_window(self, hwnd: int, **_kw: Any) -> OcrResult:
                return OcrResult(
                    ocr_available=True,
                    lines=[OcrLine(text="Home", bbox=(120, 120, 180, 145), cx=150, cy=132)],
                    capture_bounds=(100, 100, 900, 700),
                )

        res_fallback = wos.ui_snapshot(
            uia_backend=_StubbornChromeUiaEngine(),  # type: ignore[arg-type]
            ocr_backend=_FallbackOcr(),
            wake_accessibility_fn=lambda h: wake_calls_2.append(h) or True,
            _target_hwnd=7002,
        )
        assert wake_calls_2 == [7002]
        assert still_chrome_attempts == 2
        assert res_fallback["ocr_element_count"] == 1
        assert res_fallback["elements"][0]["ref"] == "o1"
    finally:
        wos._UI_REF_STORE.clear()


def test_ui_act_ocr_ref_guarded_bounds_point_target_and_view_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guarded ui_act(ref='o#') enforces stale bounds, point target, and WindowViewFingerprint."""
    import clea.tools.windows_os as wos
    from clea.tools.view_fingerprint import WindowViewFingerprint, dhash_to_hex

    wos._UI_REF_STORE.clear()
    try:
        win = _FakeWindowForOcr(hwnd=5555, title="Custom App", bounds=(100, 100, 900, 700))
        focus_backend = _FakeFocusBackendForOcr(win)
        monkeypatch.setattr(
            wos,
            "_resolve_target_process_info",
            lambda **_kw: ("custom.exe", win.title, False),
        )

        class _ChromeOnlyUia:
            def is_available(self) -> bool:
                return True

            def snapshot(self, **_kw: Any) -> dict[str, Any]:
                return {
                    "ok": True,
                    "snapshot_id": "ocr_act_snap",
                    "hwnd": win.hwnd,
                    "window_title": win.title,
                    "elements": [],
                    "elements_by_ref": {},
                    "accessibility_coverage": "chrome_only",
                    "content_element_count": 0,
                }

        class _OcrStub:
            def __init__(self, line: OcrLine) -> None:
                self._line = line

            def is_available(self) -> bool:
                return True

            def recognize_window(self, _hwnd: int, **_kw: Any) -> OcrResult:
                return OcrResult(
                    ocr_available=True,
                    lines=[self._line],
                    capture_bounds=win.bounds,
                )

        def _populate_o1(line: OcrLine) -> None:
            wos.ui_snapshot(
                uia_backend=_ChromeOnlyUia(),  # type: ignore[arg-type]
                ocr_backend=_OcrStub(line),
                wake_accessibility_fn=lambda _h: False,
                _target_hwnd=win.hwnd,
            )

        # 1. Unsupported action ('set_value') on o1 raises ValueError
        _populate_o1(OcrLine(text="Search", bbox=(180, 190, 260, 220), cx=220, cy=205))
        with pytest.raises(ValueError, match="only 'click', 'double_click', and 'right_click'"):
            wos.ui_act("o1", "set_value", "lofi")

        # 2. Stale-bounds abort when window moved/resized by > 4 px
        u32_stale = _FakeUser32ForOcr(win)
        res_stale = wos.ui_act(
            "o1",
            "click",
            focus_backend=focus_backend,
            user32=u32_stale,
            window_bounds_fn=lambda _h: (125, 100, 925, 700),
            view_fingerprint_fn=lambda _h=None: WindowViewFingerprint(
                hwnd=win.hwnd, dhash_hex=dhash_to_hex(0x1111), heading="Home", source="injected"
            ),
        )
        assert res_stale["ok"] is False
        assert res_stale["status"] == "stale_ref"
        assert res_stale["stale_ref"] is True
        assert res_stale["reason"] == "window_bounds_changed"
        assert res_stale["goal_verified"] is False
        assert res_stale["verification_scope"] == "dispatch_only"
        assert u32_stale.sent_inputs == []
        assert wos._UI_REF_STORE.stale is True

        # 3. assert_point_targets_window aborts if OCR point lies outside target window bounds
        _populate_o1(OcrLine(text="OffEdge", bbox=(20, 20, 60, 40), cx=40, cy=30))
        u32_off = _FakeUser32ForOcr(win)
        res_off = wos.ui_act(
            "o1",
            "click",
            focus_backend=focus_backend,
            user32=u32_off,
            window_bounds_fn=lambda _h: win.bounds,
            view_fingerprint_fn=lambda _h=None: WindowViewFingerprint(
                hwnd=win.hwnd, dhash_hex=dhash_to_hex(0x1111), heading="Home", source="injected"
            ),
        )
        assert res_off["ok"] is False
        assert res_off["status"] == "aborted_precondition"
        assert res_off["reason"] == "target_point_outside_window"
        assert u32_off.sent_inputs == []

        # 4. Guarded click + WindowViewFingerprint before/after detects view_changed -> verified
        _populate_o1(OcrLine(text="Liked Songs", bbox=(180, 190, 280, 220), cx=230, cy=205))
        u32_ok = _FakeUser32ForOcr(win)
        fps = iter(
            [
                WindowViewFingerprint(
                    hwnd=win.hwnd, dhash_hex=dhash_to_hex(0x1111), heading="Home", source="injected"
                ),
                WindowViewFingerprint(
                    hwnd=win.hwnd,
                    dhash_hex=dhash_to_hex(0xFFFFFFFFFFFFFFFF0000000000000000),
                    heading="Liked Songs",
                    source="injected",
                ),
            ]
        )
        res_ok = wos.ui_act(
            "o1",
            "click",
            focus_backend=focus_backend,
            user32=u32_ok,
            window_bounds_fn=lambda _h: win.bounds,
            view_fingerprint_fn=lambda _h=None: next(fps),
            sleep_fn=lambda _s: None,
        )
        assert res_ok["ok"] is True
        assert res_ok["status"] == "completed"
        assert res_ok["method"] == "win32_click"
        assert res_ok["view_changed"] is True
        assert res_ok["goal_verified"] is True
        assert res_ok["verification_scope"] == "in_app_view"
        assert u32_ok.cursor_moves == [(230, 205)]
        assert len(u32_ok.sent_inputs) == 1
    finally:
        wos._UI_REF_STORE.clear()


def test_winrt_ocr_auto_downscales_oversized_bgra_and_preserves_physical_coords() -> None:
    """Oversized BGRA captures (> max_image_dimension) downscale in-memory with exact scaling."""
    captured_dims: list[tuple[int, int, int]] = []

    class _CappedEngine:
        max_image_dimension = 100
        recognizer_language = SimpleNamespace(language_tag="en-US")

        async def recognize_async(self, sb: Any) -> Any:
            # Word centered at (50, 25) in 100x50 downscaled bitmap -> midpoint of capture_bounds
            word = SimpleNamespace(
                bounding_rect=SimpleNamespace(x=40.0, y=20.0, width=20.0, height=10.0)
            )
            line = SimpleNamespace(text="Wide Banner", words=[word])
            return SimpleNamespace(lines=[line])

    class _CappedOcrEngineCls:
        max_image_dimension = 100

        @staticmethod
        def try_create_from_user_profile_languages() -> _CappedEngine:
            return _CappedEngine()

    class _RecordingSoftwareBitmap:
        @staticmethod
        def create_copy_from_buffer(
            buf: bytes,
            pixel_format: int,
            width: int,
            height: int,
            alpha_mode: int,
        ) -> Any:
            captured_dims.append((width, height, len(buf)))
            return SimpleNamespace(width=width, height=height, close=lambda: None)

    fake_modules = {
        "winrt.windows.media.ocr": SimpleNamespace(OcrEngine=_CappedOcrEngineCls),
        "winrt.windows.graphics.imaging": SimpleNamespace(
            SoftwareBitmap=_RecordingSoftwareBitmap,
            BitmapPixelFormat=SimpleNamespace(BGRA8=87),
            BitmapAlphaMode=SimpleNamespace(PREMULTIPLIED=0),
        ),
        "winrt.windows.globalization": SimpleNamespace(
            Language=lambda tag: SimpleNamespace(tag=tag)
        ),
    }

    backend = WinRTOcrBackend(module_loader=lambda name: fake_modules[name])
    raw_w, raw_h = 200, 100  # exceeds max_image_dimension=100
    raw_bgra = bytes([255]) * (raw_w * raw_h * 4)
    res = backend.recognize_bgra(
        raw_bgra,
        raw_w,
        raw_h,
        capture_bounds=(-1920, 0, -1520, 200),  # 400x200 physical window on left secondary monitor
    )

    assert res.ocr_available is True
    assert res.error is None
    assert captured_dims == [(100, 50, 100 * 50 * 4)]
    assert res.image_size == (100, 50)
    assert len(res.lines) == 1
    assert res.lines[0].text == "Wide Banner"
    # Center (50, 25) in 100x50 maps to exact center of (-1920, 0, -1520, 200) -> (-1720, 100)
    assert (res.lines[0].cx, res.lines[0].cy) == (-1720, 100)
    assert res.lines[0].bbox == (-1760, 80, -1680, 120)


def test_ui_act_ocr_ref_refresh_snapshot_target_state_and_batch_coords() -> None:
    """Verify ui_act refresh_snapshot keeps fresh store valid, target_state honest, batch exact."""
    import clea.tools.windows_os as wos
    from clea.tools.guards import classify_action_verification
    from clea.tools.view_fingerprint import WindowViewFingerprint, dhash_to_hex
    from clea.tools.vision import WindowInfo

    win = WindowInfo(
        hwnd=6060,
        title="Canvas Deck",
        process_name="canvas.exe",
        bounds=(0, 0, 1920, 1080),
    )

    wos._UI_REF_STORE.clear()
    try:
        # 1. refresh_snapshot=True with view_changed=True must NOT mark refreshed store stale
        wos._UI_REF_STORE.update(
            snapshot_id="snap_before",
            window_title=win.title,
            hwnd=win.hwnd,
            elements_by_ref={
                "o1": {
                    "ref": "o1",
                    "role": "ocr_text",
                    "name": "Settings",
                    "bounds": {"x": 100, "y": 100, "width": 80, "height": 24},
                    "center": {"cx": 140, "cy": 112},
                    "x": 140,
                    "y": 112,
                    "hwnd": win.hwnd,
                    "capture_bounds": [0, 0, 1920, 1080],
                }
            },
        )
        u32_ref = _FakeUser32ForOcr(win)
        fps = iter(
            [
                WindowViewFingerprint(
                    hwnd=win.hwnd, dhash_hex=dhash_to_hex(0x0), heading="Home", source="injected"
                ),
                WindowViewFingerprint(
                    hwnd=win.hwnd,
                    dhash_hex=dhash_to_hex(0xFFFFFFFFFFFFFFFF0000000000000000),
                    heading="Settings",
                    source="injected",
                ),
            ]
        )
        res_ref = wos.ui_act(
            "o1",
            "click",
            refresh_snapshot=True,
            user32=u32_ref,
            ui_snapshot_fn=lambda **_kw: {
                "ok": True,
                "snapshot_id": "snap_after",
                "window_title": win.title,
                "count": 1,
                "elements": [
                    {"ref": "o1", "role": "ocr_text", "name": "Audio", "x": 200, "y": 200}
                ],
            },
            view_fingerprint_fn=lambda _h=None: next(fps),
            sleep_fn=lambda _s: None,
        )
        assert res_ref["ok"] is True
        assert res_ref["view_changed"] is True
        assert res_ref["goal_verified"] is True
        assert res_ref["refs_stale"] is False
        assert wos._UI_REF_STORE.snapshot_id == "snap_after"
        assert wos._UI_REF_STORE.stale is False

        # 2. Pixel ref click with no view change keeps target_state.available=False (honest)
        wos._UI_REF_STORE.update(
            snapshot_id="snap_no_change",
            window_title=win.title,
            hwnd=win.hwnd,
            elements_by_ref={
                "o1": {
                    "ref": "o1",
                    "role": "ocr_text",
                    "name": "NoOp",
                    "bounds": {"x": 100, "y": 100, "width": 80, "height": 24},
                    "center": {"cx": 140, "cy": 112},
                    "x": 140,
                    "y": 112,
                    "hwnd": win.hwnd,
                    "capture_bounds": [0, 0, 1920, 1080],
                }
            },
        )
        same_fp = WindowViewFingerprint(
            hwnd=win.hwnd, dhash_hex=dhash_to_hex(0x1234), heading="Same", source="injected"
        )
        res_noop = wos.ui_act(
            "o1",
            "click",
            user32=_FakeUser32ForOcr(win),
            view_fingerprint_fn=lambda _h=None: same_fp,
            sleep_fn=lambda _s: None,
        )
        assert res_noop["target_state"]["available"] is False
        assert res_noop["goal_verified"] is False
        assert classify_action_verification("ui_act", result=res_noop) == ("dispatch_only", False)

        # 3. ui_batch clicking o1 uses physical screen coords even when normalized_1000 cached
        wos.set_last_screen_geometry(
            image_width=1000,
            image_height=500,
            screen_width=1920,
            screen_height=1080,
            virtual_left=0,
            virtual_top=0,
            dpi_scale=1.0,
            coord_space="normalized_1000",
            capture_bounds=(0, 0, 1920, 1080),
        )
        wos._UI_REF_STORE.update(
            snapshot_id="snap_batch",
            window_title=win.title,
            hwnd=win.hwnd,
            elements_by_ref={
                "o1": {
                    "ref": "o1",
                    "role": "ocr_text",
                    "name": "CenterButton",
                    "bounds": {"x": 940, "y": 520, "width": 40, "height": 40},
                    "center": {"cx": 960, "cy": 540},
                    "x": 960,
                    "y": 540,
                    "hwnd": win.hwnd,
                    "capture_bounds": [0, 0, 1920, 1080],
                },
                "o2": {
                    "ref": "o2",
                    "role": "ocr_text",
                    "name": "LeftMonitorButton",
                    "bounds": {"x": -980, "y": 520, "width": 40, "height": 40},
                    "center": {"cx": -960, "cy": 540},
                    "x": -960,
                    "y": 540,
                    "hwnd": win.hwnd,
                    "capture_bounds": [-1920, 0, 0, 1080],
                },
            },
        )
        wos._LAST_UI_SNAPSHOT = {
            "ok": True,
            "snapshot_id": "snap_batch",
            "window_title": win.title,
            "count": 2,
            "elements": list(wos._UI_REF_STORE.values()),
        }
        wos._LAST_UI_SNAPSHOT_TIME = 1e12
        u32_batch = _FakeUser32ForOcr(win)
        batch_res = wos.ui_batch(
            [
                {"op": "act", "ref": "o1", "action": "click"},
                {"op": "act", "ref": "o2", "action": "click"},
            ],
            user32=u32_batch,
            ui_snapshot_fn=lambda **_kw: wos._LAST_UI_SNAPSHOT,
            window_title_fn=lambda: win.title,
        )
        assert batch_res["ok"] is True
        assert u32_batch.cursor_moves == [(960, 540), (-960, 540)]
    finally:
        wos._UI_REF_STORE.clear()
        wos.clear_last_screen_geometry()


def test_ui_snapshot_wake_probe_targets_resolved_hwnd_and_returns_hwnd() -> None:
    """After WM_GETOBJECT wake-up, ui_snapshot re-queries resolved_hwnd and returns hwnd."""
    import clea.tools.windows_os as wos

    seen_hwnds: list[int] = []

    class _WakeComEngine:
        def is_available(self) -> bool:
            return True

        def snapshot(
            self,
            *,
            hwnd: int = 0,
            app_name: str | None = None,
            max_elements: int = 60,
            interactive_only: bool = False,
        ) -> dict[str, Any]:
            seen_hwnds.append(hwnd)
            if len(seen_hwnds) == 1:
                return {
                    "ok": True,
                    "source": "uia_com",
                    "snapshot_id": "snap_w1",
                    "hwnd": 8088,
                    "window_title": "LazyApp",
                    "accessibility_coverage": "chrome_only",
                    "content_element_count": 0,
                    "elements": [],
                    "elements_by_ref": {},
                }
            return {
                "ok": True,
                "source": "uia_com",
                "snapshot_id": "snap_w2",
                "hwnd": 8088,
                "window_title": "LazyApp",
                "accessibility_coverage": "rich",
                "content_element_count": 5,
                "elements": [{"ref": "e1", "role": "button", "name": "Play", "x": 50, "y": 50}],
                "elements_by_ref": {
                    "e1": {"ref": "e1", "role": "button", "name": "Play", "x": 50, "y": 50}
                },
            }

    wos._UI_REF_STORE.clear()
    try:
        res = wos.ui_snapshot(
            uia_backend=_WakeComEngine(),  # type: ignore[arg-type]
            wake_accessibility_fn=lambda h: h == 8088,
            user32=SimpleNamespace(),
            window_enumerator=lambda: [],
        )
        assert seen_hwnds == [0, 8088]
        assert res["hwnd"] == 8088
        assert res["accessibility_coverage"] == "rich"
    finally:
        wos._UI_REF_STORE.clear()


@pytest.mark.parametrize("second_hwnd_field", ["omit", None, 0])
def test_ui_snapshot_preserves_resolved_hwnd_for_ocr_when_post_wake_snapshot_omits_hwnd(
    second_hwnd_field: Any,
) -> None:
    """When hwnd=0 and post-wake COM snapshot omits/zeros hwnd, OCR still runs with prior hwnd."""
    import clea.tools.windows_os as wos
    from clea.tools.ocr_winrt import set_default_ocr_backend

    seen_com_hwnds: list[int] = []
    seen_ocr_hwnds: list[int] = []

    class _SecondOmitHwndComEngine:
        def is_available(self) -> bool:
            return True

        def snapshot(
            self,
            *,
            hwnd: int = 0,
            app_name: str | None = None,
            max_elements: int = 60,
            interactive_only: bool = False,
        ) -> dict[str, Any]:
            seen_com_hwnds.append(hwnd)
            if len(seen_com_hwnds) == 1:
                return {
                    "ok": True,
                    "source": "uia_com",
                    "snapshot_id": "snap_wake_1",
                    "hwnd": 8088,
                    "window_title": "CanvasApp",
                    "accessibility_coverage": "chrome_only",
                    "content_element_count": 0,
                    "elements": [],
                    "elements_by_ref": {},
                }
            second: dict[str, Any] = {
                "ok": True,
                "source": "uia_com",
                "snapshot_id": "snap_wake_2",
                "window_title": "CanvasApp",
                "accessibility_coverage": "chrome_only",
                "content_element_count": 0,
                "elements": [],
                "elements_by_ref": {},
            }
            if second_hwnd_field != "omit":
                second["hwnd"] = second_hwnd_field
            return second

    class _RecordingDefaultOcrBackend:
        def is_available(self) -> bool:
            return True

        def recognize_window(self, hwnd: int, *, max_lines: int = 80) -> OcrResult:
            seen_ocr_hwnds.append(hwnd)
            return OcrResult(
                ocr_available=True,
                capture_bounds=(100, 100, 900, 700),
                lines=[OcrLine(text="Search", bbox=(120, 130, 220, 160), cx=170, cy=145)],
            )

    wos._UI_REF_STORE.clear()
    set_default_ocr_backend(_RecordingDefaultOcrBackend())  # type: ignore[arg-type]
    try:
        res = wos.ui_snapshot(
            uia_backend=_SecondOmitHwndComEngine(),  # type: ignore[arg-type]
            wake_accessibility_fn=lambda h: h == 8088,
            user32=SimpleNamespace(),
            window_enumerator=lambda: [],
        )
        assert seen_com_hwnds == [0, 8088]
        assert seen_ocr_hwnds == [8088]
        assert res["hwnd"] == 8088
        assert res["ocr_available"] is True
        assert res["ocr_element_count"] == 1
        assert wos._UI_REF_STORE.hwnd == 8088
        o1 = wos._UI_REF_STORE.get("o1")
        assert o1 is not None
        assert o1["hwnd"] == 8088
        assert o1["text"] == "Search"
    finally:
        set_default_ocr_backend(None)
        wos._UI_REF_STORE.clear()


def test_winrt_ocr_backend_serializes_concurrent_recognize_bgra_and_slices_buffer() -> None:
    """Concurrent recognize_bgra calls serialize so WinRT OcrEngine never hits E_ABORT."""
    import concurrent.futures
    import threading
    import time

    in_flight = 0
    in_flight_lock = threading.Lock()
    overlap_detected = False
    seen_buffer_lengths: list[int] = []

    class _FakeBitmap:
        def __init__(self, buf_len: int) -> None:
            self.buf_len = buf_len
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class _FakeSoftwareBitmap:
        @staticmethod
        def create_copy_from_buffer(buf: bytes, *_a: Any) -> _FakeBitmap:
            seen_buffer_lengths.append(len(buf))
            return _FakeBitmap(len(buf))

    class _FakeOcrEngine:
        max_image_dimension = 10000
        recognizer_language = SimpleNamespace(language_tag="en-US")

        @classmethod
        def try_create_from_user_profile_languages(cls) -> _FakeOcrEngine:
            return cls()

        async def recognize_async(self, _sb: Any) -> Any:
            nonlocal in_flight, overlap_detected
            with in_flight_lock:
                in_flight += 1
                if in_flight > 1:
                    overlap_detected = True
                    in_flight -= 1
                    raise OSError(
                        "[WinError -2147467260] Another RecognizeAsync operation "
                        "is already running!"
                    )
            try:
                time.sleep(0.015)
                word = SimpleNamespace(
                    bounding_rect=SimpleNamespace(x=10.0, y=5.0, width=40.0, height=12.0)
                )
                line = SimpleNamespace(text="Play", words=[word])
                return SimpleNamespace(lines=[line])
            finally:
                with in_flight_lock:
                    in_flight -= 1

    fake_modules = {
        "winrt.windows.media.ocr": SimpleNamespace(OcrEngine=_FakeOcrEngine),
        "winrt.windows.graphics.imaging": SimpleNamespace(
            SoftwareBitmap=_FakeSoftwareBitmap,
            BitmapPixelFormat=SimpleNamespace(BGRA8=87),
            BitmapAlphaMode=SimpleNamespace(PREMULTIPLIED=0),
        ),
        "winrt.windows.globalization": SimpleNamespace(
            Language=lambda tag: SimpleNamespace(language_tag=tag)
        ),
    }

    backend = WinRTOcrBackend(module_loader=lambda name: fake_modules[name])
    try:
        # 20x10 BGRA = 800 bytes; pass 128 trailing garbage bytes to confirm slicing
        oversized = b"\xff" * (20 * 10 * 4 + 128)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            results = list(
                ex.map(
                    lambda _i: backend.recognize_bgra(
                        oversized, 20, 10, capture_bounds=(0, 0, 20, 10)
                    ),
                    range(6),
                )
            )
        assert overlap_detected is False
        assert all(r.ocr_available and r.error is None and len(r.lines) == 1 for r in results)
        assert seen_buffer_lengths == [800] * 6
    finally:
        backend.close()


@pytest.mark.asyncio
async def test_set_ui_snapshot_state_and_daemon_ui_act_for_ocr_refs(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """set_ui_snapshot_state keeps OCR metadata; daemon._handle_os_ui_act skips CDP on o#."""
    from clea.core.agent import AgentLoop
    from clea.core.daemon import CleaDaemon, _Connection
    from clea.core.protocol import OsUiActParams, OsUiActRequest, ResponseFrame, parse_frame
    from clea.memory.store import MemoryStore
    from clea.providers.base import LLMProvider, StreamChunk
    from clea.tools import windows_os as wos
    from clea.tools.guards import WindowContext
    from clea.tools.registry import AuditLogger, ToolRegistry
    from clea.tools.view_fingerprint import WindowViewFingerprint, dhash_to_hex

    # 1. set_ui_snapshot_state preserves OCR text, bbox, cx/cy (including 0), hwnd, capture_bounds
    wos.set_ui_snapshot_state(
        {
            "snapshot_id": "snap_ocr_meta",
            "window_title": "ElectronApp",
            "hwnd": 4242,
            "elements": [
                {
                    "ref": "o1",
                    "role": "ocr_text",
                    "name": "Home",
                    "text": "Home",
                    "bbox": [0, 200, 80, 230],
                    "cx": 0,
                    "cy": 215,
                    "hwnd": 4242,
                    "capture_bounds": [0, 0, 1000, 800],
                }
            ],
        }
    )
    try:
        _, _, snap_hwnd, entry = wos._UI_REF_STORE.resolve("o1")
        assert snap_hwnd == 4242
        assert entry["text"] == "Home"
        assert entry["bbox"] == [0, 200, 80, 230]
        assert entry["cx"] == 0
        assert entry["cy"] == 215
        assert entry["x"] == 0
        assert entry["y"] == 215
        assert entry["hwnd"] == 4242
        assert entry["capture_bounds"] == [0, 0, 1000, 800]
        assert entry["bounds"] == {"x": 0, "y": 200, "width": 80, "height": 30}

        # 2. ui_act fingerprints entry['hwnd'] (4242) even if before_fg_hwnd differs (1111)
        fp_seen_hwnds: list[int | None] = []
        clicked_coords: list[tuple[int, int]] = []

        class _DiffFgUser32:
            def __init__(self) -> None:
                self.cursor_moves: list[tuple[int, int]] = []

            def GetForegroundWindow(self) -> int:
                return 1111

            def SetForegroundWindow(self, _h: int) -> int:
                return 1

            def IsIconic(self, _h: int) -> int:
                return 0

            def SetCursorPos(self, x: int, y: int) -> int:
                self.cursor_moves.append((x, y))
                clicked_coords.append((x, y))
                return 1

            def SendInput(self, count: int, *_a: Any) -> int:
                return count

        fp_iter = iter(
            [
                WindowViewFingerprint(hwnd=4242, dhash_hex=dhash_to_hex(0x1111), heading="Home"),
                WindowViewFingerprint(
                    hwnd=4242,
                    dhash_hex=dhash_to_hex(0xFFFFFFFFFFFFFFFF0000000000000000),
                    heading="Search",
                ),
            ]
        )

        def _track_fp(hwnd: int | None = None) -> WindowViewFingerprint:
            fp_seen_hwnds.append(hwnd)
            return next(fp_iter)

        act_res = wos.ui_act(
            ref="o1",
            action="click",
            user32=_DiffFgUser32(),
            window_bounds_fn=lambda _h: (0, 0, 1000, 800),
            view_fingerprint_fn=_track_fp,
        )
        assert act_res["ok"] is True
        assert act_res["view_changed"] is True
        assert act_res["goal_verified"] is True
        assert fp_seen_hwnds[0] == 4242
        assert clicked_coords == [(0, 215)]
    finally:
        wos._UI_REF_STORE.clear()

    # 3. daemon._handle_os_ui_act passes view_fingerprint_fn and skips CDP for o# refs
    class _DummyProvider(LLMProvider):
        provider_name = "dummy"
        model_name = "dummy-model"

        async def stream_turn(self, messages: Any, tools: Any = None, **kwargs: Any):  # type: ignore[override]
            yield StreamChunk(text="ok")

    class _ChromeFocus:
        def get_foreground_hwnd(self) -> int:
            return 100

        def get_foreground_context(self) -> WindowContext:
            return WindowContext(
                hwnd=100,
                title="Chrome",
                process_name="chrome.exe",
                pid=100,
                bounds=(0, 0, 800, 600),
                work_area=(0, 0, 1920, 1040),
                minimized=False,
            )

    cdp_probes: list[str] = []

    class _TrackCdp:
        def get_active_page_state_sync(self, **_kw: Any) -> dict[str, Any]:
            cdp_probes.append("probed")
            return {"ok": False}

    monkeypatch.setattr("clea.tools.action_harness.get_default_cdp_bridge", lambda: _TrackCdp())
    received_kwargs: dict[str, Any] = {}

    def _spy_ui_act(
        ref: str,
        action: str,
        value: str | None = None,
        *,
        view_fingerprint_fn: Any = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        received_kwargs["view_fingerprint_fn"] = view_fingerprint_fn
        return {
            "ok": True,
            "status": "completed",
            "ref": ref,
            "action": action,
            "role": "ocr_text",
            "name": "Home",
            "method": "win32_click",
            "view_changed": False,
            "goal_verified": False,
            "verification_scope": "dispatch_only",
        }

    monkeypatch.setattr("clea.core.daemon.ui_act", _spy_ui_act)
    fp_calls: list[Any] = []
    reg = ToolRegistry(audit_logger=AuditLogger(tmp_path / "audit.jsonl"))
    daemon = CleaDaemon(
        agent=AgentLoop(provider=_DummyProvider(), registry=reg, memory=MemoryStore(tmp_path)),
        focus_backend=_ChromeFocus(),
        view_fingerprint_fn=lambda h=None: (
            fp_calls.append(h)
            or WindowViewFingerprint(hwnd=100, dhash_hex=dhash_to_hex(0x1111), heading="Chrome")
        ),
        view_settle_seconds=0.0,
    )

    class _FakeWS:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, payload: str) -> None:
            self.sent.append(payload)

    ws = _FakeWS()
    await daemon._handle_os_ui_act(
        _Connection(ws),  # type: ignore[arg-type]
        OsUiActRequest(params=OsUiActParams(ref="o1", action="click")),
    )
    resp = parse_frame(ws.sent[-1])
    assert isinstance(resp, ResponseFrame) and resp.ok is True
    assert received_kwargs["view_fingerprint_fn"] is daemon._view_fingerprint_fn
    assert cdp_probes == []
    assert fp_calls == []  # precomputed view_changed avoided redundant daemon fingerprint probes
    assert resp.result["goal_verified"] is False
    assert resp.result["view_changed"] is False


