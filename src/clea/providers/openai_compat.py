"""OpenAI-compatible Chat Completions LLM provider (local Ollama, Groq, OpenRouter, etc.)."""

from __future__ import annotations

import base64
import json
import logging
import re
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

try:
    import httpx
except ImportError:  # pragma: no cover - Clea's venv bundles httpx2 via google-genai/mcp
    import httpx2 as httpx  # type: ignore[no-redef]

from clea.providers.base import LLMProvider, Message, StreamChunk, TokenUsage, ToolCall
from clea.tools.registry import ToolDefinition

logger = logging.getLogger(__name__)

DEFAULT_OPENAI_COMPAT_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_OPENAI_COMPAT_MODEL = "qwen3.5:4b"
DEFAULT_OPENAI_COMPAT_TIMEOUT_S = 45.0

_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", flags=re.IGNORECASE | re.DOTALL)
_ORPHAN_CLOSE_THINK_RE = re.compile(r"^.*?</think>", flags=re.IGNORECASE | re.DOTALL)
_UNCLOSED_THINK_RE = re.compile(r"<think>.*$", flags=re.IGNORECASE | re.DOTALL)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_SENTENCE_SPLIT_RE = re.compile(r"(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)\.\s+")


class OpenAICompatError(RuntimeError):
    """Structured error raised by ``OpenAICompatProvider`` on transport or HTTP failures."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def is_localhost_url(url: str) -> bool:
    """Return True when ``url`` targets a local loopback hostname."""
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in _LOCALHOST_HOSTS


def _normalize_completions_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        cleaned = DEFAULT_OPENAI_COMPAT_BASE_URL
    if cleaned.endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def _strip_inline_think_blocks(text: str) -> str:
    lower = text.lower()
    if "<think>" not in lower and "</think>" not in lower:
        return text
    cleaned = _THINK_BLOCK_RE.sub("", text)
    if "</think>" in cleaned.lower():
        cleaned = _ORPHAN_CLOSE_THINK_RE.sub("", cleaned)
    if "<think>" in cleaned.lower():
        cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    return cleaned.strip()


def _shorten_prose(text: str, *, max_len: int) -> str:
    """Compact prose to ``max_len`` without chopping mid-abbreviation (e.g., i.e., etc.)."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    first_sentence = _SENTENCE_SPLIT_RE.split(cleaned, maxsplit=1)[0].strip()
    if first_sentence and len(first_sentence) <= max_len:
        return first_sentence
    if max_len <= 3:
        return cleaned[:max_len]
    cut = cleaned[: max_len - 3].rsplit(" ", 1)[0].rstrip(" ,;:-(")
    if len(cut) < max_len // 2:
        cut = cleaned[: max_len - 3].rstrip()
    return cut + "..."


def _compact_schema_descriptions(
    obj: Any,
    *,
    max_desc: int = 72,
    _depth: int = 0,
    _in_named_map: bool = False,
) -> Any:
    """Shorten overly verbose JSON Schema prose descriptions without altering structure."""
    if isinstance(obj, dict):
        compacted: dict[str, Any] = {}
        for key, val in obj.items():
            if _in_named_map:
                # Keys inside "properties" / "$defs" / "definitions" / "patternProperties"
                # are user-defined parameter or type names (e.g. "title", "description",
                # "additionalProperties"), never JSON Schema metadata keywords.
                compacted[key] = _compact_schema_descriptions(
                    val,
                    max_desc=max_desc,
                    _depth=_depth,
                    _in_named_map=False,
                )
                continue
            if key == "title" and isinstance(val, str):
                continue
            if key == "additionalProperties" and isinstance(val, bool):
                continue
            if key == "description" and isinstance(val, str):
                # Drop deeply nested parameter prose (e.g. inside array item schemas) where
                # key name, type, and enum are already self-descriptive for small contexts.
                if _depth >= 3:
                    continue
                compacted[key] = _shorten_prose(val, max_len=max_desc)
            else:
                next_depth = (
                    _depth + 1 if key in {"properties", "items", "additionalProperties"} else _depth
                )
                compacted[key] = _compact_schema_descriptions(
                    val,
                    max_desc=max_desc,
                    _depth=next_depth,
                    _in_named_map=(
                        key in {"properties", "patternProperties", "$defs", "definitions"}
                        and isinstance(val, dict)
                    ),
                )
        return compacted
    if isinstance(obj, list):
        return [
            _compact_schema_descriptions(
                item,
                max_desc=max_desc,
                _depth=_depth,
                _in_named_map=False,
            )
            for item in obj
        ]
    return obj


def _compact_tool_description(desc: str, *, max_len: int = 150) -> str:
    return _shorten_prose(desc, max_len=max_len)


def _to_openai_tools(
    tools: list[ToolDefinition],
    *,
    compact: bool = False,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for tool in tools:
        desc = _compact_tool_description(tool.description) if compact else tool.description
        raw_schema = tool.input_schema or {"type": "object", "properties": {}}
        params = _compact_schema_descriptions(raw_schema) if compact else raw_schema
        result.append(
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": desc,
                    "parameters": params,
                },
            }
        )
    return result


def _to_openai_response_format(
    response_format: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not response_format:
        return None
    rf_type = str(response_format.get("type") or "").strip().lower()
    if rf_type in {"json_object", "json_schema"}:
        return response_format
    schema = response_format.get("schema")
    if isinstance(schema, dict) and schema:
        schema_name = str(schema.get("title") or "structured_response")
        # OpenAI json_schema name allows [a-zA-Z0-9_-]
        safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", schema_name).strip("_") or "structured_response"
        return {
            "type": "json_schema",
            "json_schema": {
                "name": safe_name[:64],
                "schema": schema,
            },
        }
    mime = str(response_format.get("mime_type") or "").strip().lower()
    if mime == "application/json":
        return {"type": "json_object"}
    return None


def _encode_message_image_base64(msg: Message, image_bytes: bytes) -> str:
    """Base64-encode a message image once per Message instance without global retention."""
    cached = getattr(msg, "_image_b64_cache", None)
    img_id = id(image_bytes)
    if cached is not None and cached[0] == img_id:
        return cached[1]
    encoded = base64.b64encode(image_bytes).decode("ascii")
    msg._image_b64_cache = (img_id, encoded)
    return encoded


def _to_openai_messages(
    messages: list[Message],
    system_prompt: str,
) -> list[dict[str, Any]]:
    wire: list[dict[str, Any]] = []
    if system_prompt and system_prompt.strip():
        wire.append({"role": "system", "content": system_prompt})

    for msg in messages:
        if msg.role == "user":
            img_bytes = getattr(msg, "image_bytes", None)
            if img_bytes:
                mime = getattr(msg, "image_mime_type", None) or "image/png"
                b64 = _encode_message_image_base64(msg, img_bytes)
                wire.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": msg.content},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:{mime};base64,{b64}"},
                            },
                        ],
                    }
                )
            else:
                wire.append({"role": "user", "content": msg.content})
        elif msg.role == "assistant":
            entry: dict[str, Any] = {"role": "assistant"}
            if msg.tool_calls:
                entry["content"] = msg.content or ""
                entry["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(
                                call.arguments or {},
                                ensure_ascii=False,
                                separators=(",", ":"),
                                default=str,
                            ),
                        },
                    }
                    for call in msg.tool_calls
                ]
            else:
                entry["content"] = msg.content
            wire.append(entry)
        elif msg.role == "tool":
            wire.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id or "",
                    "content": msg.content,
                }
            )
    return wire


def _parse_tool_call_arguments(raw_args: Any, *, tool_name: str) -> dict[str, Any]:
    """Parse tool-call arguments with defensive recovery on malformed JSON strings."""
    if raw_args is None:
        return {}
    if isinstance(raw_args, dict):
        return dict(raw_args)
    if not isinstance(raw_args, str):
        logger.warning(
            "OpenAICompatProvider received non-string arguments for tool '%s' (%s)",
            tool_name,
            type(raw_args).__name__,
        )
        return {
            "_argument_parse_error": (
                f"Expected JSON object arguments for tool '{tool_name}', "
                f"got {type(raw_args).__name__}."
            ),
            "_raw_arguments": str(raw_args)[:500],
        }

    text = raw_args.strip()
    if not text:
        return {}

    def _try_loads(candidate: str) -> dict[str, Any] | None:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, str):
            # Recover double-encoded JSON strings (e.g. '"{\"ref\": \"b1\"}"').
            inner = json.loads(parsed)
            if isinstance(inner, dict):
                return inner
        return None

    # 1. Direct JSON parse
    try:
        direct = _try_loads(text)
        if direct is not None:
            return direct
    except json.JSONDecodeError as exc:
        first_err = str(exc)
    else:
        first_err = "Tool call arguments must be a JSON object."

    # 2. Defensive recovery: strip markdown fences, trailing commas, or surrounding chatter
    candidate = text
    if candidate.startswith("```"):
        first_nl = candidate.find("\n")
        last_fence = candidate.rfind("```")
        if first_nl != -1 and last_fence > first_nl:
            candidate = candidate[first_nl + 1 : last_fence].strip()
    first_brace = candidate.find("{")
    last_brace = candidate.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        sliced = candidate[first_brace : last_brace + 1]
        for attempt in (sliced, _TRAILING_COMMA_RE.sub(r"\1", sliced)):
            try:
                recovered = _try_loads(attempt)
                if recovered is not None:
                    logger.warning(
                        "OpenAICompatProvider recovered malformed JSON arguments for tool '%s'",
                        tool_name,
                    )
                    return recovered
            except json.JSONDecodeError:
                continue

    logger.warning(
        "OpenAICompatProvider failed to parse JSON arguments for tool '%s': %s",
        tool_name,
        first_err,
    )
    return {
        "_argument_parse_error": f"Invalid JSON arguments for tool '{tool_name}': {first_err}",
        "_raw_arguments": text[:500],
    }


def _parse_usage(usage_raw: Any) -> TokenUsage | None:
    if not isinstance(usage_raw, dict):
        return None
    prompt_details = usage_raw.get("prompt_tokens_details")
    completion_details = usage_raw.get("completion_tokens_details")
    cached_tokens = (
        prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else None
    )
    thought_tokens = (
        completion_details.get("reasoning_tokens") if isinstance(completion_details, dict) else None
    )
    return TokenUsage(
        input_tokens=usage_raw.get("prompt_tokens"),
        output_tokens=usage_raw.get("completion_tokens"),
        thought_tokens=thought_tokens,
        cached_tokens=cached_tokens,
        total_tokens=usage_raw.get("total_tokens"),
    )


def _extract_http_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("detail") or err.get("code")
                if msg:
                    return str(msg)[:400]
            elif isinstance(err, str) and err.strip():
                return err.strip()[:400]
            msg = payload.get("message") or payload.get("detail")
            if msg:
                return str(msg)[:400]
    except Exception:
        pass
    text = (response.text or "").strip()
    return text[:400] if text else (response.reason_phrase or "Unknown HTTP error")


class OpenAICompatProvider(LLMProvider):
    """Async OpenAI-compatible Chat Completions provider (local Ollama or cloud endpoints)."""

    provider_name = "openai_compat"

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_OPENAI_COMPAT_BASE_URL,
        model: str = DEFAULT_OPENAI_COMPAT_MODEL,
        api_key: str | None = None,
        reasoning_effort: str | None = None,
        timeout_s: float = DEFAULT_OPENAI_COMPAT_TIMEOUT_S,
        temperature: float | None = None,
        compact_tool_schemas: bool | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = (base_url or DEFAULT_OPENAI_COMPAT_BASE_URL).strip().rstrip("/")
        self.endpoint_url = _normalize_completions_url(self.base_url)
        self.model = (model or DEFAULT_OPENAI_COMPAT_MODEL).strip()
        cleaned_key = (api_key or "").strip()
        if not cleaned_key and is_localhost_url(self.base_url):
            cleaned_key = "ollama"
        self.api_key = cleaned_key
        cleaned_effort = (reasoning_effort or "").strip().lower()
        self.reasoning_effort: str | None = cleaned_effort or None
        self.timeout_s = max(1.0, float(timeout_s))
        self.temperature = float(temperature) if temperature is not None else None
        self.compact_tool_schemas = (
            bool(compact_tool_schemas)
            if compact_tool_schemas is not None
            else is_localhost_url(self.base_url)
        )
        self._transport = transport
        self._injected_client = client

    @property
    def model_name(self) -> str:
        return self.model

    def _build_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=min(10.0, self.timeout_s),
            read=self.timeout_s,
            write=min(15.0, self.timeout_s),
            pool=min(10.0, self.timeout_s),
        )

    def _build_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _build_payload(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": _to_openai_messages(messages, system_prompt),
            "stream": False,
        }
        if self.reasoning_effort is not None:
            # Top-level reasoning_effort (supported by Ollama /v1/chat/completions & OpenAI).
            # Never send Ollama-native "think": false which /v1/chat/completions ignores.
            payload["reasoning_effort"] = self.reasoning_effort
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if tools:
            payload["tools"] = _to_openai_tools(tools, compact=self.compact_tool_schemas)
        translated_rf = _to_openai_response_format(response_format)
        if translated_rf is not None:
            payload["response_format"] = translated_rf
        return payload

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Execute one OpenAI-compatible Chat Completions turn and yield Clea StreamChunks."""
        payload = self._build_payload(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            response_format=response_format,
        )
        headers = self._build_headers()

        try:
            if self._injected_client is not None:
                response = await self._injected_client.post(
                    self.endpoint_url,
                    json=payload,
                    headers=headers,
                    timeout=self._build_timeout(),
                )
            else:
                async with httpx.AsyncClient(
                    timeout=self._build_timeout(),
                    transport=self._transport,
                ) as client:
                    response = await client.post(
                        self.endpoint_url,
                        json=payload,
                        headers=headers,
                    )
        except (httpx.ConnectError, httpx.ConnectTimeout, ConnectionRefusedError) as exc:
            if is_localhost_url(self.base_url):
                raise OpenAICompatError(
                    f"Local planner endpoint unreachable ({self.base_url}); "
                    "ensure Ollama is running."
                ) from exc
            raise OpenAICompatError(
                f"OpenAI-compatible endpoint unreachable ({self.base_url}): {exc}"
            ) from exc
        except httpx.TimeoutException as exc:
            raise TimeoutError(
                f"OpenAI-compatible request to {self.base_url} timed out after "
                f"{self.timeout_s:.1f}s (model={self.model})."
            ) from exc
        except httpx.HTTPError as exc:
            raise OpenAICompatError(f"HTTP transport error calling {self.base_url}: {exc}") from exc

        if response.status_code >= 400:
            detail = _extract_http_error_detail(response)
            if (
                response.status_code == 400
                and is_localhost_url(self.base_url)
                and "context length" in detail.lower()
            ):
                detail = (
                    f"{detail} (Hint: increase Ollama's Context Length setting to 16384+ "
                    "or set OLLAMA_CONTEXT_LENGTH=16384.)"
                )
            raise OpenAICompatError(
                f"HTTP {response.status_code} from {self.base_url} (model={self.model}): {detail}",
                status_code=response.status_code,
            )

        try:
            data = response.json()
        except Exception as exc:
            raise OpenAICompatError(
                f"Invalid JSON response from {self.base_url} (model={self.model}): {exc}"
            ) from exc

        if not isinstance(data, dict):
            raise OpenAICompatError(
                f"Unexpected non-object JSON response from {self.base_url} (model={self.model})."
            )

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise OpenAICompatError(
                f"Response from {self.base_url} (model={self.model}) contained no choices."
            )

        first_choice = choices[0] if isinstance(choices[0], dict) else {}
        finish_reason = str(first_choice.get("finish_reason") or "").strip().lower()
        if finish_reason == "length":
            hint = (
                " Consider raising Ollama's Context Length (OLLAMA_CONTEXT_LENGTH=16384)."
                if is_localhost_url(self.base_url)
                else ""
            )
            logger.warning(
                "OpenAICompatProvider response from %s (model=%s) truncated with "
                "finish_reason='length'.%s",
                self.base_url,
                self.model,
                hint,
            )
        message = first_choice.get("message")
        if not isinstance(message, dict):
            message = {}

        # Safely ignore message.reasoning / message.reasoning_content if returned upstream
        raw_content = message.get("content")
        if isinstance(raw_content, str) and raw_content:
            cleaned_text = _strip_inline_think_blocks(raw_content)
            if cleaned_text:
                yield StreamChunk(type="text_delta", text=cleaned_text)
        elif isinstance(raw_content, list):
            text_parts = [
                str(part.get("text") or "")
                for part in raw_content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            combined = _strip_inline_think_blocks("".join(text_parts))
            if combined:
                yield StreamChunk(type="text_delta", text=combined)

        raw_tool_calls = message.get("tool_calls")
        if isinstance(raw_tool_calls, list):
            for idx, tc in enumerate(raw_tool_calls):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function")
                if not isinstance(fn, dict):
                    continue
                name = str(fn.get("name") or "").strip()
                if not name:
                    continue
                call_id = str(tc.get("id") or "").strip() or f"call_{idx}_{uuid4().hex[:8]}"
                args = _parse_tool_call_arguments(fn.get("arguments"), tool_name=name)
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(id=call_id, name=name, arguments=args),
                )

        usage = _parse_usage(data.get("usage"))
        yield StreamChunk(type="done", usage=usage)
