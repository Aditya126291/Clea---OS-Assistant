"""Single-shot multimodal visual target grounding with Set-of-Mark (SoM) overlay.

Provides a fast, zero-thinking Gemini fallback for locating visual UI targets
(icons, canvas buttons, unlabeled controls) that lack Browser DOM (``b#``),
COM UIA (``e#``), or WinRT OCR text (``o#``) refs.

Images are kept strictly ephemeral in-memory for the single grounding call and
are NEVER returned to callers or injected into conversation/Gemini Live history.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import inspect
import io
import json
import logging
import math
import os
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal, Protocol, runtime_checkable

from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, field_validator

from clea.core.router import is_local_only_route
from clea.providers.gemini import DEFAULT_GEMINI_MODEL
from clea.tools.vision import (
    MAX_VISION_DIMENSION,
    Win32ScreenVisionBackend,
    _downscale_png,
    get_default_screen_vision_service,
)

logger = logging.getLogger(__name__)

VALID_VISUAL_GROUND_ACTIONS: frozenset[str] = frozenset(
    {"locate", "click", "double_click", "right_click"}
)
MAX_SOM_ELEMENTS = 40
DEFAULT_MIN_CONFIDENCE = 0.35
DEFAULT_VISION_GROUND_TIMEOUT_S = 12.0
_SOM_TICKS = (0, 200, 400, 600, 800, 1000)
_BINARY_RESPONSE_KEYS = frozenset({"attachment", "image_base64", "png_bytes"})


def resolve_vision_ground_model(model: str | None = None) -> str:
    """Resolve visual grounding model from arg, CLEA_VISION_GROUND_MODEL, CLEA_MODEL, or default."""
    if isinstance(model, str) and model.strip():
        return model.strip()
    env_model = os.environ.get("CLEA_VISION_GROUND_MODEL", "")
    if env_model.strip():
        return env_model.strip()
    clea_model = os.environ.get("CLEA_MODEL", "")
    if clea_model.strip():
        return clea_model.strip()
    return DEFAULT_GEMINI_MODEL


class VisualGroundResult(BaseModel):
    """Structured output schema for single-shot visual target grounding."""

    found: bool
    matched_label: str = ""
    box_2d: list[int] | None = None
    confidence: float = 0.0
    reason: str = ""

    @field_validator("matched_label", "reason", mode="before")
    @classmethod
    def _coerce_null_str(cls, val: Any) -> Any:
        return "" if val is None else val

    @field_validator("confidence", mode="before")
    @classmethod
    def _coerce_null_confidence(cls, val: Any) -> Any:
        return 0.0 if val is None else val

    @field_validator("box_2d", mode="before")
    @classmethod
    def _coerce_box_2d(cls, val: Any) -> Any:
        if val is None:
            return None
        if isinstance(val, (list, tuple)):
            coerced: list[Any] = []
            for item in val:
                if isinstance(item, bool):
                    raise ValueError("box_2d coordinates must not be booleans.")
                if isinstance(item, float):
                    if not math.isfinite(item):
                        raise ValueError("box_2d coordinates must be finite numbers.")
                    coerced.append(round(item))
                else:
                    coerced.append(item)
            return coerced
        return val


@runtime_checkable
class VisionGrounderBackend(Protocol):
    """Protocol for single-shot visual grounding backends."""

    def locate(
        self,
        *,
        png_bytes: bytes,
        target_description: str,
        window_title: str = "",
        som_legend: str = "",
        model: str | None = None,
    ) -> dict[str, Any] | VisualGroundResult:
        """Locate ``target_description`` in ``png_bytes`` using 0..1000 box_2d coords."""
        ...


def _strip_json_fences(raw_text: str) -> str:
    """Strip optional markdown JSON fences from a model response string."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


def _parse_ground_response(response: Any) -> VisualGroundResult:
    """Extract and validate a VisualGroundResult from a google-genai response."""
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, VisualGroundResult):
        return parsed
    if isinstance(parsed, dict):
        return VisualGroundResult.model_validate(parsed)

    raw_text = getattr(response, "text", None)
    if not isinstance(raw_text, str) or not raw_text.strip():
        return VisualGroundResult(
            found=False,
            confidence=0.0,
            reason="Visual grounding model returned an empty response.",
        )

    cleaned = _strip_json_fences(raw_text)
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return VisualGroundResult(
            found=False,
            confidence=0.0,
            reason=f"Visual grounding model returned invalid JSON: {exc}",
        )
    if not isinstance(payload, dict):
        return VisualGroundResult(
            found=False,
            confidence=0.0,
            reason="Visual grounding JSON payload was not an object.",
        )
    return VisualGroundResult.model_validate(payload)


def _is_thinking_rejection(exc: Exception) -> bool:
    """Return True when an exception indicates ThinkingConfig/thinking_budget rejection."""
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "thinking",
            "thinking_budget",
            "thinking_config",
            "thinkingconfig",
            "budget",
        )
    )


def _build_http_options(timeout_s: float) -> Any:
    """Build google-genai HttpOptions with strict ms timeout and no multi-minute retry loops."""
    clamped_s = max(0.2, float(timeout_s))
    timeout_ms = max(200, int(round(clamped_s * 1000.0)))
    retry_opts = types.HttpRetryOptions(attempts=1) if hasattr(types, "HttpRetryOptions") else None
    if hasattr(types, "HttpOptions"):
        kwargs: dict[str, Any] = {"timeout": timeout_ms}
        if retry_opts is not None:
            kwargs["retry_options"] = retry_opts
        return types.HttpOptions(**kwargs)
    return None


class GeminiVisionGrounderBackend:
    """Gemini-backed visual grounder using zero-thinking structured JSON output."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        client: Any = None,
        timeout_s: float = DEFAULT_VISION_GROUND_TIMEOUT_S,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._client = client
        self._timeout_s = max(0.2, float(timeout_s))
        self._client_lock = threading.Lock()
        self._thinking_rejected_models: set[str] = set()

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            resolved_key = self._api_key or os.environ.get("GEMINI_API_KEY")
            if not resolved_key:
                raise ValueError(
                    "GEMINI_API_KEY is not set. Add it to .env or your environment "
                    "before grounding."
                )
            http_opts = _build_http_options(self._timeout_s)
            accepts_http_opts = False
            if http_opts is not None:
                with contextlib.suppress(ValueError, TypeError):
                    sig = inspect.signature(genai.Client)
                    accepts_http_opts = "http_options" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
            if accepts_http_opts and http_opts is not None:
                try:
                    self._client = genai.Client(api_key=resolved_key, http_options=http_opts)
                    return self._client
                except TypeError:
                    pass
            self._client = genai.Client(api_key=resolved_key)
            return self._client

    def _build_prompt(
        self,
        *,
        target_description: str,
        window_title: str,
        som_legend: str,
    ) -> str:
        parts = [
            "Locate the exact UI target requested by the user in this screenshot.",
            f"Target: {target_description}",
        ]
        if window_title:
            parts.append(f"Window title: {window_title}")
        if som_legend:
            parts.append(
                "Existing UI/OCR overlay markers on the image (for spatial reference):\n"
                f"{som_legend}"
            )
        parts.append(
            "Return strict JSON matching {found, matched_label, box_2d, confidence, reason}. "
            "box_2d must be [ymin, xmin, ymax, xmax] in integer coordinates normalized to "
            "0..1000 relative to the full image (0,0 is top-left; 1000,1000 is bottom-right; "
            "matching the subtle edge ruler ticks). If the target is absent or "
            "ambiguous, set found=false, box_2d=null, and low confidence."
        )
        return "\n".join(parts)

    def _make_config(
        self,
        *,
        thinking_cfg: Any = None,
        remaining_s: float | None = None,
    ) -> Any:
        config_kwargs: dict[str, Any] = {
            "temperature": 0.0,
            "response_mime_type": "application/json",
            "response_schema": VisualGroundResult,
        }
        if remaining_s is not None:
            http_opts = _build_http_options(remaining_s)
            if http_opts is not None:
                config_kwargs["http_options"] = http_opts
        if thinking_cfg is not None:
            config_kwargs["thinking_config"] = thinking_cfg
        return types.GenerateContentConfig(**config_kwargs)

    @staticmethod
    def _build_thinking_cfg() -> Any:
        if hasattr(types, "ThinkingConfig"):
            try:
                return types.ThinkingConfig(thinking_budget=0)
            except Exception as exc:
                logger.debug("ThinkingConfig(thinking_budget=0) rejected locally: %s", exc)
        return None

    def locate(
        self,
        *,
        png_bytes: bytes,
        target_description: str,
        window_title: str = "",
        som_legend: str = "",
        model: str | None = None,
        timeout_s: float | None = None,
    ) -> VisualGroundResult:
        """Send a single PNG frame to Gemini and return structured VisualGroundResult."""
        if not png_bytes:
            raise ValueError("png_bytes must not be empty.")
        eff_timeout = max(0.2, float(self._timeout_s if timeout_s is None else timeout_s))
        deadline = time.monotonic() + eff_timeout
        resolved_model = resolve_vision_ground_model(model or self._model)
        client = self._get_client()

        image_part = types.Part.from_bytes(data=png_bytes, mime_type="image/png")
        prompt = self._build_prompt(
            target_description=target_description,
            window_title=window_title,
            som_legend=som_legend,
        )

        thinking_cfg = (
            None if resolved_model in self._thinking_rejected_models else self._build_thinking_cfg()
        )
        if thinking_cfg is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                raise TimeoutError(
                    f"Visual grounding timed out after {eff_timeout:.1f}s before request."
                )
            config = self._make_config(thinking_cfg=thinking_cfg, remaining_s=remaining)
            try:
                response = client.models.generate_content(
                    model=resolved_model,
                    contents=[image_part, prompt],
                    config=config,
                )
                return _parse_ground_response(response)
            except Exception as exc:
                if not _is_thinking_rejection(exc):
                    raise
                self._thinking_rejected_models.add(resolved_model)
                logger.debug(
                    "Model %s rejected thinking_budget=0 (%s); retrying without thinking_config.",
                    resolved_model,
                    exc,
                )

        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            raise TimeoutError(
                f"Visual grounding timed out after {eff_timeout:.1f}s before fallback retry."
            )
        fallback_config = self._make_config(thinking_cfg=None, remaining_s=remaining)
        response = client.models.generate_content(
            model=resolved_model,
            contents=[image_part, prompt],
            config=fallback_config,
        )
        return _parse_ground_response(response)

    async def locate_async(
        self,
        *,
        png_bytes: bytes,
        target_description: str,
        window_title: str = "",
        som_legend: str = "",
        model: str | None = None,
        timeout_s: float | None = None,
    ) -> VisualGroundResult:
        """Async lock-free Gemini grounding with strict asyncio + HTTP timeout."""
        if not png_bytes:
            raise ValueError("png_bytes must not be empty.")
        eff_timeout = max(0.2, float(self._timeout_s if timeout_s is None else timeout_s))
        deadline = time.monotonic() + eff_timeout
        resolved_model = resolve_vision_ground_model(model or self._model)
        client = self._get_client()

        aio_models = getattr(getattr(client, "aio", None), "models", None)
        aio_generate = getattr(aio_models, "generate_content", None)
        if not callable(aio_generate):
            return await _run_sync_callable_async(
                lambda: self.locate(
                    png_bytes=png_bytes,
                    target_description=target_description,
                    window_title=window_title,
                    som_legend=som_legend,
                    model=resolved_model,
                    timeout_s=eff_timeout,
                ),
                timeout_s=eff_timeout,
            )

        image_part = types.Part.from_bytes(data=png_bytes, mime_type="image/png")
        prompt = self._build_prompt(
            target_description=target_description,
            window_title=window_title,
            som_legend=som_legend,
        )

        thinking_cfg = (
            None if resolved_model in self._thinking_rejected_models else self._build_thinking_cfg()
        )
        if thinking_cfg is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                raise TimeoutError(f"Visual grounding timed out after {eff_timeout:.1f}s.")
            config = self._make_config(thinking_cfg=thinking_cfg, remaining_s=remaining)
            try:
                response = await asyncio.wait_for(
                    aio_generate(
                        model=resolved_model,
                        contents=[image_part, prompt],
                        config=config,
                    ),
                    timeout=remaining,
                )
                return _parse_ground_response(response)
            except TimeoutError as exc:
                raise TimeoutError(
                    f"Visual grounding request timed out after {eff_timeout:.1f}s."
                ) from exc
            except Exception as exc:
                if not _is_thinking_rejection(exc):
                    raise
                self._thinking_rejected_models.add(resolved_model)
                logger.debug(
                    "Model %s rejected thinking_budget=0 (%s); retrying without thinking_config.",
                    resolved_model,
                    exc,
                )

        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            raise TimeoutError(
                f"Visual grounding timed out after {eff_timeout:.1f}s before fallback retry."
            )
        fallback_config = self._make_config(thinking_cfg=None, remaining_s=remaining)
        try:
            response = await asyncio.wait_for(
                aio_generate(
                    model=resolved_model,
                    contents=[image_part, prompt],
                    config=fallback_config,
                ),
                timeout=remaining,
            )
        except TimeoutError as exc:
            raise TimeoutError(
                f"Visual grounding request timed out after {eff_timeout:.1f}s."
            ) from exc
        return _parse_ground_response(response)


_default_vision_grounder_backend: VisionGrounderBackend | None = None
_backend_lock = threading.Lock()


def get_default_vision_grounder_backend() -> VisionGrounderBackend:
    """Return the process-wide default VisionGrounderBackend."""
    global _default_vision_grounder_backend
    with _backend_lock:
        if _default_vision_grounder_backend is None:
            _default_vision_grounder_backend = GeminiVisionGrounderBackend()
        return _default_vision_grounder_backend


def set_default_vision_grounder_backend(backend: VisionGrounderBackend | None) -> None:
    """Override or reset the process-wide default VisionGrounderBackend (useful in tests)."""
    global _default_vision_grounder_backend
    with _backend_lock:
        _default_vision_grounder_backend = backend


def _extract_element_physical_box(elem: dict[str, Any]) -> tuple[int, int, int, int] | None:
    """Extract physical screen (left, top, right, bottom) from a UIA/OCR element dict."""
    raw_bbox = elem.get("bbox")
    if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
        try:
            l_val, t_val, r_val, b_val = (int(raw_bbox[i]) for i in range(4))
            if r_val > l_val and b_val > t_val:
                return (l_val, t_val, r_val, b_val)
        except (TypeError, ValueError):
            pass

    raw_bounds = elem.get("bounds")
    if isinstance(raw_bounds, dict):
        try:
            bx = int(raw_bounds.get("x", 0))
            by = int(raw_bounds.get("y", 0))
            bw = int(raw_bounds.get("width", 0))
            bh = int(raw_bounds.get("height", 0))
            if bw > 0 and bh > 0:
                return (bx, by, bx + bw, by + bh)
        except (TypeError, ValueError):
            pass

    raw_center = elem.get("center")
    cx: int | None = None
    cy: int | None = None
    if isinstance(raw_center, dict) and "cx" in raw_center and "cy" in raw_center:
        with contextlib.suppress(TypeError, ValueError):
            cx = int(raw_center["cx"])
            cy = int(raw_center["cy"])
    elif "cx" in elem and "cy" in elem:
        with contextlib.suppress(TypeError, ValueError):
            cx = int(elem["cx"])
            cy = int(elem["cy"])
    elif "x" in elem and "y" in elem:
        with contextlib.suppress(TypeError, ValueError):
            cx = int(elem["x"])
            cy = int(elem["y"])

    if cx is not None and cy is not None:
        return (cx - 8, cy - 8, cx + 8, cy + 8)
    return None


def _draw_pill_label(
    draw: ImageDraw.ImageDraw,
    font: ImageFont.ImageFont | ImageFont.FreeTypeFont,
    *,
    x: int,
    y: int,
    text: str,
    img_w: int,
    img_h: int,
    bg_rgba: tuple[int, int, int, int],
    fg_rgba: tuple[int, int, int, int] = (255, 255, 255, 235),
) -> None:
    """Draw a compact, image-clamped text badge onto an RGBA overlay."""
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = max(1, int(bbox[2] - bbox[0]))
    th = max(1, int(bbox[3] - bbox[1]))
    pad_x = 3
    pad_y = 1
    pill_w = tw + pad_x * 2
    pill_h = th + pad_y * 2
    px = max(0, min(max(0, img_w - pill_w), int(x)))
    py = max(0, min(max(0, img_h - pill_h), int(y)))
    draw.rectangle((px, py, px + pill_w, py + pill_h), fill=bg_rgba)
    draw.text((px + pad_x, py + pad_y - int(bbox[1])), text, fill=fg_rgba, font=font)


def render_som_overlay(
    png_bytes: bytes,
    *,
    elements: Sequence[dict[str, Any]],
    capture_bounds: tuple[int, int, int, int],
) -> tuple[bytes, str]:
    """Render subtle 0..1000 edge ticks and compact SoM tags onto a temporary image copy.

    Never mutates ``png_bytes`` in place. Returns ``(annotated_png_bytes, legend_text)``.
    """
    if not png_bytes:
        raise ValueError("png_bytes must not be empty.")

    with Image.open(io.BytesIO(png_bytes)) as src:
        base = src.convert("RGBA")

    img_w, img_h = base.size
    if (
        len(capture_bounds) == 4
        and capture_bounds[2] > capture_bounds[0]
        and capture_bounds[3] > capture_bounds[1]
    ):
        cap_left, cap_top, cap_right, cap_bottom = (int(v) for v in capture_bounds)
    else:
        cap_left, cap_top, cap_right, cap_bottom = 0, 0, max(1, img_w), max(1, img_h)

    cap_w = max(1, cap_right - cap_left)
    cap_h = max(1, cap_bottom - cap_top)

    overlay = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()

    # Subtle 0..1000 coordinate ruler ticks along top and left edges
    tick_line_rgba = (255, 255, 255, 170)
    tick_bg_rgba = (16, 24, 40, 150)
    for tick in _SOM_TICKS:
        tx = max(0, min(img_w - 1, round((tick / 1000.0) * max(1, img_w - 1))))
        draw.line([(tx, 0), (tx, min(img_h - 1, 6))], fill=tick_line_rgba, width=1)
        _draw_pill_label(
            draw,
            font,
            x=tx + 2 if tick < 1000 else max(0, tx - 28),
            y=2,
            text=str(tick),
            img_w=img_w,
            img_h=img_h,
            bg_rgba=tick_bg_rgba,
        )

    for tick in _SOM_TICKS:
        if tick == 0:
            continue
        ty = max(0, min(img_h - 1, round((tick / 1000.0) * max(1, img_h - 1))))
        draw.line([(0, ty), (min(img_w - 1, 6), ty)], fill=tick_line_rgba, width=1)
        _draw_pill_label(
            draw,
            font,
            x=4,
            y=ty + 2 if tick < 1000 else max(0, ty - 14),
            text=str(tick),
            img_w=img_w,
            img_h=img_h,
            bg_rgba=tick_bg_rgba,
        )

    legend_lines: list[str] = []
    rendered_count = 0
    for elem in elements:
        if rendered_count >= MAX_SOM_ELEMENTS:
            break
        if not isinstance(elem, dict):
            continue
        ref = str(elem.get("ref") or "").strip()
        if not ref:
            continue
        phys_box = _extract_element_physical_box(elem)
        if phys_box is None:
            continue

        bx1, by1, bx2, by2 = phys_box
        ix1 = round(((bx1 - cap_left) / cap_w) * img_w)
        iy1 = round(((by1 - cap_top) / cap_h) * img_h)
        ix2 = round(((bx2 - cap_left) / cap_w) * img_w)
        iy2 = round(((by2 - cap_top) / cap_h) * img_h)

        # Skip elements completely outside the captured window image
        if ix2 <= 0 or iy2 <= 0 or ix1 >= img_w or iy1 >= img_h:
            continue

        cx1 = max(0, min(img_w - 1, ix1))
        cy1 = max(0, min(img_h - 1, iy1))
        cx2 = max(cx1 + 1, min(img_w, ix2))
        cy2 = max(cy1 + 1, min(img_h, iy2))

        is_ocr = ref.lower().startswith("o")
        border_rgba = (245, 158, 11, 130) if is_ocr else (56, 189, 248, 130)
        badge_rgba = (180, 83, 9, 195) if is_ocr else (3, 105, 161, 195)

        draw.rectangle((cx1, cy1, cx2, cy2), outline=border_rgba, width=1)
        _draw_pill_label(
            draw,
            font,
            x=cx1,
            y=max(0, cy1 - 12),
            text=ref,
            img_w=img_w,
            img_h=img_h,
            bg_rgba=badge_rgba,
        )

        nx = max(0, min(1000, round((((bx1 + bx2) / 2.0) - cap_left) / cap_w * 1000.0)))
        ny = max(0, min(1000, round((((by1 + by2) / 2.0) - cap_top) / cap_h * 1000.0)))
        role = str(elem.get("role") or ("ocr_text" if is_ocr else "element")).strip()
        raw_label = str(elem.get("name") or elem.get("text") or "").strip().replace("\n", " ")
        label = raw_label[:40]
        if label:
            legend_lines.append(f"{ref} [{role}] {label!r} @({nx},{ny})")
        else:
            legend_lines.append(f"{ref} [{role}] @({nx},{ny})")
        rendered_count += 1

    composited = Image.alpha_composite(base, overlay).convert("RGB")
    out_buf = io.BytesIO()
    composited.save(out_buf, format="PNG", compress_level=1)
    return out_buf.getvalue(), "\n".join(legend_lines)


def _validate_finite_number(val: Any, label: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{label} must be a finite number, got {type(val).__name__}.")
    num = float(val)
    if not math.isfinite(num):
        raise ValueError(f"{label} must be finite, got {val!r}.")
    return num


def validate_and_map_box_2d(
    box_2d: Any,
    capture_bounds: tuple[int, int, int, int],
) -> tuple[list[int], tuple[int, int, int, int], int, int]:
    """Validate 0..1000 ``[ymin, xmin, ymax, xmax]`` and map to physical screen pixels.

    Returns ``(normalized_box_2d, (p_left, p_top, p_right, p_bottom), px, py)``.
    """
    if not isinstance(capture_bounds, (tuple, list)) or len(capture_bounds) != 4:
        raise ValueError("capture_bounds must be a 4-tuple (left, top, right, bottom).")
    left, top, right, bottom = (int(capture_bounds[i]) for i in range(4))
    if right <= left or bottom <= top:
        raise ValueError(
            f"capture_bounds must have right > left and bottom > top, got {capture_bounds!r}."
        )

    if not isinstance(box_2d, (list, tuple)) or len(box_2d) != 4:
        raise ValueError("box_2d must be a 4-element [ymin, xmin, ymax, xmax] list.")

    ymin_f = _validate_finite_number(box_2d[0], "box_2d[0] (ymin)")
    xmin_f = _validate_finite_number(box_2d[1], "box_2d[1] (xmin)")
    ymax_f = _validate_finite_number(box_2d[2], "box_2d[2] (ymax)")
    xmax_f = _validate_finite_number(box_2d[3], "box_2d[3] (xmax)")

    if not (0.0 <= ymin_f < ymax_f <= 1000.0):
        raise ValueError(
            f"box_2d vertical coordinates must satisfy 0 <= ymin < ymax <= 1000, got "
            f"[{ymin_f}, {ymax_f}]."
        )
    if not (0.0 <= xmin_f < xmax_f <= 1000.0):
        raise ValueError(
            f"box_2d horizontal coordinates must satisfy 0 <= xmin < xmax <= 1000, got "
            f"[{xmin_f}, {xmax_f}]."
        )

    ymin = max(0, min(999, round(ymin_f)))
    xmin = max(0, min(999, round(xmin_f)))
    ymax = max(ymin + 1, min(1000, round(ymax_f)))
    xmax = max(xmin + 1, min(1000, round(xmax_f)))
    norm_box = [ymin, xmin, ymax, xmax]

    cap_w = right - left
    cap_h = bottom - top

    raw_px = left + round(((xmin_f + xmax_f) / 2.0) / 1000.0 * cap_w)
    raw_py = top + round(((ymin_f + ymax_f) / 2.0) / 1000.0 * cap_h)
    px = max(left, min(right - 1, raw_px))
    py = max(top, min(bottom - 1, raw_py))

    p_left = max(left, min(right - 1, left + round((xmin_f / 1000.0) * cap_w)))
    p_top = max(top, min(bottom - 1, top + round((ymin_f / 1000.0) * cap_h)))
    p_right = max(p_left + 1, min(right, left + round((xmax_f / 1000.0) * cap_w)))
    p_bottom = max(p_top + 1, min(bottom, top + round((ymax_f / 1000.0) * cap_h)))

    return norm_box, (p_left, p_top, p_right, p_bottom), px, py


def _strip_binary_keys(payload: dict[str, Any]) -> dict[str, Any]:
    """Defensively ensure no binary/image payloads leak into returned dicts."""
    for key in _BINARY_RESPONSE_KEYS:
        payload.pop(key, None)
    return payload


def _resolve_capture_bounds(
    *,
    capture_bounds: tuple[int, int, int, int] | None,
    win_bounds: tuple[int, int, int, int] | None,
    hwnd: int,
    img_w: int,
    img_h: int,
    window_bounds_fn: Any,
) -> tuple[int, int, int, int]:
    """Select the most accurate physical DWM bounds available for coordinate mapping."""
    for candidate in (capture_bounds, win_bounds):
        if (
            isinstance(candidate, (tuple, list))
            and len(candidate) == 4
            and int(candidate[2]) > int(candidate[0])
            and int(candidate[3]) > int(candidate[1])
        ):
            return (int(candidate[0]), int(candidate[1]), int(candidate[2]), int(candidate[3]))
    if window_bounds_fn is not None and hwnd > 0:
        with contextlib.suppress(Exception):
            fb = window_bounds_fn(hwnd)
            if (
                isinstance(fb, (tuple, list))
                and len(fb) == 4
                and int(fb[2]) > int(fb[0])
                and int(fb[3]) > int(fb[1])
            ):
                return (int(fb[0]), int(fb[1]), int(fb[2]), int(fb[3]))
    return (0, 0, max(1, img_w), max(1, img_h))


def _run_sync_with_timeout_and_cancel(
    fn: Callable[[], Any],
    *,
    timeout_s: float,
    cancel_event: threading.Event | None = None,
) -> Any:
    """Execute a synchronous callable on a daemon thread with hard timeout and cancellation."""
    from clea.tools.windows_os import _check_cancelled

    _check_cancelled(cancel_event)
    eff_timeout = max(0.05, float(timeout_s))
    done = threading.Event()
    box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["exc"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=_worker, name="clea-vision-ground", daemon=True)
    thread.start()

    deadline = time.monotonic() + eff_timeout
    while not done.is_set():
        _check_cancelled(cancel_event)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Visual grounding timed out after {eff_timeout:.1f}s.")
        done.wait(timeout=min(0.025, remaining))

    _check_cancelled(cancel_event)
    if "exc" in box:
        raise box["exc"]
    return box.get("result")


async def _run_sync_callable_async(
    fn: Callable[[], Any],
    *,
    timeout_s: float,
    cancel_event: threading.Event | None = None,
) -> Any:
    """Run a sync grounder callable off-loop on a daemon thread with asyncio timeout & cancel."""
    from clea.tools.windows_os import _check_cancelled

    _check_cancelled(cancel_event)
    eff_timeout = max(0.05, float(timeout_s))
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[Any] = loop.create_future()

    def _set_result_safe(res: Any) -> None:
        if not fut.done():
            fut.set_result(res)

    def _set_exception_safe(exc: BaseException) -> None:
        if not fut.done():
            fut.set_exception(exc)

    def _worker() -> None:
        try:
            res = fn()
        except BaseException as exc:  # noqa: BLE001
            if not fut.done() and not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_exception_safe, exc)
        else:
            if not fut.done() and not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_result_safe, res)

    thread = threading.Thread(target=_worker, name="clea-vision-ground-async", daemon=True)
    thread.start()

    deadline = time.monotonic() + eff_timeout
    try:
        while not fut.done():
            _check_cancelled(cancel_event)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Visual grounding timed out after {eff_timeout:.1f}s.")
            with contextlib.suppress(TimeoutError):
                return await asyncio.wait_for(asyncio.shield(fut), timeout=min(0.05, remaining))

        _check_cancelled(cancel_event)
        return fut.result()
    finally:
        if not fut.done():
            fut.cancel()


def _validate_locate_inputs(
    target_description: str,
    app_name: str | None,
    action: str,
    min_confidence: float,
    timeout_s: float,
) -> tuple[str, str | None, str, float, float]:
    if not isinstance(target_description, str) or not target_description.strip():
        raise ValueError("target_description must be a non-empty string.")
    cleaned_target = target_description.strip()

    if not isinstance(action, str) or not action.strip():
        raise ValueError("action must be a non-empty string.")
    norm_action = action.strip().lower()
    if norm_action not in VALID_VISUAL_GROUND_ACTIONS:
        raise ValueError(
            f"Unsupported visual ground action {action!r}; "
            f"must be one of {sorted(VALID_VISUAL_GROUND_ACTIONS)}."
        )

    if app_name is not None and not isinstance(app_name, str):
        raise ValueError("app_name must be a string when provided.")
    cleaned_app = app_name.strip() if app_name is not None else None
    if cleaned_app == "":
        raise ValueError("app_name must not be empty when provided.")

    if isinstance(min_confidence, bool) or not isinstance(min_confidence, (int, float)):
        raise ValueError("min_confidence must be a number.")
    threshold = float(min_confidence)
    if not math.isfinite(threshold):
        raise ValueError("min_confidence must be a finite number.")

    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise ValueError("timeout_s must be a number.")
    eff_timeout = float(timeout_s)
    if not math.isfinite(eff_timeout) or eff_timeout <= 0:
        raise ValueError("timeout_s must be a positive finite number.")

    return cleaned_target, cleaned_app, norm_action, threshold, eff_timeout


def _prepare_visual_grounding_capture(
    *,
    cleaned_app: str | None,
    norm_action: str,
    include_som_overlay: bool,
    vision_backend: Any,
    focus_backend: Any,
    user32: Any,
    window_bounds_fn: Any,
    cancel_event: threading.Event | None,
    t0: float,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Phase 1 (fast local DWM capture, lock-free): capture screenshot and build SoM overlay.

    Returns ``(prepared_ctx, early_error_result)``.
    """
    from clea.tools.windows_os import (
        _check_cancelled,
        _check_interactive_desktop,
        _ensure_window_foreground,
        _get_win32_user32,
        get_fresh_refs_for_hwnd,
    )

    _check_cancelled(cancel_event)

    resolved_vision = (
        vision_backend
        if vision_backend is not None
        else get_default_screen_vision_service().backend
    )
    if isinstance(resolved_vision, Win32ScreenVisionBackend) and sys.platform == "win32":
        non_default = _check_interactive_desktop()
        if non_default is not None:
            return None, _strip_binary_keys(
                {
                    "ok": False,
                    "found": False,
                    "status": "non_interactive_desktop",
                    "action": norm_action,
                    "goal_verified": False,
                    "verification_scope": "dispatch_only",
                    "error": (
                        f"Screen capture is unavailable on non-interactive desktop '{non_default}'."
                    ),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            )

    win = (
        resolved_vision.find_window(cleaned_app)
        if cleaned_app
        else resolved_vision.get_foreground_window()
    )
    if win is None:
        return None, _strip_binary_keys(
            {
                "ok": False,
                "found": False,
                "status": "not_found",
                "action": norm_action,
                "goal_verified": False,
                "verification_scope": "dispatch_only",
                "error": (
                    f"No window matching '{cleaned_app}' was found."
                    if cleaned_app
                    else "No active foreground window was found."
                ),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        )

    if resolved_vision.is_minimized(win.hwnd):
        return None, _strip_binary_keys(
            {
                "ok": False,
                "found": False,
                "status": "minimized",
                "action": norm_action,
                "hwnd": win.hwnd,
                "window_title": win.title,
                "goal_verified": False,
                "verification_scope": "dispatch_only",
                "error": f"Window '{win.title}' is minimized; restore it before grounding.",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        )

    _check_cancelled(cancel_event)

    from clea.tools.guards import Win32FocusPreconditionBackend

    is_live_focus_backend = focus_backend is None or (
        isinstance(focus_backend, Win32FocusPreconditionBackend)
        and isinstance(getattr(focus_backend, "_user32", None), ctypes.CDLL)
    )
    if (
        cleaned_app
        and norm_action != "locate"
        and isinstance(resolved_vision, Win32ScreenVisionBackend)
        and sys.platform == "win32"
        and is_live_focus_backend
        and (user32 is None or isinstance(user32, ctypes.CDLL))
    ):
        with contextlib.suppress(Exception):
            live_u32 = (
                user32
                if isinstance(user32, ctypes.CDLL)
                else (
                    getattr(focus_backend, "_user32", None)
                    if isinstance(focus_backend, Win32FocusPreconditionBackend)
                    else None
                )
            )
            _ensure_window_foreground(win.hwnd, live_u32 or _get_win32_user32(None))

    try:
        capture = resolved_vision.capture_window_png(win.hwnd)
    except Exception as exc:
        return None, _strip_binary_keys(
            {
                "ok": False,
                "found": False,
                "status": "error",
                "action": norm_action,
                "hwnd": win.hwnd,
                "window_title": win.title,
                "goal_verified": False,
                "verification_scope": "dispatch_only",
                "error": f"Failed capturing window '{win.title}': {exc}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        )

    png_bytes = capture.png_bytes
    img_w, img_h = int(capture.width), int(capture.height)
    if max(img_w, img_h) > MAX_VISION_DIMENSION:
        png_bytes, (img_w, img_h) = _downscale_png(png_bytes, MAX_VISION_DIMENSION)

    window_title = str(capture.window_title or win.title or "")
    capture_bounds = _resolve_capture_bounds(
        capture_bounds=getattr(capture, "capture_bounds", None),
        win_bounds=getattr(win, "bounds", None),
        hwnd=win.hwnd,
        img_w=img_w,
        img_h=img_h,
        window_bounds_fn=window_bounds_fn,
    )

    som_legend = ""
    probe_png_bytes = png_bytes
    if include_som_overlay:
        fresh_elements: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            fresh_elements = list(get_fresh_refs_for_hwnd(win.hwnd) or [])
        probe_png_bytes, som_legend = render_som_overlay(
            png_bytes,
            elements=fresh_elements,
            capture_bounds=capture_bounds,
        )

    _check_cancelled(cancel_event)

    return {
        "hwnd": win.hwnd,
        "window_title": window_title,
        "capture_bounds": capture_bounds,
        "probe_png_bytes": probe_png_bytes,
        "som_legend": som_legend,
    }, None


def _finalize_visual_grounding(
    *,
    raw_ground: dict[str, Any] | VisualGroundResult,
    cleaned_target: str,
    norm_action: str,
    include_som_overlay: bool,
    resolved_model: str,
    threshold: float,
    hwnd: int,
    window_title: str,
    capture_bounds: tuple[int, int, int, int],
    t0: float,
) -> tuple[dict[str, Any], bool]:
    """Validate grounder output, register ``v#`` ref, and return ``(result_dict, can_act)``."""
    from clea.tools.windows_os import register_visual_target_ref

    ground_res = (
        raw_ground
        if isinstance(raw_ground, VisualGroundResult)
        else VisualGroundResult.model_validate(raw_ground)
    )

    raw_confidence = float(ground_res.confidence)
    confidence_is_finite = math.isfinite(raw_confidence)
    confidence = raw_confidence if confidence_is_finite else 0.0

    if not ground_res.found:
        return (
            _strip_binary_keys(
                {
                    "ok": False,
                    "found": False,
                    "status": "not_found",
                    "action": norm_action,
                    "model": resolved_model,
                    "hwnd": hwnd,
                    "window_title": window_title,
                    "matched_label": ground_res.matched_label,
                    "confidence": confidence,
                    "reason": ground_res.reason or "Target was not found visually.",
                    "goal_verified": False,
                    "verification_scope": "dispatch_only",
                    "error": ground_res.reason
                    or f"Target {cleaned_target!r} not found visually in '{window_title}'.",
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            ),
            False,
        )

    if not confidence_is_finite or confidence < threshold:
        reason_text = (
            "Visual grounding returned non-finite confidence."
            if not confidence_is_finite
            else (
                ground_res.reason or f"Confidence {confidence:.2f} below threshold {threshold:.2f}."
            )
        )
        error_text = (
            "Visual grounding confidence is non-finite and was rejected."
            if not confidence_is_finite
            else (
                f"Visual grounding confidence {confidence:.2f} is below "
                f"min_confidence {threshold:.2f}."
            )
        )
        return (
            _strip_binary_keys(
                {
                    "ok": False,
                    "found": False,
                    "status": "low_confidence",
                    "action": norm_action,
                    "model": resolved_model,
                    "hwnd": hwnd,
                    "window_title": window_title,
                    "matched_label": ground_res.matched_label,
                    "confidence": confidence,
                    "min_confidence": threshold,
                    "reason": reason_text,
                    "goal_verified": False,
                    "verification_scope": "dispatch_only",
                    "error": error_text,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            ),
            False,
        )

    try:
        norm_box, phys_bbox, px, py = validate_and_map_box_2d(ground_res.box_2d, capture_bounds)
    except ValueError as exc:
        return (
            _strip_binary_keys(
                {
                    "ok": False,
                    "found": False,
                    "status": "not_found",
                    "action": norm_action,
                    "model": resolved_model,
                    "hwnd": hwnd,
                    "window_title": window_title,
                    "matched_label": ground_res.matched_label,
                    "confidence": confidence,
                    "reason": f"Invalid box_2d from visual grounder: {exc}",
                    "goal_verified": False,
                    "verification_scope": "dispatch_only",
                    "error": f"Visual grounder returned invalid box_2d: {exc}",
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            ),
            False,
        )

    label_name = (ground_res.matched_label or cleaned_target).strip()
    v_ref = register_visual_target_ref(
        hwnd=hwnd,
        window_title=window_title,
        name=label_name,
        bbox=phys_bbox,
        cx=px,
        cy=py,
        capture_bounds=capture_bounds,
        confidence=confidence,
    )

    result: dict[str, Any] = {
        "ok": True,
        "found": True,
        "status": "located",
        "action": norm_action,
        "ref": v_ref,
        "role": "visual_target",
        "name": label_name,
        "matched_label": label_name,
        "target_description": cleaned_target,
        "model": resolved_model,
        "confidence": confidence,
        "reason": ground_res.reason,
        "box_2d": norm_box,
        "bbox": list(phys_bbox),
        "physical_x": px,
        "physical_y": py,
        "cx": px,
        "cy": py,
        "x": px,
        "y": py,
        "hwnd": hwnd,
        "window_title": window_title,
        "capture_bounds": list(capture_bounds),
        "som_used": bool(include_som_overlay),
        "goal_verified": norm_action == "locate",
        "verification_scope": "dispatch_only",
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
    return _strip_binary_keys(result), (norm_action != "locate")


def _execute_visual_grounding_action(
    *,
    result: dict[str, Any],
    norm_action: str,
    hwnd: int,
    focus_backend: Any,
    user32: Any,
    view_fingerprint_fn: Any,
    window_bounds_fn: Any,
    cancel_event: threading.Event | None,
    sleep_fn: Any,
    t0: float,
) -> dict[str, Any]:
    """Phase 3 (brief OS action dispatch): invoke ``ui_act`` on the registered ``v#`` ref."""
    from clea.tools.windows_os import _check_cancelled, ui_act

    _check_cancelled(cancel_event)

    act_res = ui_act(
        ref=str(result["ref"]),
        action=norm_action,
        focus_backend=focus_backend,
        expected_hwnd=hwnd,
        user32=user32,
        view_fingerprint_fn=view_fingerprint_fn,
        window_bounds_fn=window_bounds_fn,
        cancel_event=cancel_event,
        sleep_fn=sleep_fn,
    )

    out = dict(result)
    out["ok"] = bool(act_res.get("ok", False))
    out["status"] = str(act_res.get("status") or ("completed" if out["ok"] else "error"))
    for passthrough_key in (
        "method",
        "stale_ref",
        "expected_bounds",
        "actual_bounds",
        "aborted_precondition",
        "cancelled",
        "error",
        "view_changed",
        "visual_delta",
        "heading_before",
        "heading_after",
        "goal_verified",
        "verification_scope",
        "refs_stale",
        "snapshot_id",
        "diff",
        "active_hwnd",
        "active_window_title",
    ):
        if passthrough_key in act_res:
            out[passthrough_key] = act_res[passthrough_key]
    if "reason" in act_res and act_res["reason"]:
        out["reason"] = act_res["reason"]
    if "goal_verified" not in act_res:
        out["goal_verified"] = False

    out["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    return _strip_binary_keys(out)


def _is_timeout_exception(exc: BaseException) -> bool:
    """Return True for builtin TimeoutError as well as httpx/aiohttp timeout exceptions."""
    if isinstance(exc, TimeoutError):
        return True
    type_names = {cls.__name__ for cls in type(exc).__mro__}
    return bool(
        type_names
        & {
            "TimeoutException",
            "ReadTimeout",
            "ConnectTimeout",
            "WriteTimeout",
            "PoolTimeout",
            "ServerTimeoutError",
        }
    )


def _format_grounding_exception(
    exc: Exception,
    *,
    norm_action: str,
    resolved_model: str,
    hwnd: int,
    window_title: str,
    t0: float,
) -> dict[str, Any]:
    is_timeout = _is_timeout_exception(exc)
    return _strip_binary_keys(
        {
            "ok": False,
            "found": False,
            "status": "timeout" if is_timeout else "error",
            "action": norm_action,
            "model": resolved_model,
            "hwnd": hwnd,
            "window_title": window_title,
            "goal_verified": False,
            "verification_scope": "dispatch_only",
            "error": (str(exc) if is_timeout else f"Visual grounding failed: {exc}"),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    )


def locate_visual_target(
    target_description: str,
    app_name: str | None = None,
    action: Literal["locate", "click", "double_click", "right_click"] = "locate",
    include_som_overlay: bool = True,
    *,
    grounder_backend: VisionGrounderBackend | None = None,
    vision_backend: Any = None,
    focus_backend: Any = None,
    user32: Any = None,
    view_fingerprint_fn: Any = None,
    window_bounds_fn: Any = None,
    model: str | None = None,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    cancel_event: threading.Event | None = None,
    sleep_fn: Any = None,
    timeout_s: float = DEFAULT_VISION_GROUND_TIMEOUT_S,
) -> dict[str, Any]:
    """Capture one DWM-cropped window screenshot, ground target visually, and optionally act.

    Returns compact JSON metadata only (never image bytes or base64 attachments).
    """
    from clea.tools.windows_os import ActionCancelledError

    t0 = time.perf_counter()
    cleaned_target, cleaned_app, norm_action, threshold, eff_timeout = _validate_locate_inputs(
        target_description, app_name, action, min_confidence, timeout_s
    )

    backend = grounder_backend or get_default_vision_grounder_backend()
    if is_local_only_route() and isinstance(backend, GeminiVisionGrounderBackend):
        return {
            "ok": False,
            "found": False,
            "status": "blocked_local_only",
            "error": "local_only_cloud_blocked",
            "reason": (
                "Cloud visual grounding (locate_visual_target) is blocked when "
                "model_route='local_only'."
            ),
            "action": norm_action,
            "goal_verified": False,
        }

    ctx, early_err = _prepare_visual_grounding_capture(
        cleaned_app=cleaned_app,
        norm_action=norm_action,
        include_som_overlay=include_som_overlay,
        vision_backend=vision_backend,
        focus_backend=focus_backend,
        user32=user32,
        window_bounds_fn=window_bounds_fn,
        cancel_event=cancel_event,
        t0=t0,
    )
    if early_err is not None or ctx is None:
        return early_err or {
            "ok": False,
            "found": False,
            "status": "error",
            "action": norm_action,
            "goal_verified": False,
        }

    resolved_model = resolve_vision_ground_model(model)

    def _invoke_backend() -> dict[str, Any] | VisualGroundResult:
        locate_kwargs: dict[str, Any] = {
            "png_bytes": ctx["probe_png_bytes"],
            "target_description": cleaned_target,
            "window_title": ctx["window_title"],
            "som_legend": ctx["som_legend"],
            "model": resolved_model,
        }
        with contextlib.suppress(ValueError, TypeError):
            sig = inspect.signature(backend.locate)
            if "timeout_s" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                locate_kwargs["timeout_s"] = eff_timeout
        return backend.locate(**locate_kwargs)

    try:
        raw_ground = _run_sync_with_timeout_and_cancel(
            _invoke_backend,
            timeout_s=eff_timeout,
            cancel_event=cancel_event,
        )
    except ActionCancelledError:
        raise
    except Exception as exc:
        return _format_grounding_exception(
            exc,
            norm_action=norm_action,
            resolved_model=resolved_model,
            hwnd=ctx["hwnd"],
            window_title=ctx["window_title"],
            t0=t0,
        )

    result, can_act = _finalize_visual_grounding(
        raw_ground=raw_ground,
        cleaned_target=cleaned_target,
        norm_action=norm_action,
        include_som_overlay=include_som_overlay,
        resolved_model=resolved_model,
        threshold=threshold,
        hwnd=ctx["hwnd"],
        window_title=ctx["window_title"],
        capture_bounds=ctx["capture_bounds"],
        t0=t0,
    )
    if not can_act:
        return result

    return _execute_visual_grounding_action(
        result=result,
        norm_action=norm_action,
        hwnd=ctx["hwnd"],
        focus_backend=focus_backend,
        user32=user32,
        view_fingerprint_fn=view_fingerprint_fn,
        window_bounds_fn=window_bounds_fn,
        cancel_event=cancel_event,
        sleep_fn=sleep_fn,
        t0=t0,
    )


async def locate_visual_target_async(
    target_description: str,
    app_name: str | None = None,
    action: Literal["locate", "click", "double_click", "right_click"] = "locate",
    include_som_overlay: bool = True,
    *,
    grounder_backend: VisionGrounderBackend | None = None,
    vision_backend: Any = None,
    focus_backend: Any = None,
    user32: Any = None,
    view_fingerprint_fn: Any = None,
    window_bounds_fn: Any = None,
    model: str | None = None,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    cancel_event: threading.Event | None = None,
    sleep_fn: Any = None,
    timeout_s: float = DEFAULT_VISION_GROUND_TIMEOUT_S,
    action_lock: asyncio.Lock | None = None,
    before_state_capture: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Lock-free 3-phase async visual grounding.

    Phase 1 (DWM capture) and Phase 2 (cloud Gemini call with strict hard timeout) NEVER hold
    ``action_lock``. Only Phase 3 (``ui_act`` when ``action != 'locate'``) briefly acquires
    ``action_lock`` so concurrent/queued OS input calls are never starved.
    """
    from clea.tools.windows_os import ActionCancelledError, _check_cancelled

    t0 = time.perf_counter()
    cleaned_target, cleaned_app, norm_action, threshold, eff_timeout = _validate_locate_inputs(
        target_description, app_name, action, min_confidence, timeout_s
    )

    backend = grounder_backend or get_default_vision_grounder_backend()
    if is_local_only_route() and isinstance(backend, GeminiVisionGrounderBackend):
        return (
            {
                "ok": False,
                "found": False,
                "status": "blocked_local_only",
                "error": "local_only_cloud_blocked",
                "reason": (
                    "Cloud visual grounding (locate_visual_target) is blocked when "
                    "model_route='local_only'."
                ),
                "action": norm_action,
                "goal_verified": False,
            },
            None,
        )

    # Phase 1: fast local DWM screenshot capture (lock-free)
    ctx, early_err = await asyncio.to_thread(
        _prepare_visual_grounding_capture,
        cleaned_app=cleaned_app,
        norm_action=norm_action,
        include_som_overlay=include_som_overlay,
        vision_backend=vision_backend,
        focus_backend=focus_backend,
        user32=user32,
        window_bounds_fn=window_bounds_fn,
        cancel_event=cancel_event,
        t0=t0,
    )
    if early_err is not None or ctx is None:
        return (
            early_err
            or {
                "ok": False,
                "found": False,
                "status": "error",
                "action": norm_action,
                "goal_verified": False,
            },
            None,
        )

    # Phase 2: lock-free cloud Gemini inference with strict hard timeout & cancellation
    resolved_model = resolve_vision_ground_model(model)

    async def _run_inference() -> dict[str, Any] | VisualGroundResult:
        _check_cancelled(cancel_event)
        locate_async_fn = getattr(backend, "locate_async", None)
        if callable(locate_async_fn):
            async_kwargs: dict[str, Any] = {
                "png_bytes": ctx["probe_png_bytes"],
                "target_description": cleaned_target,
                "window_title": ctx["window_title"],
                "som_legend": ctx["som_legend"],
                "model": resolved_model,
            }
            with contextlib.suppress(ValueError, TypeError):
                sig = inspect.signature(locate_async_fn)
                if "timeout_s" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    async_kwargs["timeout_s"] = eff_timeout
            coro = locate_async_fn(**async_kwargs)
            task = asyncio.ensure_future(coro)
            deadline = time.monotonic() + eff_timeout
            try:
                while not task.done():
                    _check_cancelled(cancel_event)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        task.cancel()
                        with contextlib.suppress(BaseException):
                            await task
                        raise TimeoutError(f"Visual grounding timed out after {eff_timeout:.1f}s.")
                    with contextlib.suppress(TimeoutError):
                        return await asyncio.wait_for(
                            asyncio.shield(task), timeout=min(0.05, remaining)
                        )
                _check_cancelled(cancel_event)
                return task.result()
            except BaseException:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task
                raise

        def _invoke_sync() -> dict[str, Any] | VisualGroundResult:
            locate_kwargs: dict[str, Any] = {
                "png_bytes": ctx["probe_png_bytes"],
                "target_description": cleaned_target,
                "window_title": ctx["window_title"],
                "som_legend": ctx["som_legend"],
                "model": resolved_model,
            }
            with contextlib.suppress(ValueError, TypeError):
                sig = inspect.signature(backend.locate)
                if "timeout_s" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    locate_kwargs["timeout_s"] = eff_timeout
            return backend.locate(**locate_kwargs)

        return await _run_sync_callable_async(
            _invoke_sync,
            timeout_s=eff_timeout,
            cancel_event=cancel_event,
        )

    try:
        raw_ground = await _run_inference()
    except (ActionCancelledError, asyncio.CancelledError):
        raise
    except Exception as exc:
        return (
            _format_grounding_exception(
                exc,
                norm_action=norm_action,
                resolved_model=resolved_model,
                hwnd=ctx["hwnd"],
                window_title=ctx["window_title"],
                t0=t0,
            ),
            None,
        )

    result, can_act = _finalize_visual_grounding(
        raw_ground=raw_ground,
        cleaned_target=cleaned_target,
        norm_action=norm_action,
        include_som_overlay=include_som_overlay,
        resolved_model=resolved_model,
        threshold=threshold,
        hwnd=ctx["hwnd"],
        window_title=ctx["window_title"],
        capture_bounds=ctx["capture_bounds"],
        t0=t0,
    )
    if not can_act:
        return result, None

    # Phase 3: briefly acquire action_lock ONLY for the actual click dispatch
    before_state: dict[str, Any] | None = None
    if action_lock is not None:
        async with action_lock:
            _check_cancelled(cancel_event)
            if before_state_capture is not None:
                before_state = await before_state_capture()
            acted = await asyncio.to_thread(
                _execute_visual_grounding_action,
                result=result,
                norm_action=norm_action,
                hwnd=ctx["hwnd"],
                focus_backend=focus_backend,
                user32=user32,
                view_fingerprint_fn=view_fingerprint_fn,
                window_bounds_fn=window_bounds_fn,
                cancel_event=cancel_event,
                sleep_fn=sleep_fn,
                t0=t0,
            )
            return acted, before_state

    _check_cancelled(cancel_event)
    if before_state_capture is not None:
        before_state = await before_state_capture()
    acted = await asyncio.to_thread(
        _execute_visual_grounding_action,
        result=result,
        norm_action=norm_action,
        hwnd=ctx["hwnd"],
        focus_backend=focus_backend,
        user32=user32,
        view_fingerprint_fn=view_fingerprint_fn,
        window_bounds_fn=window_bounds_fn,
        cancel_event=cancel_event,
        sleep_fn=sleep_fn,
        t0=t0,
    )
    return acted, before_state


_REAL_LOCATE_VISUAL_TARGET = locate_visual_target
