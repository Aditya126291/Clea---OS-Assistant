"""Gemini API provider using the google-genai Interactions API."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import time
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Any

from google import genai
from google.genai import types as genai_types

from clea.providers.base import LLMProvider, Message, StreamChunk, TokenUsage, ToolCall
from clea.tools.registry import ToolDefinition

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_GEMINI_MAX_OUTPUT_TOKENS = 8192
MIN_GEMINI_MAX_OUTPUT_TOKENS = 4096

_THINKING_LEVEL_MAP: dict[str, str] = {
    "none": "minimal",
    "minimal": "minimal",
    "min": "minimal",
    "low": "low",
    "medium": "medium",
    "med": "medium",
    "high": "high",
    "xhigh": "high",
    "max": "high",
}

_INTERACTION_STATUS_TO_FINISH_REASON: dict[str, str] = {
    "completed": "STOP",
    "requires_action": "STOP",
    "incomplete": "MAX_TOKENS",
    "budget_exceeded": "MAX_TOKENS",
    "requires_continuation": "MAX_TOKENS",
    "cancelled": "CANCELLED",
    "canceled": "CANCELLED",
    "failed": "ERROR",
}


def _normalize_gemini_thinking_level(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    return _THINKING_LEVEL_MAP.get(cleaned)


def _normalize_finish_reason(raw: Any) -> str | None:
    if raw is None:
        return None
    if hasattr(raw, "value") and isinstance(raw.value, str):
        val = raw.value
    elif hasattr(raw, "name") and isinstance(raw.name, str):
        val = raw.name
    else:
        val = str(raw)
    cleaned = val.strip()
    if not cleaned:
        return None
    if cleaned.startswith("FinishReason."):
        cleaned = cleaned.split(".", 1)[1]
    upper = cleaned.upper()
    if upper in {"LENGTH", "MAX_OUTPUT_TOKENS", "TOKEN_LIMIT"}:
        return "MAX_TOKENS"
    if upper in {"FINISH_REASON_UNSPECIFIED", "UNSPECIFIED"}:
        return None
    return upper


def _extract_finish_reason_from_event(event: Any) -> tuple[str | None, bool]:
    """Return ``(finish_reason, is_authoritative_candidate_reason)`` from an SSE event."""
    # Direct finish_reason on event / delta / step
    for obj in (
        event,
        getattr(event, "delta", None),
        getattr(event, "step", None),
    ):
        if obj is None:
            continue
        direct = _normalize_finish_reason(getattr(obj, "finish_reason", None))
        if direct is not None:
            return (direct, True)

    interaction = getattr(event, "interaction", None)
    if interaction is not None:
        direct_int = _normalize_finish_reason(getattr(interaction, "finish_reason", None))
        if direct_int is not None:
            return (direct_int, True)
        candidates = getattr(interaction, "candidates", None)
        if isinstance(candidates, (list, tuple)) and candidates:
            cand_fr = _normalize_finish_reason(getattr(candidates[0], "finish_reason", None))
            if cand_fr is not None:
                return (cand_fr, True)
        status_raw = getattr(interaction, "status", None)
        if status_raw is not None:
            status_norm = str(getattr(status_raw, "value", status_raw)).strip().lower()
            mapped = _INTERACTION_STATUS_TO_FINISH_REASON.get(status_norm)
            if mapped is not None:
                return (mapped, False)

    event_type = getattr(event, "event_type", None)
    if event_type == "interaction.status_update":
        status_raw = getattr(event, "status", None)
        if status_raw is not None:
            status_norm = str(getattr(status_raw, "value", status_raw)).strip().lower()
            mapped = _INTERACTION_STATUS_TO_FINISH_REASON.get(status_norm)
            if mapped is not None:
                return (mapped, False)
    elif event_type == "error":
        return ("ERROR", True)

    return (None, False)


def _to_gemini_tools(tools: list[ToolDefinition]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.input_schema,
        }
        for tool in tools
    ]


def _encode_message_image_base64(msg: Message, image_bytes: bytes) -> str:
    """Base64-encode a message image once per Message instance without global memory retention."""
    cached = getattr(msg, "_image_b64_cache", None)
    img_id = id(image_bytes)
    if cached is not None and cached[0] == img_id:
        return cached[1]
    encoded = base64.b64encode(image_bytes).decode("ascii")
    msg._image_b64_cache = (img_id, encoded)
    return encoded


def _to_gemini_steps(messages: list[Message]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "user":
            user_content: list[dict[str, Any]] = [{"type": "text", "text": msg.content}]
            img_bytes = getattr(msg, "image_bytes", None)
            if img_bytes:
                b64 = _encode_message_image_base64(msg, img_bytes)
                user_content.append(
                    {
                        "type": "image",
                        "data": b64,
                        "mime_type": getattr(msg, "image_mime_type", None) or "image/png",
                    }
                )
            steps.append(
                {
                    "type": "user_input",
                    "content": user_content,
                }
            )
        elif msg.role == "assistant":
            if getattr(msg, "thought_signature", None):
                steps.append(
                    {
                        "type": "thought",
                        "signature": msg.thought_signature,
                    }
                )
            if msg.content:
                steps.append(
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": msg.content}],
                    }
                )
            for call in msg.tool_calls:
                steps.append(
                    {
                        "type": "function_call",
                        "id": call.id,
                        "name": call.name,
                        "arguments": call.arguments,
                    }
                )
        elif msg.role == "tool":
            img_bytes = getattr(msg, "image_bytes", None)
            if img_bytes:
                b64 = _encode_message_image_base64(msg, img_bytes)
                steps.append(
                    {
                        "type": "function_result",
                        "call_id": msg.tool_call_id or "",
                        "name": msg.tool_name or "",
                        "result": [
                            {"type": "text", "text": msg.content},
                            {
                                "type": "image",
                                "data": b64,
                                "mime_type": getattr(msg, "image_mime_type", None) or "image/png",
                            },
                        ],
                        "is_error": msg.is_error,
                    }
                )
            else:
                steps.append(
                    {
                        "type": "function_result",
                        "call_id": msg.tool_call_id or "",
                        "name": msg.tool_name or "",
                        "result": msg.content,
                        "is_error": msg.is_error,
                    }
                )
    return steps


def _merge_token_usage(acc: TokenUsage | None, hop: TokenUsage) -> TokenUsage:
    if acc is None:
        return hop

    def _add(a: int | None, b: int | None) -> int | None:
        if a is None and b is None:
            return None
        return (a or 0) + (b or 0)

    return TokenUsage(
        input_tokens=_add(acc.input_tokens, hop.input_tokens),
        output_tokens=_add(acc.output_tokens, hop.output_tokens),
        thought_tokens=_add(acc.thought_tokens, hop.thought_tokens),
        cached_tokens=_add(acc.cached_tokens, hop.cached_tokens),
        total_tokens=_add(acc.total_tokens, hop.total_tokens),
    )


logger = logging.getLogger(__name__)

DEFAULT_FIRST_EVENT_TIMEOUT = 20.0
DEFAULT_STREAM_EVENT_TIMEOUT = 25.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BACKOFF_SCHEDULE_S: tuple[float, ...] = (0.6, 1.5, 3.0)
_RETRYABLE_HTTP_STATUS_CODES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})


def _extract_error_status_code(exc: BaseException) -> int | None:
    """Extract an upstream HTTP status code from google-genai or httpx exceptions."""
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and 100 <= val <= 599:
            return val
    resp = getattr(exc, "response", None)
    if resp is not None:
        val = getattr(resp, "status_code", None)
        if isinstance(val, int) and 100 <= val <= 599:
            return val
    return None


def _is_retryable_gemini_error(exc: BaseException) -> bool:
    """Return True when a Gemini first-event error is transient and safe to retry."""
    status_code = _extract_error_status_code(exc)
    if status_code is not None:
        return status_code in _RETRYABLE_HTTP_STATUS_CODES
    if isinstance(exc, TimeoutError | asyncio.TimeoutError | ConnectionError | OSError):
        return True
    exc_name = type(exc).__name__.lower()
    if any(tok in exc_name for tok in ("timeout", "connect", "network", "transport", "protocol")):
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "503",
            "429",
            "service unavailable",
            "resource exhausted",
            "temporarily unavailable",
            "overloaded",
            "timed out",
            "timeout",
            "rate limit",
        )
    )


def _compute_retry_delay(
    retry_index: int,
    schedule: Sequence[float],
    *,
    jitter_ratio: float = 0.2,
) -> float:
    """Compute a short jittered backoff delay for ``retry_index`` (0-based)."""
    if not schedule:
        return 0.0
    base = float(schedule[min(retry_index, len(schedule) - 1)])
    if base <= 0.0:
        return 0.0
    jitter = random.uniform(0.0, base * max(0.0, jitter_ratio))
    return base + jitter


class _NullAsyncContext:
    def __init__(self, val: Any) -> None:
        self.val = val

    async def __aenter__(self) -> Any:
        return self.val

    async def __aexit__(self, *args: Any) -> None:
        pass


def _extract_headers(stream_obj: Any) -> dict[str, str]:
    for attr in ("headers", "_headers", "response", "_response", "raw_response"):
        val = getattr(stream_obj, attr, None)
        if val is not None:
            if hasattr(val, "headers") and val.headers is not None:
                return dict(val.headers)
            if isinstance(val, dict):
                return {str(k): str(v) for k, v in val.items()}
    return {}


def _resolve_timeout_env(
    env_names: tuple[str, ...],
    default: float,
) -> float:
    for env_name in env_names:
        raw = os.environ.get(env_name, "").strip()
        if not raw:
            continue
        try:
            return max(0.05, float(raw))
        except ValueError:
            logger.warning("Ignoring invalid float for %s=%r", env_name, raw)
    return default


class GeminiProvider(LLMProvider):
    """LLMProvider backed by Google's Gemini Interactions API."""

    provider_name = "gemini"

    @property
    def model_name(self) -> str:
        return self.model

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        first_event_timeout_s: float | None = None,
        stream_event_timeout_s: float | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_backoff_schedule_s: Sequence[float] | None = None,
    ) -> None:
        resolved_key = api_key or os.environ.get("GEMINI_API_KEY")
        if not resolved_key:
            raise ValueError(
                "GEMINI_API_KEY is not set. Add it to .env or your environment before starting."
            )
        self.model = model or os.environ.get("CLEA_MODEL", DEFAULT_GEMINI_MODEL)
        if first_event_timeout_s is not None:
            self.first_event_timeout_s = max(0.05, float(first_event_timeout_s))
        else:
            self.first_event_timeout_s = _resolve_timeout_env(
                ("CLEA_GEMINI_FIRST_EVENT_TIMEOUT_S", "CLEA_FIRST_EVENT_TIMEOUT"),
                DEFAULT_FIRST_EVENT_TIMEOUT,
            )
        if stream_event_timeout_s is not None:
            self.stream_event_timeout_s = max(0.05, float(stream_event_timeout_s))
        else:
            self.stream_event_timeout_s = _resolve_timeout_env(
                ("CLEA_STREAM_EVENT_TIMEOUT",),
                DEFAULT_STREAM_EVENT_TIMEOUT,
            )
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_schedule_s: tuple[float, ...] = (
            tuple(float(v) for v in retry_backoff_schedule_s)
            if retry_backoff_schedule_s is not None
            else DEFAULT_RETRY_BACKOFF_SCHEDULE_S
        )
        self.last_response_headers: dict[str, str] = {}
        # Disable nested google-genai SDK retries so SDK backoff cannot collide with
        # GeminiProvider's first-event timeout and mask upstream 503/429 status codes.
        http_options = genai_types.HttpOptions(
            retry_options=genai_types.HttpRetryOptions(attempts=1),
        )
        self._client = genai.Client(api_key=resolved_key, http_options=http_options)
        self._tools_cache_key: tuple[tuple[str, str, int], ...] | None = None
        self._tools_cache_refs: tuple[ToolDefinition, ...] | None = None
        self._tools_cache_value: list[dict[str, Any]] | None = None
        raw_max_out = os.environ.get("CLEA_MAX_OUTPUT_TOKENS", "").strip()
        try:
            parsed_max_out = int(raw_max_out) if raw_max_out else DEFAULT_GEMINI_MAX_OUTPUT_TOKENS
        except ValueError:
            parsed_max_out = DEFAULT_GEMINI_MAX_OUTPUT_TOKENS
        self.default_max_output_tokens = max(MIN_GEMINI_MAX_OUTPUT_TOKENS, parsed_max_out)

    async def prewarm(
        self,
        *,
        tools: list[ToolDefinition] | None = None,
        timeout_s: float = 5.0,
    ) -> bool:
        """Warm Gemini tool schema cache and the Interactions async HTTP connection pool."""
        if tools:
            self._get_gemini_tools_cached(tools)
        try:
            interactions_res = self._client.aio.interactions
            sdk_cfg = getattr(interactions_res, "sdk_configuration", None)
            async_client = getattr(sdk_cfg, "async_client", None)
            server_url = getattr(sdk_cfg, "server_url", None)
            if async_client is not None and server_url and hasattr(async_client, "head"):
                await asyncio.wait_for(
                    async_client.head(str(server_url)),
                    timeout=max(0.2, float(timeout_s)),
                )
                return True
            if async_client is not None and server_url and hasattr(async_client, "get"):
                await asyncio.wait_for(
                    async_client.get(str(server_url)),
                    timeout=max(0.2, float(timeout_s)),
                )
                return True
            return interactions_res is not None
        except Exception as exc:
            logger.debug("GeminiProvider prewarm skipped or failed cleanly: %s", exc)
            return False

    def _get_gemini_tools_cached(self, tools: list[ToolDefinition]) -> list[dict[str, Any]]:
        key = tuple((t.name, t.description, id(t.input_schema)) for t in tools)
        if self._tools_cache_key == key and self._tools_cache_value is not None:
            return self._tools_cache_value
        converted = _to_gemini_tools(tools)
        self._tools_cache_key = key
        self._tools_cache_refs = tuple(tools)
        self._tools_cache_value = converted
        return converted

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
        response_format: dict[str, Any] | None = None,
        thinking_level: str | None = None,
        reasoning_effort: str | None = None,
        max_output_tokens: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Stream one model response turn, yielding text deltas and tool calls."""
        resolved_max_output = (
            max(MIN_GEMINI_MAX_OUTPUT_TOKENS, int(max_output_tokens))
            if max_output_tokens is not None
            else self.default_max_output_tokens
        )
        generation_config: dict[str, Any] = {
            "max_output_tokens": resolved_max_output,
        }
        resolved_thinking = _normalize_gemini_thinking_level(thinking_level or reasoning_effort)
        if resolved_thinking is not None:
            generation_config["thinking_level"] = resolved_thinking

        kwargs: dict[str, Any] = {
            "model": self.model,
            "input": _to_gemini_steps(messages),
            "system_instruction": system_prompt,
            "stream": True,
            "store": False,
            "generation_config": generation_config,
        }
        if tools:
            kwargs["tools"] = self._get_gemini_tools_cached(tools)
        if response_format:
            kwargs["response_format"] = response_format

        max_attempts = 1 + max(0, self.max_retries)
        stream_ctx = None
        stream_iter = None
        first_event = None
        has_first_event = False
        last_upstream_http_error: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            attempt_start = time.perf_counter()
            attempt_ctx = None
            try:

                async def _init_stream_and_first_event(att: int):
                    nonlocal attempt_ctx
                    raw = await self._client.aio.interactions.create(**kwargs)
                    headers = _extract_headers(raw)
                    self.last_response_headers = headers
                    gemini_headers = {
                        k: v for k, v in headers.items() if k.lower().startswith("x-gemini-")
                    }
                    logger.info(
                        "Gemini model response attempt=%d timestamp=%s headers=%s "
                        "x_gemini_headers=%s",
                        att,
                        datetime.now().astimezone().isoformat(),
                        headers,
                        gemini_headers,
                    )
                    actx = raw if hasattr(raw, "__aenter__") else _NullAsyncContext(raw)
                    attempt_ctx = actx
                    sobj = await actx.__aenter__()
                    ait = sobj.__aiter__() if hasattr(sobj, "__aiter__") else sobj
                    try:
                        fe = await ait.__anext__()
                        hfe = True
                    except StopAsyncIteration:
                        fe = None
                        hfe = False
                    return actx, ait, fe, hfe

                attempt_ctx, stream_iter, first_event, has_first_event = await asyncio.wait_for(
                    _init_stream_and_first_event(attempt),
                    timeout=self.first_event_timeout_s,
                )
                stream_ctx = attempt_ctx
                break
            except asyncio.CancelledError:
                if attempt_ctx is not None:
                    try:
                        await attempt_ctx.__aexit__(asyncio.CancelledError, None, None)
                    except Exception:
                        pass
                raise
            except Exception as exc:
                duration_s = time.perf_counter() - attempt_start
                now_iso = datetime.now().astimezone().isoformat()
                if attempt_ctx is not None:
                    try:
                        await attempt_ctx.__aexit__(type(exc), exc, None)
                    except Exception:
                        pass

                status_code = _extract_error_status_code(exc)
                if status_code is not None:
                    last_upstream_http_error = exc
                retryable = _is_retryable_gemini_error(exc)

                if retryable and attempt < max_attempts:
                    delay_s = _compute_retry_delay(
                        attempt - 1,
                        self.retry_backoff_schedule_s,
                    )
                    logger.warning(
                        "Gemini stream first-event failed on attempt %d/%d after %.2fs "
                        "(status=%s, error=%s). Retrying in %.2fs... timestamp=%s",
                        attempt,
                        max_attempts,
                        duration_s,
                        status_code,
                        exc or "timeout",
                        delay_s,
                        now_iso,
                    )
                    if delay_s > 0.0:
                        await asyncio.sleep(delay_s)
                    continue
                logger.error(
                    "Gemini stream first-event failed on attempt %d/%d after %.2fs "
                    "(status=%s, retryable=%s, error=%s). No more retries. timestamp=%s",
                    attempt,
                    max_attempts,
                    duration_s,
                    status_code,
                    retryable,
                    exc or "timeout",
                    now_iso,
                )
                if isinstance(exc, TimeoutError | asyncio.TimeoutError):
                    if last_upstream_http_error is not None:
                        raise last_upstream_http_error from exc
                    if not str(exc).strip():
                        raise TimeoutError(
                            f"Gemini stream timed out waiting for first event after "
                            f"{self.first_event_timeout_s:.1f}s."
                        ) from exc
                raise

        pending_calls: dict[int, dict[str, Any]] = {}
        final_tool_calls: list[ToolCall] = []
        final_usage: TokenUsage | None = None
        captured_thought_signature: str | None = None
        captured_finish_reason: str | None = None
        has_authoritative_finish_reason = False

        def _handle_event(event: Any) -> list[StreamChunk]:
            nonlocal final_usage, captured_thought_signature
            nonlocal captured_finish_reason, has_authoritative_finish_reason
            chunks_to_yield: list[StreamChunk] = []
            event_type = getattr(event, "event_type", None)

            ev_finish_reason, is_auth = _extract_finish_reason_from_event(event)
            if ev_finish_reason is not None and (is_auth or not has_authoritative_finish_reason):
                captured_finish_reason = ev_finish_reason
                if is_auth:
                    has_authoritative_finish_reason = True

            if event_type == "interaction.created":
                pending_calls.clear()
                if not has_authoritative_finish_reason:
                    captured_finish_reason = None

            elif event_type == "step.start":
                step = getattr(event, "step", None)
                sig = getattr(step, "thought_signature", None) or getattr(step, "signature", None)
                if sig:
                    captured_thought_signature = sig
                if getattr(step, "type", None) == "function_call":
                    pending_calls[event.index] = {
                        "id": step.id,
                        "name": step.name,
                        "arguments": dict(step.arguments or {}),
                        "args_chunks": [],
                    }

            elif event_type == "step.delta":
                delta = getattr(event, "delta", None)
                sig = (
                    getattr(delta, "thought_signature", None)
                    or getattr(delta, "signature", None)
                    or (
                        getattr(delta, "thought", None)
                        and getattr(delta.thought, "signature", None)
                    )
                )
                if sig:
                    captured_thought_signature = sig
                delta_type = getattr(delta, "type", None)
                if delta_type == "text" and getattr(delta, "text", ""):
                    chunks_to_yield.append(StreamChunk(type="text_delta", text=delta.text))
                elif delta_type == "arguments_delta" and getattr(delta, "arguments", None):
                    entry = pending_calls.get(event.index)
                    if entry is not None:
                        entry["args_chunks"].append(delta.arguments)

            elif event_type == "interaction.completed":
                interaction = getattr(event, "interaction", None)
                usage_obj = getattr(interaction, "usage", None)
                if usage_obj is not None:
                    hop_usage = TokenUsage(
                        input_tokens=getattr(usage_obj, "total_input_tokens", None),
                        output_tokens=getattr(usage_obj, "total_output_tokens", None),
                        thought_tokens=getattr(usage_obj, "total_thought_tokens", None),
                        cached_tokens=getattr(usage_obj, "total_cached_tokens", None),
                        total_tokens=getattr(usage_obj, "total_tokens", None),
                    )
                    final_usage = _merge_token_usage(final_usage, hop_usage)
                steps = getattr(interaction, "steps", None) or []
                for step in steps:
                    sig = getattr(step, "thought_signature", None) or getattr(
                        step, "signature", None
                    )
                    if sig:
                        captured_thought_signature = sig
                    if getattr(step, "type", None) == "function_call":
                        final_tool_calls.append(
                            ToolCall(
                                id=step.id,
                                name=step.name,
                                arguments=dict(step.arguments or {}),
                            )
                        )
            return chunks_to_yield

        try:
            if has_first_event and first_event is not None:
                for c in _handle_event(first_event):
                    yield c

            if stream_iter is not None:
                while True:
                    try:
                        event = await asyncio.wait_for(
                            stream_iter.__anext__(),
                            timeout=self.stream_event_timeout_s,
                        )
                    except StopAsyncIteration:
                        break
                    except TimeoutError as exc:
                        logger.error(
                            "Gemini stream stalled mid-turn waiting for next event after %.1fs.",
                            self.stream_event_timeout_s,
                        )
                        raise TimeoutError(
                            f"Gemini stream stalled waiting for next event after "
                            f"{self.stream_event_timeout_s:.1f}s."
                        ) from exc
                    for c in _handle_event(event):
                        yield c
        finally:
            if stream_ctx is not None:
                try:
                    await stream_ctx.__aexit__(None, None, None)
                except Exception:
                    pass

        if not final_tool_calls and pending_calls:
            for idx in sorted(pending_calls):
                entry = pending_calls[idx]
                raw_args = "".join(entry["args_chunks"]).strip()
                parsed_args = json.loads(raw_args) if raw_args else entry["arguments"]
                final_tool_calls.append(
                    ToolCall(
                        id=entry["id"],
                        name=entry["name"],
                        arguments=parsed_args,
                    )
                )

        for call in final_tool_calls:
            yield StreamChunk(
                type="tool_call",
                tool_call=call,
                thought_signature=captured_thought_signature,
            )

        yield StreamChunk(
            type="done",
            usage=final_usage,
            thought_signature=captured_thought_signature,
            finish_reason=captured_finish_reason,
        )
