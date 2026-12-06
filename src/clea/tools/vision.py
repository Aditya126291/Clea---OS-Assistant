"""Unified Screen and Window Vision tool (inspect_screen).

Supports inspecting the active window, background occluded windows via Win32
PrintWindow, fast UI Automation text probing, and recent clipboard image/text.
Ephemeral image artifacts are stored in <data_dir>/artifacts/ and pruned after 24 hours.
Multimodal image bytes are scoped strictly to the active turn without memory bloat.
"""

from __future__ import annotations

import contextlib
import ctypes
import io
import logging
import sys
import time
import uuid
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import numpy as np
from PIL import Image, ImageChops, ImageOps
from pydantic import BaseModel, Field

import clea.tools.windows_os as _windows_os
from clea.memory.store import default_data_dir
from clea.surfaces.voice.win32 import (
    _RECT,
    DWMWA_EXTENDED_FRAME_BOUNDS,
    get_dpi_scale_for_monitor,
    get_window_bounds,
    get_window_process_name,
    get_window_title,
    resolve_app_display_name,
)
from clea.tools.cdp_bridge import is_chromium_process
from clea.tools.clipboard import (
    IMAGE_EXTENSIONS,
    ClipboardService,
    get_default_clipboard_service,
)
from clea.tools.registry import RiskLevel, ToolRegistry
from clea.tools.subprocess_utils import run_powershell_hidden
from clea.tools.system_controls import format_window_layout_summary, inspect_window_layout
from clea.tools.uia_com import (
    NativeUiaComEngine,
    get_default_uia_com_engine,
    has_explicit_default_uia_com_engine,
)

_ORIG_INSPECT_WINDOW_LAYOUT = inspect_window_layout
_ORIG_GET_WINDOW_BOUNDS = get_window_bounds

logger = logging.getLogger(__name__)

# Win32 Constants for background capture & window filtering
PW_RENDERFULLCONTENT = 0x00000002
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
SRCCOPY_CAPTUREBLT = SRCCOPY | CAPTUREBLT
BI_RGB = 0
DIB_RGB_COLORS = 0
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
PROCESS_PER_MONITOR_DPI_AWARE = 2
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
MAX_VISION_DIMENSION = 1568
DEFAULT_PROBE_MAX_CHARS = 3000
CLIPBOARD_IMAGE_RECENCY_THRESHOLD_SECONDS = 10.0

_WNDENUMPROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    wintypes.BOOL, ctypes.c_void_p, wintypes.LPARAM
)


# ----------------------------------------------------------------- Data Models


class WindowInfo(BaseModel):
    """Ground-truth metadata for an enumerated or inspected top-level window."""

    hwnd: int
    title: str
    process_name: str
    app_name: str | None = None
    is_visible: bool = True
    bounds: tuple[int, int, int, int] | None = None


class WindowCapture(BaseModel):
    """Raw lossless image bytes and dimensions captured from a window."""

    png_bytes: bytes
    width: int
    height: int
    window_title: str | None = None
    process_name: str | None = None
    capture_bounds: tuple[int, int, int, int] | None = None


class BgraWindowCapture(BaseModel):
    """Raw top-down premultiplied BGRA pixel bytes and bounds captured from a window."""

    bgra_bytes: bytes
    width: int
    height: int
    capture_bounds: tuple[int, int, int, int]
    window_title: str | None = None
    process_name: str | None = None


class ScreenInspectionResult(BaseModel):
    """Structured outcome of an inspect_screen invocation."""

    status: Literal[
        "ok",
        "minimized",
        "not_found",
        "empty",
        "error",
        "non_interactive_desktop",
    ]
    source: (
        Literal["active_window", "background_window", "clipboard", "clipboard_text"]
        | str
        | None
    )
    window_title: str | None = None
    process_name: str | None = None
    hwnd: int | None = None
    capture_id: str | None = None
    capture_bounds: tuple[int, int, int, int] | None = None
    question: str | None = None
    dimensions: tuple[int, int] | None = None
    width: int | None = None
    height: int | None = None
    image_width: int | None = None
    image_height: int | None = None
    screen_width: int | None = None
    screen_height: int | None = None
    virtual_left: int | None = None
    virtual_top: int | None = None
    dpi_scale: float | None = None
    coord_space: str | None = None
    artifact_path: str | None = None
    uia_text: str | None = None
    text: str | None = None
    message: str | None = None
    os_window_geometry: str | None = None
    window_layout: dict[str, Any] | None = None
    attachment: dict[str, Any] | None = Field(default=None, exclude=True)

    def to_dict(self, include_attachment: bool = True) -> dict[str, Any]:
        """Return dict representation, optionally including ephemeral attachment bytes."""
        res: dict[str, Any] = {
            "status": self.status,
            "source": self.source,
            "window_title": self.window_title,
            "process_name": self.process_name,
            "question": self.question,
            "dimensions": self.dimensions,
            "width": self.width,
            "height": self.height,
            "artifact_path": self.artifact_path,
            "uia_text": self.uia_text,
            "text": self.text,
            "message": self.message,
        }
        for geom_key in (
            "hwnd",
            "capture_id",
            "capture_bounds",
            "image_width",
            "image_height",
            "screen_width",
            "screen_height",
            "virtual_left",
            "virtual_top",
            "dpi_scale",
            "coord_space",
        ):
            val = getattr(self, geom_key)
            if val is not None:
                res[geom_key] = val
        if self.os_window_geometry is not None:
            res["os_window_geometry"] = self.os_window_geometry
        if self.window_layout is not None:
            res["window_layout"] = self.window_layout
        if include_attachment and self.attachment is not None:
            res["attachment"] = self.attachment
        return res


# ---------------------------------------------------- Backend Protocol & Win32


@runtime_checkable
class ScreenVisionBackend(Protocol):
    """Protocol for discovering, probing, and capturing windows."""

    def get_foreground_window(self) -> WindowInfo | None:
        """Return metadata for the currently active foreground window."""
        ...

    def find_window(self, query: str) -> WindowInfo | None:
        """Find a top-level window matching title, process, or app name."""
        ...

    def is_minimized(self, hwnd: int) -> bool:
        """Return True if the target window is minimized / iconic."""
        ...

    def probe_uia_text(self, hwnd: int, max_chars: int = DEFAULT_PROBE_MAX_CHARS) -> str:
        """Extract readable control text from the window with a safety cap."""
        ...

    def capture_window_png(self, hwnd: int) -> WindowCapture:
        """Capture window pixels via PrintWindow into a cropped/capped PNG."""
        ...


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


def _try_load_windll(name: str) -> Any:
    """Load a Win32 DLL with use_last_error=True, returning None if unavailable."""
    if sys.platform != "win32":
        return None
    try:
        return ctypes.WinDLL(name, use_last_error=True)
    except OSError:
        return None


def _configure_win32_dlls(
    *,
    user32: Any = None,
    gdi32: Any = None,
    dwmapi: Any = None,
    kernel32: Any = None,
    shcore: Any = None,
) -> None:
    """Assign explicit 64-bit c_void_p ctypes signatures on real Win32 DLL objects."""
    if isinstance(user32, ctypes.CDLL):
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = ctypes.c_void_p

        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.IsWindowVisible.restype = wintypes.BOOL

        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.IsIconic.restype = wintypes.BOOL

        user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long

        user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL

        user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL

        user32.EnumChildWindows.argtypes = [ctypes.c_void_p, _WNDENUMPROC, wintypes.LPARAM]
        user32.EnumChildWindows.restype = wintypes.BOOL

        user32.GetDC.argtypes = [ctypes.c_void_p]
        user32.GetDC.restype = ctypes.c_void_p

        user32.GetWindowDC.argtypes = [ctypes.c_void_p]
        user32.GetWindowDC.restype = ctypes.c_void_p

        user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.ReleaseDC.restype = ctypes.c_int

        user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
        user32.PrintWindow.restype = wintypes.BOOL

        user32.SendMessageTimeoutW.argtypes = [
            ctypes.c_void_p,
            wintypes.UINT,
            ctypes.c_size_t,
            ctypes.c_void_p,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        user32.SendMessageTimeoutW.restype = ctypes.c_size_t

        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL

        if hasattr(user32, "SetProcessDPIAware"):
            user32.SetProcessDPIAware.argtypes = []
            user32.SetProcessDPIAware.restype = wintypes.BOOL

        if hasattr(user32, "GetThreadDesktop"):
            user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
            user32.GetThreadDesktop.restype = ctypes.c_void_p

        if hasattr(user32, "GetUserObjectInformationW"):
            user32.GetUserObjectInformationW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
            ]
            user32.GetUserObjectInformationW.restype = wintypes.BOOL

    if isinstance(gdi32, ctypes.CDLL):
        gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        gdi32.CreateCompatibleDC.restype = ctypes.c_void_p

        gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p

        gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gdi32.SelectObject.restype = ctypes.c_void_p

        gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi32.DeleteObject.restype = wintypes.BOOL

        gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
        gdi32.DeleteDC.restype = wintypes.BOOL

        gdi32.BitBlt.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        ]
        gdi32.BitBlt.restype = wintypes.BOOL

        gdi32.GetDIBits.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.UINT,
        ]
        gdi32.GetDIBits.restype = ctypes.c_int

    if isinstance(dwmapi, ctypes.CDLL) and hasattr(dwmapi, "DwmGetWindowAttribute"):
        dwmapi.DwmGetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    if isinstance(kernel32, ctypes.CDLL):
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = ctypes.c_void_p

        if hasattr(kernel32, "QueryFullProcessImageNameW"):
            kernel32.QueryFullProcessImageNameW.argtypes = [
                ctypes.c_void_p,
                wintypes.DWORD,
                wintypes.LPWSTR,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = wintypes.BOOL

    if isinstance(shcore, ctypes.CDLL) and hasattr(shcore, "SetProcessDpiAwareness"):
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long


def _enable_dpi_awareness(user32: Any = None, shcore: Any = None) -> bool:
    """Enable Per-Monitor V2 DPI awareness safely, tolerating already-initialized state."""
    if user32 is not None and hasattr(user32, "SetProcessDpiAwarenessContext"):
        try:
            if hasattr(ctypes, "set_last_error"):
                ctypes.set_last_error(0)
            res = user32.SetProcessDpiAwarenessContext(
                ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
            )
            if res or (hasattr(ctypes, "get_last_error") and ctypes.get_last_error() == 5):
                return True
        except Exception as exc:
            logger.debug("SetProcessDpiAwarenessContext failed: %s", exc)

    if shcore is not None and hasattr(shcore, "SetProcessDpiAwareness"):
        try:
            hr = shcore.SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE)
            if hr in (0, 0x80070005, -2147024891):
                return True
        except OSError as exc:
            if getattr(exc, "winerror", None) in (-2147024891, 0x80070005):
                return True
            logger.debug("shcore.SetProcessDpiAwareness failed: %s", exc)
        except Exception as exc:
            logger.debug("shcore.SetProcessDpiAwareness failed: %s", exc)

    if user32 is not None and hasattr(user32, "SetProcessDPIAware"):
        try:
            return bool(user32.SetProcessDPIAware())
        except Exception as exc:
            logger.debug("SetProcessDPIAware failed: %s", exc)

    return False


def _is_all_zero_buffer(raw_bytes: bytes) -> bool:
    """Return True when raw pixel buffer is non-empty and completely zeroed."""
    return bool(raw_bytes) and raw_bytes.count(0) == len(raw_bytes)


def _promote_bgrx_alpha_if_needed(img: Image.Image) -> Image.Image:
    """Promote all-zero-alpha BGRX or mixed DWM+GDI zero-alpha frames to opaque RGBA.

    Valid premultiplied BGRA frames from DWM never contain pixels with A == 0 and non-zero
    RGB channels; presence of all-zero alpha or RGB>0 on A==0 indicates GDI-cleared alpha.
    """
    if img.mode != "RGBA":
        return img.convert("RGBA")
    r, g, b, a = img.split()
    a_min, a_max = a.getextrema()
    if a_min > 0:
        return img
    if a_max == 0:
        return img.convert("RGB").convert("RGBA")
    rgb_max = ImageChops.lighter(ImageChops.lighter(r, g), b)
    zero_alpha_mask = a.point(lambda v: 255 if v == 0 else 0)
    if ImageChops.darker(rgb_max, zero_alpha_mask).getextrema()[1] > 0:
        return img.convert("RGB").convert("RGBA")
    return img


def _promote_bgra_alpha_bytes(
    raw_bytes: bytes,
    full_w: int,
    full_h: int,
    crop_box: tuple[int, int, int, int] | None = None,
) -> tuple[bytes, int, int]:
    """Crop top-down 32-bit BGRA bytes and promote GDI-cleared alpha to opaque 255 in-memory."""
    arr = np.frombuffer(raw_bytes, dtype=np.uint8).reshape((full_h, full_w, 4))
    cropped = False
    if crop_box is not None:
        crop_x, crop_y, crop_x2, crop_y2 = crop_box
        arr = arr[crop_y:crop_y2, crop_x:crop_x2]
        cropped = True

    height, width = int(arr.shape[0]), int(arr.shape[1])
    if height == 0 or width == 0:
        return b"", width, height
    alpha = arr[:, :, 3]
    promote = False
    if int(alpha.min()) == 0:
        if int(alpha.max()) == 0 or bool(np.any((alpha == 0) & (arr[:, :, :3].max(axis=2) > 0))):
            promote = True

    if not cropped and not promote:
        return raw_bytes, width, height
    if promote:
        arr = arr.copy()
        arr[:, :, 3] = 255
    return arr.tobytes(), width, height


def _extract_dib_bytes(
    gdi32: Any,
    mem_dc: Any,
    h_bitmap: Any,
    width: int,
    height: int,
    hwnd: int,
) -> bytes:
    """Extract top-down 32-bit BI_RGB pixel bytes from an HBITMAP via GetDIBits."""
    bmi = _BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = width
    bmi.bmiHeader.biHeight = -height
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB

    buf = ctypes.create_string_buffer(width * height * 4)
    lines = gdi32.GetDIBits(
        mem_dc,
        h_bitmap,
        0,
        height,
        buf,
        ctypes.byref(bmi),
        DIB_RGB_COLORS,
    )
    if lines == 0:
        raise RuntimeError(f"GetDIBits failed to retrieve bitmap pixels for HWND {hwnd}")
    if lines != height:
        logger.warning("GetDIBits returned %d lines out of %d for HWND %s", lines, height, hwnd)
    return buf.raw


class Win32ScreenVisionBackend:
    """Win32 ctypes implementation for non-stealing occluded capture and UIA text probe."""

    def __init__(
        self,
        user32: Any = None,
        gdi32: Any = None,
        dwmapi: Any = None,
        kernel32: Any = None,
        shcore: Any = None,
        uia_backend: NativeUiaComEngine | None = None,
    ) -> None:
        self._uia_backend = uia_backend
        if sys.platform == "win32":
            self._user32 = user32 if user32 is not None else _try_load_windll("user32")
            self._gdi32 = gdi32 if gdi32 is not None else _try_load_windll("gdi32")
            self._dwmapi = dwmapi if dwmapi is not None else _try_load_windll("dwmapi")
            self._kernel32 = kernel32 if kernel32 is not None else _try_load_windll("kernel32")
            self._shcore = shcore if shcore is not None else _try_load_windll("shcore")
        else:
            self._user32 = user32
            self._gdi32 = gdi32
            self._dwmapi = dwmapi
            self._kernel32 = kernel32
            self._shcore = shcore

        _configure_win32_dlls(
            user32=self._user32,
            gdi32=self._gdi32,
            dwmapi=self._dwmapi,
            kernel32=self._kernel32,
            shcore=self._shcore,
        )
        if isinstance(self._user32, ctypes.CDLL):
            _enable_dpi_awareness(user32=self._user32, shcore=self._shcore)

    def is_minimized(self, hwnd: int) -> bool:
        """Check user32.IsIconic(hwnd)."""
        if not self._user32 or not hasattr(self._user32, "IsIconic") or not hwnd:
            return False
        try:
            res = self._user32.IsIconic(hwnd)
            return bool(res)
        except Exception:
            return False

    def get_foreground_window(self) -> WindowInfo | None:
        """Resolve the active foreground window."""
        if not self._user32 or not hasattr(self._user32, "GetForegroundWindow"):
            return None
        raw_hwnd = self._user32.GetForegroundWindow()
        if not raw_hwnd:
            return None
        hwnd = int(raw_hwnd)
        if hasattr(self._user32, "IsWindowVisible") and not self._user32.IsWindowVisible(hwnd):
            return None
        title = get_window_title(hwnd)
        proc_name = get_window_process_name(hwnd)
        app_name = resolve_app_display_name(proc_name, title)
        bounds = get_window_bounds(hwnd)
        return WindowInfo(
            hwnd=hwnd,
            title=title,
            process_name=proc_name,
            app_name=app_name,
            is_visible=True,
            bounds=bounds,
        )

    def find_window(self, query: str) -> WindowInfo | None:
        """Enumerate visible windows and match against process name, title, or app name."""
        if not self._user32 or not hasattr(self._user32, "EnumWindows"):
            return None
        q = (query or "").strip().lower().strip("'\"")
        if not q:
            return None
        q_stem = q[:-4] if q.endswith(".exe") else q

        # Resolve known desktop app aliases (e.g. 'vscode'/'vs code' -> Code.exe)
        alias_procs: set[str] = set()
        alias_titles: set[str] = set()
        canonical_app = _windows_os._APP_ALIASES.get(q) or _windows_os._APP_ALIASES.get(q_stem)
        if canonical_app:
            spec = _windows_os._KNOWN_APPS.get(canonical_app)
            if spec is not None:
                alias_procs.update(p.lower() for p in spec.process_names)
                alias_titles.update(t.lower() for t in spec.title_substrings)

        candidates: list[tuple[int, WindowInfo, bool, bool, int]] = []

        def enum_proc(raw_hwnd: int, _lparam: int) -> bool:
            if not raw_hwnd:
                return True
            hwnd = int(raw_hwnd)
            if not self._user32.IsWindowVisible(hwnd):
                return True

            # Skip tool windows without titles
            if hasattr(self._user32, "GetWindowLongW"):
                ex_style = self._user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                if ex_style & WS_EX_TOOLWINDOW:
                    t = get_window_title(hwnd)
                    if not t:
                        return True

            rect = _RECT()
            if hasattr(self._user32, "GetWindowRect"):
                if self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    if rect.right <= rect.left or rect.bottom <= rect.top:
                        return True

            title = get_window_title(hwnd)
            proc = get_window_process_name(hwnd)
            app = resolve_app_display_name(proc, title)
            t_lower = title.lower()
            p_lower = proc.lower()
            p_stem = p_lower[:-4] if p_lower.endswith(".exe") else p_lower
            a_lower = app.lower() if app and app != "Unknown application" else ""

            matched = False
            priority = 0
            if (
                q == p_stem
                or q == p_lower
                or q_stem == p_stem
                or (alias_procs and p_lower in alias_procs)
            ):
                matched = True
                priority = 4
            elif (a_lower and q == a_lower) or (
                alias_titles
                and any(sub in t_lower or (a_lower and sub in a_lower) for sub in alias_titles)
            ):
                matched = True
                priority = 3
            elif q in p_lower or q in p_stem or q_stem in p_stem:
                matched = True
                priority = 2
            elif q in t_lower or (a_lower and q in a_lower):
                matched = True
                priority = 1

            if matched:
                minimized = self.is_minimized(hwnd)
                has_title = bool(title.strip())
                rect_bounds: tuple[int, int, int, int] | None = (
                    (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
                    if rect.right > rect.left and rect.bottom > rect.top
                    else None
                )
                bounds: tuple[int, int, int, int] | None = None
                if get_window_bounds is not _ORIG_GET_WINDOW_BOUNDS or isinstance(
                    self._user32, ctypes.CDLL
                ):
                    with contextlib.suppress(Exception):
                        bounds = get_window_bounds(hwnd)
                if (
                    bounds is None
                    and self._dwmapi is not None
                    and hasattr(self._dwmapi, "DwmGetWindowAttribute")
                ):
                    dwm_rect = _RECT()
                    with contextlib.suppress(Exception):
                        hr = self._dwmapi.DwmGetWindowAttribute(
                            hwnd,
                            DWMWA_EXTENDED_FRAME_BOUNDS,
                            ctypes.byref(dwm_rect),
                            ctypes.sizeof(dwm_rect),
                        )
                        if (
                            hr == 0
                            and dwm_rect.right > dwm_rect.left
                            and dwm_rect.bottom > dwm_rect.top
                        ):
                            bounds = (
                                int(dwm_rect.left),
                                int(dwm_rect.top),
                                int(dwm_rect.right),
                                int(dwm_rect.bottom),
                            )
                if bounds is None:
                    bounds = rect_bounds
                win_info = WindowInfo(
                    hwnd=hwnd,
                    title=title,
                    process_name=proc,
                    app_name=app,
                    is_visible=True,
                    bounds=bounds,
                )
                candidates.append((hwnd, win_info, minimized, has_title, priority))

            return True

        cb = _WNDENUMPROC(enum_proc)
        try:
            self._user32.EnumWindows(cb, 0)
        except Exception as exc:
            logger.debug("EnumWindows failed in find_window: %s", exc)

        if not candidates:
            return None

        # Sort: prefer non-minimized, then titled over untitled helpers, then highest match priority
        candidates.sort(key=lambda c: (0 if not c[2] else 1, 0 if c[3] else 1, -c[4]))
        return candidates[0][1]

    def _capture_cropped_bgra(self, hwnd: int) -> BgraWindowCapture:
        """Capture window pixels via PrintWindow/BitBlt, crop DWM borders, and fix BGRX alpha."""
        if not self._user32 or not self._gdi32:
            raise RuntimeError("Win32 user32/gdi32 not available for screen vision.")

        title = ""
        proc_name = "<unknown>"
        with contextlib.suppress(OSError):
            title = get_window_title(hwnd)
        with contextlib.suppress(OSError):
            proc_name = get_window_process_name(hwnd)

        # 1. Full window bounds from GetWindowRect
        win_rect = _RECT()
        if not self._user32.GetWindowRect(hwnd, ctypes.byref(win_rect)):
            raise RuntimeError(f"Failed to get window rect for HWND {hwnd}")

        full_w = win_rect.right - win_rect.left
        full_h = win_rect.bottom - win_rect.top
        if full_w <= 0 or full_h <= 0:
            raise RuntimeError(f"Window HWND {hwnd} has invalid zero or negative dimensions")

        # 2. Visible frame bounds from DwmGetWindowAttribute to crop drop shadows
        dwm_rect = _RECT()
        obtained_dwm = False
        if self._dwmapi and hasattr(self._dwmapi, "DwmGetWindowAttribute"):
            hr = self._dwmapi.DwmGetWindowAttribute(
                hwnd,
                DWMWA_EXTENDED_FRAME_BOUNDS,
                ctypes.byref(dwm_rect),
                ctypes.sizeof(dwm_rect),
            )
            if hr == 0 and dwm_rect.right > dwm_rect.left and dwm_rect.bottom > dwm_rect.top:
                obtained_dwm = True

        # 3. Create compatible memory DC and bitmap
        hdc_screen = self._user32.GetDC(0)
        if not hdc_screen:
            raise RuntimeError("Failed to get screen DC")
        mem_dc = self._gdi32.CreateCompatibleDC(hdc_screen)
        if not mem_dc:
            self._user32.ReleaseDC(0, hdc_screen)
            raise RuntimeError("Failed to create memory DC")
        h_bitmap = self._gdi32.CreateCompatibleBitmap(hdc_screen, full_w, full_h)
        if not h_bitmap:
            self._gdi32.DeleteDC(mem_dc)
            self._user32.ReleaseDC(0, hdc_screen)
            raise RuntimeError("Failed to create compatible bitmap")
        old_bmp = self._gdi32.SelectObject(mem_dc, h_bitmap)
        bitmap_selected = True

        def _ensure_selected() -> None:
            nonlocal old_bmp, bitmap_selected
            if not bitmap_selected:
                old_bmp = self._gdi32.SelectObject(mem_dc, h_bitmap)
                bitmap_selected = True

        def _read_dib() -> bytes:
            # Per MSDN GetDIBits remarks, h_bitmap must not be selected into any DC.
            nonlocal bitmap_selected
            if bitmap_selected and old_bmp:
                self._gdi32.SelectObject(mem_dc, old_bmp)
                bitmap_selected = False
            return _extract_dib_bytes(self._gdi32, hdc_screen, h_bitmap, full_w, full_h, hwnd)

        captured = False
        raw_bytes: bytes | None = None
        try:
            # PW_RENDERFULLCONTENT (0x00000002) allows capturing occluded/background windows
            res = self._user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)
            if not res:
                res = self._user32.PrintWindow(hwnd, mem_dc, 0)
            captured = bool(res)
            if captured:
                raw_bytes = _read_dib()

            fg = (
                self._user32.GetForegroundWindow()
                if hasattr(self._user32, "GetForegroundWindow")
                else None
            )
            is_foreground = isinstance(fg, int) and not isinstance(fg, bool) and fg == int(hwnd)

            # Fallback for active foreground window when PrintWindow failed or returned zero buffer
            need_fg_fallback = not captured or (
                raw_bytes is not None and _is_all_zero_buffer(raw_bytes)
            )
            if need_fg_fallback and is_foreground:
                blt_ok = False
                if hasattr(self._user32, "GetWindowDC"):
                    hdc_win = self._user32.GetWindowDC(hwnd)
                    if hdc_win:
                        try:
                            _ensure_selected()
                            blt_ok = bool(
                                self._gdi32.BitBlt(
                                    mem_dc,
                                    0,
                                    0,
                                    full_w,
                                    full_h,
                                    hdc_win,
                                    0,
                                    0,
                                    SRCCOPY_CAPTUREBLT,
                                )
                            )
                        finally:
                            if hasattr(self._user32, "ReleaseDC"):
                                self._user32.ReleaseDC(hwnd, hdc_win)
                if blt_ok:
                    captured = True
                    raw_bytes = _read_dib()
                if not blt_ok or (raw_bytes is not None and _is_all_zero_buffer(raw_bytes)):
                    _ensure_selected()
                    screen_blt_ok = bool(
                        self._gdi32.BitBlt(
                            mem_dc,
                            0,
                            0,
                            full_w,
                            full_h,
                            hdc_screen,
                            win_rect.left,
                            win_rect.top,
                            SRCCOPY_CAPTUREBLT,
                        )
                    )
                    if screen_blt_ok:
                        captured = True
                        raw_bytes = _read_dib()

            if not captured or raw_bytes is None:
                raise RuntimeError(f"PrintWindow failed to capture pixels for HWND {hwnd}")
        finally:
            if bitmap_selected and old_bmp:
                self._gdi32.SelectObject(mem_dc, old_bmp)
            self._gdi32.DeleteObject(h_bitmap)
            self._gdi32.DeleteDC(mem_dc)
            self._user32.ReleaseDC(0, hdc_screen)

        # 4. Crop invisible 7-8px drop-shadow margins if DWM bounds are valid sub-rectangle
        effective_capture_bounds: tuple[int, int, int, int] = (
            int(win_rect.left),
            int(win_rect.top),
            int(win_rect.right),
            int(win_rect.bottom),
        )
        crop_box: tuple[int, int, int, int] | None = None
        if obtained_dwm:
            crop_w = dwm_rect.right - dwm_rect.left
            crop_h = dwm_rect.bottom - dwm_rect.top
            if 0 < crop_w <= full_w and 0 < crop_h <= full_h:
                crop_x = max(0, min(full_w, dwm_rect.left - win_rect.left))
                crop_y = max(0, min(full_h, dwm_rect.top - win_rect.top))
                crop_x2 = max(crop_x, min(full_w, dwm_rect.right - win_rect.left))
                crop_y2 = max(crop_y, min(full_h, dwm_rect.bottom - win_rect.top))
                if (
                    crop_x2 > crop_x
                    and crop_y2 > crop_y
                    and (crop_x > 0 or crop_y > 0 or crop_x2 < full_w or crop_y2 < full_h)
                ):
                    crop_box = (crop_x, crop_y, crop_x2, crop_y2)
                    effective_capture_bounds = (
                        int(win_rect.left + crop_x),
                        int(win_rect.top + crop_y),
                        int(win_rect.left + crop_x2),
                        int(win_rect.top + crop_y2),
                    )

        # 5. Crop and promote GDI-cleared BGRX alpha to opaque 255 in-memory without PNG/PIL
        bgra_bytes, out_w, out_h = _promote_bgra_alpha_bytes(
            raw_bytes,
            full_w,
            full_h,
            crop_box=crop_box,
        )
        return BgraWindowCapture(
            bgra_bytes=bgra_bytes,
            width=out_w,
            height=out_h,
            capture_bounds=effective_capture_bounds,
            window_title=title,
            process_name=proc_name,
        )

    def capture_window_bgra(self, hwnd: int) -> BgraWindowCapture:
        """Capture top-down premultiplied BGRA bytes cropped to DWM bounds without PNG coding."""
        return self._capture_cropped_bgra(hwnd)

    def capture_window_png(self, hwnd: int) -> WindowCapture:
        """Capture window via PrintWindow(PW_RENDERFULLCONTENT), crop DWM borders, downscale."""
        bgra_cap = self._capture_cropped_bgra(hwnd)
        img = Image.frombuffer(
            "RGBA",
            (bgra_cap.width, bgra_cap.height),
            bgra_cap.bgra_bytes,
            "raw",
            "BGRA",
            0,
            1,
        ).copy()

        # Downscale proportionally only if max(width, height) > 1568
        w, h = img.size
        longest = max(w, h)
        if longest > MAX_VISION_DIMENSION:
            scale = float(MAX_VISION_DIMENSION) / float(longest)
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            resample = getattr(Image, "Resampling", Image).LANCZOS
            img = img.resize((new_w, new_h), resample=resample)

        # Encode lossless PNG
        out_buf = io.BytesIO()
        img.save(out_buf, format="PNG")
        png_bytes = out_buf.getvalue()

        return WindowCapture(
            png_bytes=png_bytes,
            width=img.width,
            height=img.height,
            window_title=bgra_cap.window_title,
            process_name=bgra_cap.process_name,
            capture_bounds=bgra_cap.capture_bounds,
        )

    def probe_uia_text(self, hwnd: int, max_chars: int = DEFAULT_PROBE_MAX_CHARS) -> str:
        """Fast bounded UIA text probe extracting readable text controls under hwnd."""
        if not hwnd:
            return ""

        # Chromium UIA Guard: never invoke UIA traversal on chrome/msedge/brave
        # (prevents 1.5s-5s hangs and Chrome sticky UIA mode activation).
        with contextlib.suppress(Exception):
            proc_name = get_window_process_name(hwnd)
            if is_chromium_process(proc_name):
                return ""

        # 0. Primary path: in-process native Win32 COM UIA engine (zero PowerShell overhead)
        com_probed = False
        com_engine: NativeUiaComEngine | None = self._uia_backend
        if com_engine is None and (
            has_explicit_default_uia_com_engine()
            or (sys.platform == "win32" and _is_module_available("comtypes"))
        ):
            com_engine = get_default_uia_com_engine()
        if com_engine is not None:
            try:
                if com_engine.is_available():
                    com_text = com_engine.probe_text(hwnd, max_chars=max_chars)
                    com_probed = True
                    if com_text and com_text.strip():
                        return com_text.strip()[:max_chars]
            except Exception as exc:
                logger.debug("In-process COM UIA probe failed, falling back: %s", exc)

        # 1. Try uiautomation or pywinauto if installed (only when COM UIA did not already probe)
        if not com_probed:
            for mod_name in ("uiautomation", "pywinauto"):
                if mod_name in sys.modules or _is_module_available(mod_name):
                    try:
                        if mod_name == "uiautomation":
                            import uiautomation as auto

                            control = auto.ControlFromHandle(hwnd)
                            if control:
                                lines: list[str] = []
                                total_len = 0
                                for item, _depth in auto.WalkTree(control, maxDepth=4):
                                    name = getattr(item, "Name", None) or ""
                                    if name and name not in lines:
                                        lines.append(name)
                                        total_len += len(name)
                                        if total_len >= max_chars or len(lines) >= 40:
                                            break
                                if lines:
                                    return "\n".join(lines)[:max_chars]
                        elif mod_name == "pywinauto":
                            from pywinauto import Application

                            app = Application().connect(handle=hwnd)
                            win = app.window(handle=hwnd)
                            raw_texts = win.texts()
                            lines = [t.strip() for t in raw_texts if t and t.strip()]
                            if lines:
                                return "\n".join(lines)[:max_chars]
                    except Exception as exc:
                        logger.debug("Module %s UIA probe failed: %s", mod_name, exc)

            # 2. Bounded PowerShell UIAutomationClient TreeWalker + CacheRequest fallback
            ps_script = (
                f"Add-Type -AssemblyName UIAutomationClient; "
                f"Add-Type -AssemblyName UIAutomationTypes; "
                f"$win = [System.Windows.Automation.AutomationElement]::FromHandle("
                f"[IntPtr]{hwnd}); "
                f"if ($win -eq $null) {{ exit 0 }}; "
                f"$ctAllowed = @('Text','Edit','Document'); "
                f"$uiaCacheReq = New-Object System.Windows.Automation.CacheRequest; "
                f"$uiaCacheReq.TreeScope = [System.Windows.Automation.TreeScope]::Element; "
                "$uiaCacheReq.Add([System.Windows.Automation.AutomationElement]::NameProperty); "
                "$uiaCacheReq.Add("
                "[System.Windows.Automation.AutomationElement]::ControlTypeProperty); "
                "$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker; "
                "$queue = New-Object System.Collections.ArrayList; "
                "[void]$queue.Add(@($win, 0)); "
                "$qi = 0; $visited = 0; $maxDepth = 6; $maxNodes = 120; "
                "$txts = New-Object System.Collections.ArrayList; "
                "while ($qi -lt $queue.Count -and $visited -lt $maxNodes "
                "-and $txts.Count -lt 40) { "
                "  $entry = $queue[$qi]; $qi++; "
                "  $node = $entry[0]; $depth = [int]$entry[1]; "
                "  if ($node -eq $null) { continue }; "
                "  $visited++; "
                "  if ($depth -gt 0) { "
                "    try { "
                "      $ctRaw = [string]$node.Cached.ControlType.ProgrammaticName; "
                "      $ct = ($ctRaw -replace '^ControlType\\.', ''); "
                "      if ($ctAllowed -contains $ct) { "
                "        $n = [string]$node.Cached.Name; "
                "        if (-not [string]::IsNullOrWhiteSpace($n) -and -not $txts.Contains($n)) { "
                "          [void]$txts.Add($n) "
                "        } "
                "      } "
                "    } catch {} "
                "  }; "
                "  if ($depth -lt $maxDepth) { "
                "    $child = try { $walker.GetFirstChild($node, $uiaCacheReq) } catch { $null }; "
                "    while ($child -ne $null -and ($visited + $queue.Count - $qi) -lt $maxNodes) { "
                "      [void]$queue.Add(@($child, ($depth + 1))); "
                "      $child = try { "
                "        $walker.GetNextSibling($child, $uiaCacheReq) "
                "      } catch { $null } "
                "    } "
                "  } "
                "}; "
                "$txts -join [Environment]::NewLine"
            )
            try:
                res = run_powershell_hidden(
                    ps_script,
                    timeout=2.5,
                    check=False,
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()[:max_chars]
            except Exception as exc:
                logger.debug("PowerShell UIA probe failed: %s", exc)

        # 3. Fast Win32 child windows text probe
        if self._user32 and hasattr(self._user32, "EnumChildWindows"):
            child_texts: list[str] = []
            total_chars = 0

            def enum_child_proc(raw_child_hwnd: int, _lparam: int) -> bool:
                nonlocal total_chars
                if not raw_child_hwnd:
                    return True
                child_hwnd = int(raw_child_hwnd)
                t = get_window_title(child_hwnd)
                if not t and hasattr(self._user32, "SendMessageTimeoutW"):
                    buf_len = 512
                    buf = ctypes.create_unicode_buffer(buf_len)
                    res_val = ctypes.c_size_t(0)
                    ret = self._user32.SendMessageTimeoutW(
                        child_hwnd, 0x000D, buf_len, buf, 0x0002, 50, ctypes.byref(res_val)
                    )
                    if ret and buf.value:
                        t = buf.value.strip()

                if t and t not in child_texts:
                    child_texts.append(t)
                    total_chars += len(t)
                    if total_chars >= max_chars or len(child_texts) >= 30:
                        return False
                return True

            cb = _WNDENUMPROC(enum_child_proc)
            with contextlib.suppress(Exception):
                self._user32.EnumChildWindows(hwnd, cb, 0)
            if child_texts:
                return "\n".join(child_texts)[:max_chars]

        return ""


def _is_module_available(module_name: str) -> bool:
    """Check if a module can be imported without raising."""
    import importlib.util

    try:
        spec = importlib.util.find_spec(module_name)
        return spec is not None
    except Exception:
        return False


# ---------------------------------------------------- Ephemeral Artifact Store


class ArtifactStore:
    """Ephemeral on-disk storage for captured PNG artifacts with automatic 24h retention."""

    def __init__(self, data_dir: Path | None = None) -> None:
        base = data_dir or default_data_dir()
        self._artifacts_dir = base / "artifacts"
        self._artifacts_dir.mkdir(parents=True, exist_ok=True)

    @property
    def artifacts_dir(self) -> Path:
        """Return the directory path where artifacts are stored."""
        return self._artifacts_dir

    def save_png(self, png_bytes: bytes, prefix: str = "vision") -> Path:
        """Save lossless PNG bytes to <data_dir>/artifacts/<prefix>_<timestamp>_<id>.png."""
        self._artifacts_dir.mkdir(parents=True, exist_ok=True)
        clean_prefix = (
            "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in prefix).strip("_")
            or "vision"
        )
        filename = f"{clean_prefix}_{int(time.time())}_{uuid.uuid4().hex[:8]}.png"
        target = self._artifacts_dir / filename
        target.write_bytes(png_bytes)
        return target

    def prune_expired(self, max_age_seconds: int = 86400) -> int:
        """Delete artifact PNG files older than max_age_seconds (default 24 hours)."""
        if not self._artifacts_dir.exists():
            return 0
        cutoff = time.time() - max_age_seconds
        pruned = 0
        try:
            for item in self._artifacts_dir.iterdir():
                if item.is_file() and item.suffix.lower() == ".png":
                    try:
                        if item.stat().st_mtime < cutoff:
                            item.unlink(missing_ok=True)
                            pruned += 1
                    except Exception as exc:
                        logger.debug("Failed pruning artifact %s: %s", item, exc)
        except Exception as exc:
            logger.debug("Failed reading artifacts dir %s: %s", self._artifacts_dir, exc)
        if pruned:
            logger.info("Pruned %d expired vision artifact(s) from %s", pruned, self._artifacts_dir)
        return pruned


# -------------------------------------------------------- ScreenVisionService


class ScreenVisionService:
    """Coordinates screen inspection, window resolution, and clipboard auto-routing."""

    def __init__(
        self,
        backend: ScreenVisionBackend | None = None,
        clipboard_service: ClipboardService | None = None,
        artifact_store: ArtifactStore | None = None,
        desktop_name_fn: Callable[[], str | None] | None = None,
        layout_inspector: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._backend = backend or Win32ScreenVisionBackend()
        self._clipboard = clipboard_service
        self._artifact_store = artifact_store or ArtifactStore()
        self._desktop_name_fn = desktop_name_fn
        self._layout_inspector = layout_inspector

    def _collect_window_layout(
        self,
        target_window: WindowInfo | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Collect deterministic Win32 Z-order window geometry and concise summary."""
        try:
            layout: dict[str, Any] | None = None
            if self._layout_inspector is not None:
                layout = self._layout_inspector()
            elif inspect_window_layout is not _ORIG_INSPECT_WINDOW_LAYOUT:
                layout = inspect_window_layout()
            elif isinstance(self._backend, Win32ScreenVisionBackend):
                layout = inspect_window_layout(
                    user32=self._backend._user32,
                    dwmapi=self._backend._dwmapi,
                    kernel32=self._backend._kernel32,
                )
            elif hasattr(self._backend, "inspect_window_layout") and callable(
                self._backend.inspect_window_layout
            ):
                layout = self._backend.inspect_window_layout()
            else:
                raw_windows: list[dict[str, Any]] = []
                seen_hwnds: set[int] = set()
                ordered_candidates: list[WindowInfo] = []
                fg = None
                with contextlib.suppress(Exception):
                    fg = self._backend.get_foreground_window()
                if fg is not None:
                    ordered_candidates.append(fg)
                backend_windows = getattr(self._backend, "windows", None)
                if isinstance(backend_windows, list):
                    for candidate in backend_windows:
                        if isinstance(candidate, WindowInfo):
                            ordered_candidates.append(candidate)
                if target_window is not None:
                    ordered_candidates.append(target_window)
                for item in ordered_candidates:
                    if item.hwnd in seen_hwnds:
                        continue
                    with contextlib.suppress(Exception):
                        if self._backend.is_minimized(item.hwnd):
                            continue
                    seen_hwnds.add(item.hwnd)
                    bounds = item.bounds or (0, 0, 1280, 720)
                    raw_windows.append(
                        {
                            "hwnd": item.hwnd,
                            "title": item.title,
                            "app_name": item.app_name or item.process_name,
                            "process_name": item.process_name,
                            "bounds": bounds,
                            "is_maximized": False,
                        }
                    )
                if raw_windows:
                    layout = inspect_window_layout(windows=raw_windows)

            if not isinstance(layout, dict):
                return None, None
            summary = layout.get("summary")
            if not isinstance(summary, str) or not summary.strip():
                summary = format_window_layout_summary(layout)
            return layout, summary
        except Exception as exc:
            logger.debug("Collecting OS window geometry failed: %s", exc)
            return None, None

    @property
    def backend(self) -> ScreenVisionBackend:
        """Return the active ScreenVisionBackend."""
        return self._backend

    @property
    def clipboard_service(self) -> ClipboardService:
        """Return the bound or global default ClipboardService."""
        if self._clipboard is not None:
            return self._clipboard
        return get_default_clipboard_service()

    @property
    def artifact_store(self) -> ArtifactStore:
        """Return the active ArtifactStore."""
        return self._artifact_store

    def inspect(
        self,
        target: str = "auto",
        question: str | None = None,
        include_image: bool = True,
    ) -> ScreenInspectionResult:
        """Execute screen inspection routing to clipboard, active window, or background window."""
        t_raw = (target or "").strip()
        t_norm = t_raw.strip("'\"") or "auto"
        q_norm = question.strip() if question else None

        # 1. Smart Auto-Routing
        if t_norm.lower() == "auto":
            clip = self.clipboard_service
            try:
                clip.poll_sequence()
                if clip.seconds_since_last_change() <= CLIPBOARD_IMAGE_RECENCY_THRESHOLD_SECONDS:
                    snapshot = clip.backend.read_snapshot()
                    if snapshot.kind == "image" or (
                        snapshot.kind == "files" and snapshot.has_image_files
                    ):
                        return self._inspect_clipboard(
                            snapshot, question=q_norm, include_image=include_image
                        )
            except Exception as exc:
                logger.debug("Clipboard auto-routing poll failed: %s", exc)
            t_norm = "active"

        # 2. Explicit Clipboard Mode
        if t_norm.lower() == "clipboard":
            try:
                snapshot = self.clipboard_service.backend.read_snapshot()
            except Exception as exc:
                return ScreenInspectionResult(
                    status="error",
                    source="clipboard",
                    question=q_norm,
                    message=f"Failed reading clipboard: {exc}",
                )
            return self._inspect_clipboard(snapshot, question=q_norm, include_image=include_image)

        # 3. Active Window or Background App/Window Mode
        source = "active_window" if t_norm.lower() == "active" else "background_window"
        non_default = _windows_os._check_interactive_desktop(desktop_name_fn=self._desktop_name_fn)
        if non_default is not None:
            return ScreenInspectionResult(
                status="non_interactive_desktop",
                source=source,
                question=q_norm,
                message=(
                    f"Screen capture is unavailable on isolated non-interactive desktop "
                    f"'{non_default}' (expected 'WinSta0\\Default'). Launch the Clea daemon "
                    "from your interactive desktop terminal."
                ),
            )

        if t_norm.lower() == "active":
            win = self._backend.get_foreground_window()
        else:
            win = self._backend.find_window(t_norm)

        if win is None:
            return ScreenInspectionResult(
                status="not_found",
                source=source,
                question=q_norm,
                message=f"No window matching '{t_norm}' was found.",
            )

        if self._backend.is_minimized(win.hwnd):
            return ScreenInspectionResult(
                status="minimized",
                source=source,
                window_title=win.title,
                process_name=win.process_name,
                question=q_norm,
                message=(
                    f"Window '{win.title}' ({win.process_name}) is minimized. "
                    "Windows paused rendering for this window."
                ),
            )

        uia_text = (
            "" if is_chromium_process(win.process_name) else self._backend.probe_uia_text(win.hwnd)
        )
        window_layout, os_window_geometry = self._collect_window_layout(target_window=win)

        if include_image:
            try:
                capture = self._backend.capture_window_png(win.hwnd)
                # Ensure capped at 1568px
                final_bytes = capture.png_bytes
                w, h = capture.width, capture.height
                if max(w, h) > MAX_VISION_DIMENSION:
                    final_bytes, (w, h) = _downscale_png(final_bytes, MAX_VISION_DIMENSION)

                geom_bounds = capture.capture_bounds
                if geom_bounds is None:
                    geom_bounds = win.bounds
                if geom_bounds is None and isinstance(self._backend, Win32ScreenVisionBackend):
                    with contextlib.suppress(Exception):
                        geom_bounds = get_window_bounds(win.hwnd)
                if (
                    geom_bounds is not None
                    and geom_bounds[2] > geom_bounds[0]
                    and geom_bounds[3] > geom_bounds[1]
                ):
                    v_left, v_top = int(geom_bounds[0]), int(geom_bounds[1])
                    s_width = int(geom_bounds[2] - geom_bounds[0])
                    s_height = int(geom_bounds[3] - geom_bounds[1])
                else:
                    v_left, v_top = 0, 0
                    s_width, s_height = max(1, capture.width), max(1, capture.height)

                effective_capture_bounds: tuple[int, int, int, int] = (
                    v_left,
                    v_top,
                    v_left + s_width,
                    v_top + s_height,
                )
                capture_id = f"cap_{uuid.uuid4().hex[:12]}"

                dpi_scale = 1.0
                if isinstance(self._backend, Win32ScreenVisionBackend) and sys.platform == "win32":
                    with contextlib.suppress(Exception):
                        dpi_scale = get_dpi_scale_for_monitor(hwnd=win.hwnd)

                if w > 0 and h > 0 and s_width > 0 and s_height > 0:
                    _windows_os.set_last_screen_geometry(
                        image_width=w,
                        image_height=h,
                        screen_width=s_width,
                        screen_height=s_height,
                        virtual_left=v_left,
                        virtual_top=v_top,
                        dpi_scale=dpi_scale,
                        coord_space="normalized_1000",
                        hwnd=win.hwnd,
                        capture_id=capture_id,
                        capture_bounds=effective_capture_bounds,
                    )

                saved_path = self._artifact_store.save_png(final_bytes, prefix="vision_window")
                attachment = {"mime_type": "image/png", "data": final_bytes}
                msg = (
                    f"Captured window '{win.title}' ({win.process_name}) [{w}x{h}]."
                    if not q_norm
                    else (
                        f"Captured window '{win.title}' ({win.process_name}) [{w}x{h}] "
                        f"for question: '{q_norm}'."
                    )
                )
                if os_window_geometry:
                    msg = f"{msg}\n{os_window_geometry}"
                return ScreenInspectionResult(
                    status="ok",
                    source=source,
                    window_title=win.title,
                    process_name=win.process_name,
                    hwnd=win.hwnd,
                    capture_id=capture_id,
                    capture_bounds=effective_capture_bounds,
                    question=q_norm,
                    dimensions=(w, h),
                    width=w,
                    height=h,
                    image_width=w,
                    image_height=h,
                    screen_width=s_width,
                    screen_height=s_height,
                    virtual_left=v_left,
                    virtual_top=v_top,
                    dpi_scale=dpi_scale,
                    coord_space="normalized_1000",
                    artifact_path=str(saved_path),
                    uia_text=uia_text or None,
                    message=msg,
                    os_window_geometry=os_window_geometry,
                    window_layout=window_layout,
                    attachment=attachment,
                )
            except Exception as exc:
                logger.warning("Failed window capture for HWND %s: %s", win.hwnd, exc)
                return ScreenInspectionResult(
                    status="error",
                    source=source,
                    window_title=win.title,
                    process_name=win.process_name,
                    hwnd=win.hwnd,
                    question=q_norm,
                    uia_text=uia_text or None,
                    message=f"Failed capturing window pixels: {exc}",
                    os_window_geometry=os_window_geometry,
                    window_layout=window_layout,
                )

        # include_image is False: text probe only
        msg = (
            f"Probed window '{win.title}' ({win.process_name}) text without image capture."
            if not q_norm
            else f"Probed window '{win.title}' ({win.process_name}) text for question: '{q_norm}'."
        )
        if os_window_geometry:
            msg = f"{msg}\n{os_window_geometry}"
        return ScreenInspectionResult(
            status="ok",
            source=source,
            window_title=win.title,
            process_name=win.process_name,
            hwnd=win.hwnd,
            question=q_norm,
            uia_text=uia_text or None,
            message=msg,
            os_window_geometry=os_window_geometry,
            window_layout=window_layout,
        )

    def _inspect_clipboard(
        self,
        snapshot: Any,
        question: str | None = None,
        *,
        include_image: bool = True,
    ) -> ScreenInspectionResult:
        """Process clipboard snapshot into a ScreenInspectionResult."""
        if snapshot.kind == "empty":
            return ScreenInspectionResult(
                status="empty",
                source="clipboard",
                question=question,
                message="Clipboard is empty or contains an unsupported format.",
            )

        if snapshot.kind == "text":
            text_val = snapshot.text or ""
            msg = (
                f"Clipboard contains text ({len(text_val)} chars): {text_val[:200]}..."
                if not question
                else (
                    f"Clipboard contains text ({len(text_val)} chars) for question "
                    f"'{question}': {text_val[:200]}..."
                )
            )
            return ScreenInspectionResult(
                status="ok",
                source="clipboard_text",
                text=text_val,
                question=question,
                message=msg,
            )

        if snapshot.kind == "files" and not snapshot.has_image_files:
            file_sample = ", ".join(snapshot.file_paths[:3])
            return ScreenInspectionResult(
                status="empty",
                source="clipboard",
                question=question,
                message=f"Clipboard contains non-image file(s) ({file_sample}).",
            )

        # Image or copied image files
        img_bytes = snapshot.image_bytes
        if not img_bytes and snapshot.kind == "files" and snapshot.has_image_files:
            img_path = next(
                (p for p in snapshot.file_paths if p.lower().endswith(IMAGE_EXTENSIONS)), None
            )
            if img_path:
                try:
                    with Image.open(img_path) as im:
                        if im.mode in ("CMYK", "YCbCr", "LAB", "HSV"):
                            im = im.convert("RGB")
                        buf = io.BytesIO()
                        im.save(buf, format="PNG")
                        img_bytes = buf.getvalue()
                except Exception as exc:
                    logger.debug("Failed opening copied image file %s: %s", img_path, exc)

        if not img_bytes:
            return ScreenInspectionResult(
                status="empty",
                source="clipboard",
                question=question,
                message="Clipboard image content could not be read.",
            )

        if not include_image:
            with Image.open(io.BytesIO(img_bytes)) as im:
                w, h = im.size
            msg = (
                f"Inspected clipboard image metadata [{w}x{h}] without attaching image."
                if not question
                else (
                    f"Inspected clipboard image metadata [{w}x{h}] without attaching image "
                    f"for question: '{question}'."
                )
            )
            return ScreenInspectionResult(
                status="ok",
                source="clipboard",
                question=question,
                dimensions=(w, h),
                width=w,
                height=h,
                message=msg,
            )

        # Normalize and cap dimensions at 1568px
        final_bytes, (w, h) = _downscale_png(img_bytes, MAX_VISION_DIMENSION)
        saved_path = self._artifact_store.save_png(final_bytes, prefix="vision_clipboard")
        attachment = {"mime_type": "image/png", "data": final_bytes}

        msg = (
            f"Captured image from clipboard [{w}x{h}]."
            if not question
            else f"Captured image from clipboard [{w}x{h}] for question: '{question}'."
        )
        return ScreenInspectionResult(
            status="ok",
            source="clipboard",
            question=question,
            dimensions=(w, h),
            width=w,
            height=h,
            artifact_path=str(saved_path),
            message=msg,
            attachment=attachment,
        )


def _downscale_png(png_bytes: bytes, max_side: int = 1568) -> tuple[bytes, tuple[int, int]]:
    """Ensure PNG image is proportionally capped at max_side and encoded losslessly."""
    with Image.open(io.BytesIO(png_bytes)) as img:
        orig_format = img.format
        transformed = False
        exif = img.getexif() if hasattr(img, "getexif") else None
        if exif and exif.get(0x0112, 1) not in (1, None):
            img = ImageOps.exif_transpose(img)
            transformed = True
        if img.mode in ("CMYK", "YCbCr", "LAB", "HSV"):
            img = img.convert("RGB")
            transformed = True
        elif img.mode == "P" and "transparency" in img.info:
            img = img.convert("RGBA")
            transformed = True

        w, h = img.size
        longest = max(w, h)
        if not transformed and longest <= max_side and orig_format == "PNG":
            return png_bytes, (w, h)

        if longest > max_side:
            scale = float(max_side) / float(longest)
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            resample = getattr(Image, "Resampling", Image).LANCZOS
            img = img.resize((new_w, new_h), resample=resample)
            w, h = img.size

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue(), (w, h)


# ----------------------------------------------------- Tool Handlers & Registry

_default_screen_vision_service: ScreenVisionService | None = None


def get_default_screen_vision_service() -> ScreenVisionService:
    """Return the global default ScreenVisionService instance."""
    global _default_screen_vision_service
    if _default_screen_vision_service is None:
        _default_screen_vision_service = ScreenVisionService()
    return _default_screen_vision_service


def set_default_screen_vision_service(service: ScreenVisionService | None) -> None:
    """Set or reset the global default ScreenVisionService instance."""
    global _default_screen_vision_service
    _default_screen_vision_service = service


def inspect_screen(
    target: str = "auto",
    question: str = "",
    include_image: bool = True,
    *,
    service: ScreenVisionService | None = None,
) -> dict[str, Any]:
    """Inspect active window, background window, or recent clipboard image."""
    svc = service or get_default_screen_vision_service()
    res = svc.inspect(
        target="auto" if target is None else target,
        question=question or "",
        include_image=True if include_image is None else bool(include_image),
    )
    return res.to_dict(include_attachment=True)


def register_vision_tools(
    registry: ToolRegistry,
    screen_vision_service: ScreenVisionService | None = None,
    *,
    risk_level: RiskLevel = RiskLevel.READ_ONLY,
) -> None:
    """Register the inspect_screen tool in ToolRegistry."""
    service = screen_vision_service or get_default_screen_vision_service()

    registry.register(
        name="inspect_screen",
        description=(
            "Capture and visually inspect the active window, a specific background window, or "
            "recently copied clipboard images/text. Use this when you need to read visual content "
            "on screen or when UI Automation lacks elements. For checking window placement, "
            "Z-order, or split-screen alignment without image capture overhead, prefer the "
            "lightweight zero-image inspect_window_layout tool instead. Automatically routes to "
            "clipboard if an image was copied in the last 10 seconds, and attaches "
            "[OS Window Geometry (Z-order)] metadata on window captures."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "default": "auto",
                    "description": (
                        "Target to inspect: 'auto' (smart router), 'active' (current foreground "
                        "window), 'clipboard' (clipboard image or text), or an application/window "
                        "title query (e.g. 'vscode', 'chrome', 'terminal')."
                    ),
                },
                "question": {
                    "type": "string",
                    "default": "",
                    "description": (
                        "Optional question or visual focus description for the inspection."
                    ),
                },
                "include_image": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "Whether to capture an image screenshot or perform text probe only."
                    ),
                },
            },
            "additionalProperties": False,
        },
        risk_level=risk_level,
        handler=lambda target="auto", question="", include_image=True: inspect_screen(
            target=target,
            question=question,
            include_image=include_image,
            service=service,
        ),
    )
