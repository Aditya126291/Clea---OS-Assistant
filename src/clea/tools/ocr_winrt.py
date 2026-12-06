"""In-process Windows.Media.Ocr (WinRT) OCR backend with zero-PNG BGRA ingestion.

Provides fast local OS-native OCR over DWM-cropped top-down BGRA window captures
via ``SoftwareBitmap.create_copy_from_buffer`` and ``OcrEngine.recognize_async``,
mapping recognized line bounding boxes directly to physical screen coordinates.
Degrades cleanly (``ocr_available=False``, ``lines=[]``) on non-Windows platforms
or when Windows OCR language packs are unavailable.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import gc
import importlib
import logging
import sys
import threading
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


@dataclass
class OcrLine:
    """Single recognized OCR text line mapped to physical screen coordinates."""

    text: str
    bbox: tuple[int, int, int, int]
    cx: int
    cy: int


@dataclass
class OcrResult:
    """Structured result of a WinRT OCR pass over a window or BGRA frame."""

    ocr_available: bool
    lines: list[OcrLine] = field(default_factory=list)
    capture_bounds: tuple[int, int, int, int] | None = None
    image_size: tuple[int, int] | None = None
    language: str | None = None
    error: str | None = None
    latency_ms: float = 0.0


@runtime_checkable
class OcrBackend(Protocol):
    """Protocol for local OS OCR backends."""

    def is_available(self) -> bool:
        """Return True if the OCR engine can be initialized on this system."""
        ...

    def recognize_bgra(
        self,
        bgra_bytes: bytes,
        width: int,
        height: int,
        *,
        capture_bounds: tuple[int, int, int, int],
        max_lines: int = 80,
    ) -> OcrResult:
        """Run OCR over raw top-down BGRA8 premultiplied pixel bytes."""
        ...

    def recognize_window(self, hwnd: int, *, max_lines: int = 80) -> OcrResult:
        """Capture ``hwnd`` as BGRA and run OCR, returning physical screen coordinates."""
        ...


def scale_ocr_box_to_physical(
    left: float,
    top: float,
    width: float,
    height: float,
    *,
    bmp_w: int,
    bmp_h: int,
    capture_bounds: tuple[int, int, int, int],
) -> tuple[tuple[int, int, int, int], int, int]:
    """Scale a bitmap-space OCR bounding box into clamped physical screen coordinates."""
    cap_left, cap_top, cap_right, cap_bottom = (
        int(capture_bounds[0]),
        int(capture_bounds[1]),
        int(capture_bounds[2]),
        int(capture_bounds[3]),
    )
    capture_w = max(1, cap_right - cap_left)
    capture_h = max(1, cap_bottom - cap_top)
    eff_bmp_w = max(1, int(bmp_w))
    eff_bmp_h = max(1, int(bmp_h))

    scale_x = capture_w / eff_bmp_w
    scale_y = capture_h / eff_bmp_h

    raw_left = float(left)
    raw_top = float(top)
    box_w = max(0.0, float(width))
    box_h = max(0.0, float(height))
    raw_right = raw_left + box_w
    raw_bottom = raw_top + box_h

    cx_bmp = raw_left + (box_w / 2.0)
    cy_bmp = raw_top + (box_h / 2.0)

    max_px = cap_right - 1 if cap_right > cap_left else cap_left
    max_py = cap_bottom - 1 if cap_bottom > cap_top else cap_top

    px = max(cap_left, min(max_px, cap_left + round(cx_bmp * scale_x)))
    py = max(cap_top, min(max_py, cap_top + round(cy_bmp * scale_y)))

    phys_left = max(cap_left, min(cap_right, cap_left + round(raw_left * scale_x)))
    phys_top = max(cap_top, min(cap_bottom, cap_top + round(raw_top * scale_y)))
    phys_right = max(phys_left, min(cap_right, cap_left + round(raw_right * scale_x)))
    phys_bottom = max(phys_top, min(cap_bottom, cap_top + round(raw_bottom * scale_y)))

    return (phys_left, phys_top, phys_right, phys_bottom), px, py


def _extract_line_union_rect(raw_line: Any) -> tuple[float, float, float, float] | None:
    """Compute the bitmap-space union bounding rect across all words in a WinRT OcrLine."""
    min_x: float | None = None
    min_y: float | None = None
    max_x: float | None = None
    max_y: float | None = None

    words = getattr(raw_line, "words", None) or ()
    for word in words:
        rect = getattr(word, "bounding_rect", None)
        if rect is None:
            continue
        wx = float(getattr(rect, "x", 0.0))
        wy = float(getattr(rect, "y", 0.0))
        ww = float(getattr(rect, "width", 0.0))
        wh = float(getattr(rect, "height", 0.0))
        if ww <= 0.0 or wh <= 0.0:
            continue
        wx2 = wx + ww
        wy2 = wy + wh
        min_x = wx if min_x is None else min(min_x, wx)
        min_y = wy if min_y is None else min(min_y, wy)
        max_x = wx2 if max_x is None else max(max_x, wx2)
        max_y = wy2 if max_y is None else max(max_y, wy2)

    if min_x is not None and min_y is not None and max_x is not None and max_y is not None:
        return min_x, min_y, max_x - min_x, max_y - min_y

    fallback_rect = getattr(raw_line, "bounding_rect", None)
    if fallback_rect is not None:
        fx = float(getattr(fallback_rect, "x", 0.0))
        fy = float(getattr(fallback_rect, "y", 0.0))
        fw = float(getattr(fallback_rect, "width", 0.0))
        fh = float(getattr(fallback_rect, "height", 0.0))
        if fw > 0.0 and fh > 0.0:
            return fx, fy, fw, fh

    return None


class WinRTOcrBackend:
    """Windows.Media.Ocr backend operating directly on in-memory BGRA frames."""

    def __init__(
        self,
        *,
        vision_backend: Any = None,
        module_loader: Callable[[str], Any] | None = None,
        language: str | None = None,
        timeout_s: float = 3.0,
    ) -> None:
        self._vision_backend = vision_backend
        self._module_loader = module_loader or importlib.import_module
        self._preferred_language = language
        self._timeout_s = max(0.1, float(timeout_s))
        self._engine_lock = threading.Lock()
        self._recognize_lock = threading.Lock()
        self._engine: Any = None
        self._ocr_engine_cls: Any = None
        self._imaging_mod: Any = None
        self._engine_checked: bool = False
        self._engine_error: str | None = None
        self._language_tag: str | None = None
        _ACTIVE_OCR_BACKENDS.add(self)

    def close(self) -> None:
        """Release cached WinRT COM engine references safely before interpreter teardown."""
        with self._recognize_lock, self._engine_lock:
            self._engine = None
            self._ocr_engine_cls = None
            self._imaging_mod = None
            self._engine_checked = False
            self._engine_error = None

    def _get_vision_backend(self) -> Any:
        if self._vision_backend is None:
            from clea.tools.vision import Win32ScreenVisionBackend

            self._vision_backend = Win32ScreenVisionBackend()
        return self._vision_backend

    def _ensure_engine(self) -> tuple[Any | None, Any | None, str | None]:
        with self._engine_lock:
            if self._engine_checked:
                return self._engine, self._imaging_mod, self._engine_error

            self._engine_checked = True
            if sys.platform != "win32" and self._module_loader is importlib.import_module:
                self._engine_error = "non_windows"
                return None, None, self._engine_error

            try:
                ocr_mod = self._module_loader("winrt.windows.media.ocr")
                imaging_mod = self._module_loader("winrt.windows.graphics.imaging")
                glob_mod = self._module_loader("winrt.windows.globalization")
            except ImportError:
                self._engine_error = "winrt_ocr_unavailable"
                return None, None, self._engine_error
            except Exception as exc:
                logger.debug("WinRT OCR module load failed: %s", exc)
                self._engine_error = f"winrt_ocr_unavailable:{exc}"
                return None, None, self._engine_error

            ocr_engine_cls = getattr(ocr_mod, "OcrEngine", None)
            language_cls = getattr(glob_mod, "Language", None)
            if ocr_engine_cls is None:
                self._engine_error = "winrt_ocr_unavailable"
                return None, None, self._engine_error

            engine: Any = None
            used_fallback_lang: str | None = None
            if self._preferred_language and language_cls is not None:
                with contextlib.suppress(Exception):
                    engine = ocr_engine_cls.try_create_from_language(
                        language_cls(self._preferred_language)
                    )
                    if engine is not None:
                        used_fallback_lang = self._preferred_language
            else:
                with contextlib.suppress(Exception):
                    engine = ocr_engine_cls.try_create_from_user_profile_languages()
                if engine is None and language_cls is not None:
                    with contextlib.suppress(Exception):
                        engine = ocr_engine_cls.try_create_from_language(language_cls("en-US"))
                        if engine is not None:
                            used_fallback_lang = "en-US"

            if engine is None:
                self._engine_error = "no_ocr_language_pack"
                return None, None, self._engine_error

            rec_lang = getattr(engine, "recognizer_language", None)
            lang_tag = getattr(rec_lang, "language_tag", None)
            self._language_tag = (
                str(lang_tag) if lang_tag else (used_fallback_lang or self._preferred_language)
            )
            self._engine = engine
            self._ocr_engine_cls = ocr_engine_cls
            self._imaging_mod = imaging_mod
            self._engine_error = None
            return self._engine, self._imaging_mod, None

    def _get_max_image_dimension(self, engine: Any) -> int | None:
        """Return OcrEngine.max_image_dimension if exposed as a positive integer."""
        for obj in (engine, self._ocr_engine_cls, type(engine)):
            if obj is None:
                continue
            with contextlib.suppress(Exception):
                raw = getattr(obj, "max_image_dimension", None)
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return int(raw)
        return None

    def is_available(self) -> bool:
        """Return True if a Windows.Media.Ocr OcrEngine can be initialized."""
        engine, _, _ = self._ensure_engine()
        return engine is not None

    def _run_recognize_sync(self, engine: Any, software_bitmap: Any) -> Any:
        """Await WinRT OcrEngine.recognize_async safely inside or outside an event loop."""

        async def _runner() -> Any:
            return await asyncio.wait_for(
                engine.recognize_async(software_bitmap),
                timeout=self._timeout_s,
            )

        in_running_loop = False
        try:
            asyncio.get_running_loop()
            in_running_loop = True
        except RuntimeError:
            in_running_loop = False

        if not in_running_loop:
            return asyncio.run(_runner())

        result_box: list[Any] = []
        error_box: list[BaseException] = []

        def _thread_target() -> None:
            try:
                result_box.append(asyncio.run(_runner()))
            except BaseException as exc:  # pragma: no cover - defensive thread boundary
                error_box.append(exc)

        worker = threading.Thread(
            target=_thread_target,
            name="clea-winrt-ocr",
            daemon=True,
        )
        worker.start()
        worker.join(timeout=self._timeout_s + 0.2)
        if worker.is_alive():
            raise TimeoutError("WinRT OCR worker timed out")
        if error_box:
            raise error_box[0]
        return result_box[0] if result_box else None

    def recognize_bgra(
        self,
        bgra_bytes: bytes,
        width: int,
        height: int,
        *,
        capture_bounds: tuple[int, int, int, int],
        max_lines: int = 80,
    ) -> OcrResult:
        """Run WinRT OCR directly on top-down BGRA8 premultiplied bytes without PNG coding."""
        t0 = time.perf_counter()
        eff_w = int(width)
        eff_h = int(height)
        bounds_tuple = (
            int(capture_bounds[0]),
            int(capture_bounds[1]),
            int(capture_bounds[2]),
            int(capture_bounds[3]),
        )

        engine, imaging_mod, eng_err = self._ensure_engine()
        if engine is None or imaging_mod is None:
            return OcrResult(
                ocr_available=False,
                lines=[],
                capture_bounds=bounds_tuple,
                image_size=(eff_w, eff_h),
                language=None,
                error=eng_err,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        if eff_w <= 0 or eff_h <= 0:
            return OcrResult(
                ocr_available=True,
                lines=[],
                capture_bounds=bounds_tuple,
                image_size=(eff_w, eff_h),
                language=self._language_tag,
                error="invalid_dimensions",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        expected_bytes = eff_w * eff_h * 4
        if not bgra_bytes or len(bgra_bytes) < expected_bytes:
            return OcrResult(
                ocr_available=True,
                lines=[],
                capture_bounds=bounds_tuple,
                image_size=(eff_w, eff_h),
                language=self._language_tag,
                error="invalid_bgra_buffer",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        bmp_bytes = (
            bgra_bytes[:expected_bytes] if len(bgra_bytes) > expected_bytes else bgra_bytes
        )
        bmp_w = eff_w
        bmp_h = eff_h
        max_dim = self._get_max_image_dimension(engine)
        if max_dim is not None and max(eff_w, eff_h) > max_dim:
            scale = max_dim / float(max(eff_w, eff_h))
            bmp_w = max(1, min(max_dim, round(eff_w * scale)))
            bmp_h = max(1, min(max_dim, round(eff_h * scale)))
            try:
                from PIL import Image

                resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR", 2)
                pil_img = Image.frombuffer(
                    "RGBA", (eff_w, eff_h), bmp_bytes, "raw", "BGRA", 0, 1
                )
                resized = pil_img.resize((bmp_w, bmp_h), resample=resample)
                bmp_bytes = resized.tobytes("raw", "BGRA")
            except Exception as exc:
                logger.debug("WinRT OCR BGRA downscale failed: %s", exc)
                return OcrResult(
                    ocr_available=True,
                    lines=[],
                    capture_bounds=bounds_tuple,
                    image_size=(eff_w, eff_h),
                    language=self._language_tag,
                    error=f"ocr_downscale_error:{exc}",
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )

        # Windows.Media.Ocr.OcrEngine rejects concurrent RecognizeAsync calls with
        # E_ABORT ("Another RecognizeAsync operation is already running!"), so
        # serialize recognition per engine instance.
        with self._recognize_lock:
            sb: Any = None
            try:
                sb = imaging_mod.SoftwareBitmap.create_copy_from_buffer(
                    bmp_bytes,
                    imaging_mod.BitmapPixelFormat.BGRA8,
                    bmp_w,
                    bmp_h,
                    imaging_mod.BitmapAlphaMode.PREMULTIPLIED,
                )
                winrt_res = self._run_recognize_sync(engine, sb)
            except TimeoutError:
                return OcrResult(
                    ocr_available=True,
                    lines=[],
                    capture_bounds=bounds_tuple,
                    image_size=(bmp_w, bmp_h),
                    language=self._language_tag,
                    error="ocr_timeout",
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
            except Exception as exc:
                logger.debug("WinRT OCR recognize_bgra failed: %s", exc)
                return OcrResult(
                    ocr_available=True,
                    lines=[],
                    capture_bounds=bounds_tuple,
                    image_size=(bmp_w, bmp_h),
                    language=self._language_tag,
                    error=f"ocr_error:{exc}",
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                )
            finally:
                if sb is not None and hasattr(sb, "close"):
                    with contextlib.suppress(Exception):
                        sb.close()

        parsed_lines: list[OcrLine] = []
        for raw_line in getattr(winrt_res, "lines", None) or ():
            text = str(getattr(raw_line, "text", "") or "").strip()
            if not text:
                continue
            union_rect = _extract_line_union_rect(raw_line)
            if union_rect is None:
                continue
            u_left, u_top, u_width, u_height = union_rect
            bbox, px, py = scale_ocr_box_to_physical(
                u_left,
                u_top,
                u_width,
                u_height,
                bmp_w=bmp_w,
                bmp_h=bmp_h,
                capture_bounds=bounds_tuple,
            )
            parsed_lines.append(OcrLine(text=text, bbox=bbox, cx=px, cy=py))

        parsed_lines.sort(key=lambda ln: (ln.bbox[1], ln.bbox[0], ln.cy, ln.cx))
        limit = max(0, int(max_lines))
        if limit == 0:
            parsed_lines = []
        elif len(parsed_lines) > limit:
            parsed_lines = parsed_lines[:limit]

        return OcrResult(
            ocr_available=True,
            lines=parsed_lines,
            capture_bounds=bounds_tuple,
            image_size=(bmp_w, bmp_h),
            language=self._language_tag,
            error=None,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    def recognize_window(self, hwnd: int, *, max_lines: int = 80) -> OcrResult:
        """Capture ``hwnd`` in BGRA and run WinRT OCR mapped to physical screen bounds."""
        t0 = time.perf_counter()
        engine, _, eng_err = self._ensure_engine()
        if engine is None:
            return OcrResult(
                ocr_available=False,
                lines=[],
                language=None,
                error=eng_err,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        if not hwnd or int(hwnd) <= 0:
            return OcrResult(
                ocr_available=True,
                lines=[],
                language=self._language_tag,
                error="invalid_hwnd",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        try:
            cap = self._get_vision_backend().capture_window_bgra(int(hwnd))
        except Exception as exc:
            logger.debug("WinRT OCR window capture failed for hwnd=%s: %s", hwnd, exc)
            return OcrResult(
                ocr_available=True,
                lines=[],
                language=self._language_tag,
                error=f"capture_failed:{exc}",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        res = self.recognize_bgra(
            cap.bgra_bytes,
            cap.width,
            cap.height,
            capture_bounds=cap.capture_bounds,
            max_lines=max_lines,
        )
        res.latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return res


_ACTIVE_OCR_BACKENDS: weakref.WeakSet[WinRTOcrBackend] = weakref.WeakSet()
_DEFAULT_OCR_BACKEND_LOCK = threading.Lock()
_DEFAULT_OCR_BACKEND: OcrBackend | None = None
_EXPLICIT_DEFAULT_OCR_BACKEND: bool = False


def _cleanup_ocr_backends() -> None:
    """Release WinRT OcrEngine handles before Py_FinalizeEx tears down winrt-runtime."""
    global _DEFAULT_OCR_BACKEND
    for backend in list(_ACTIVE_OCR_BACKENDS):
        with contextlib.suppress(Exception):
            backend.close()
    with _DEFAULT_OCR_BACKEND_LOCK:
        _DEFAULT_OCR_BACKEND = None
    with contextlib.suppress(Exception):
        gc.collect()


atexit.register(_cleanup_ocr_backends)


def get_default_ocr_backend() -> OcrBackend:
    """Return the process-wide default OcrBackend singleton."""
    global _DEFAULT_OCR_BACKEND
    with _DEFAULT_OCR_BACKEND_LOCK:
        if _DEFAULT_OCR_BACKEND is None:
            _DEFAULT_OCR_BACKEND = WinRTOcrBackend()
        return _DEFAULT_OCR_BACKEND


def set_default_ocr_backend(backend: OcrBackend | None) -> None:
    """Override or reset the process-wide default OcrBackend (for DI/tests)."""
    global _DEFAULT_OCR_BACKEND, _EXPLICIT_DEFAULT_OCR_BACKEND
    with _DEFAULT_OCR_BACKEND_LOCK:
        _DEFAULT_OCR_BACKEND = backend
        _EXPLICIT_DEFAULT_OCR_BACKEND = backend is not None


def has_explicit_default_ocr_backend() -> bool:
    """Return True if an explicit default OcrBackend has been injected."""
    with _DEFAULT_OCR_BACKEND_LOCK:
        return _EXPLICIT_DEFAULT_OCR_BACKEND
