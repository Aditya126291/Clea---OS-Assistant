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
from clea.providers.ollama_health import OllamaHealthCache, get_ollama_health_cache
from clea.tools.registry import ToolDefinition

logger = logging.getLogger(__name__)

DEFAULT_OPENAI_COMPAT_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_OPENAI_COMPAT_MODEL = "qwen3.5:4b"
DEFAULT_OPENAI_COMPAT_TIMEOUT_S = 45.0

_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_THINK_BLOCK_RE = re.compile(
    r"<(think|thinking|thought)>.*?</\1>",
    flags=re.IGNORECASE | re.DOTALL,
)
_ORPHAN_CLOSE_THINK_RE = re.compile(
    r"^.*?</(?:think|thinking|thought)>",
    flags=re.IGNORECASE | re.DOTALL,
)
_UNCLOSED_THINK_RE = re.compile(
    r"<(?:think|thinking|thought)>.*$",
    flags=re.IGNORECASE | re.DOTALL,
)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_SENTENCE_SPLIT_RE = re.compile(r"(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)\.\s+")
_TOOL_CALL_TAG_RE = re.compile(
    r"<tool_call>\s*(.*?)\s*</tool_call>",
    flags=re.IGNORECASE | re.DOTALL,
)
_QWEN_XML_FUNC_RE = re.compile(
    r"<function\s*=\s*([a-zA-Z0-9_.:-]+)\s*>(.*?)</function>",
    flags=re.IGNORECASE | re.DOTALL,
)
_QWEN_XML_PARAM_RE = re.compile(
    r"<parameter\s*=\s*([a-zA-Z0-9_.-]+)\s*>(.*?)</parameter>",
    flags=re.IGNORECASE | re.DOTALL,
)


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
    if (
        "<think" not in lower
        and "</think" not in lower
        and "<thought>" not in lower
        and "</thought>" not in lower
    ):
        return text
    cleaned = _THINK_BLOCK_RE.sub("", text)
    cleaned_low = cleaned.lower()
    if "</think>" in cleaned_low or "</thinking>" in cleaned_low or "</thought>" in cleaned_low:
        cleaned = _ORPHAN_CLOSE_THINK_RE.sub("", cleaned)
        cleaned_low = cleaned.lower()
    if "<think>" in cleaned_low or "<thinking>" in cleaned_low or "<thought>" in cleaned_low:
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
    last_open = cut.rfind("(")
    if last_open != -1 and last_open > cut.rfind(")"):
        trimmed_paren = cut[:last_open].rstrip(" ,;:-")
        if len(trimmed_paren) >= max_len // 3:
            cut = trimmed_paren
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

    text = _strip_inline_think_blocks(raw_args).strip()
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
    trailing_after_brace = candidate[last_brace + 1 :].strip() if last_brace != -1 else ""
    if first_brace != -1 and last_brace > first_brace and not trailing_after_brace.startswith(","):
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

    # 3. Balanced JSON object prefix recovery (e.g. extra trailing '}' like '{"ref":"b1"}}')
    if first_brace != -1:
        decoder = json.JSONDecoder()
        for attempt in (candidate, _TRAILING_COMMA_RE.sub(r"\1", candidate)):
            start_idx = attempt.find("{")
            if start_idx == -1:
                continue
            try:
                obj, end_idx = decoder.raw_decode(attempt, start_idx)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                remainder = attempt[end_idx:].strip()
                if not remainder.startswith(","):
                    logger.warning(
                        "OpenAICompatProvider recovered tool '%s' arguments via balanced prefix",
                        tool_name,
                    )
                    return obj

    logger.warning(
        "OpenAICompatProvider failed to parse JSON arguments for tool '%s': %s",
        tool_name,
        first_err,
    )
    return {
        "_argument_parse_error": f"Invalid JSON arguments for tool '{tool_name}': {first_err}",
        "_raw_arguments": text[:500],
    }


def _strip_single_markdown_fence(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    first_nl = stripped.find("\n")
    last_fence = stripped.rfind("```")
    if first_nl != -1 and last_fence > first_nl:
        return stripped[first_nl + 1 : last_fence].strip()
    return stripped


def _coerce_xml_param_value(raw_val: str) -> Any:
    cleaned = raw_val.strip()
    if cleaned in {"true", "false", "null"} or cleaned.startswith(("[", "{")):
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            return cleaned
    if re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?", cleaned):
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            return cleaned
    return cleaned


def _coerce_fallback_tool_call_dict(
    obj: Any,
    *,
    allowed_tool_names: set[str],
    idx: int,
) -> ToolCall | None:
    if not isinstance(obj, dict):
        return None
    name = str(obj.get("name") or "").strip()
    if not name or name not in allowed_tool_names:
        return None
    if "arguments" in obj:
        raw_args = obj.get("arguments")
    elif "parameters" in obj:
        raw_args = obj.get("parameters")
    elif len(obj) == 1:
        raw_args = {}
    else:
        return None
    args = _parse_tool_call_arguments(raw_args, tool_name=name)
    return ToolCall(
        id=f"call_fallback_{idx}_{uuid4().hex[:8]}",
        name=name,
        arguments=args,
    )


def _extract_fallback_tool_calls_from_content(
    text: str,
    *,
    allowed_tool_names: set[str],
) -> tuple[str, list[ToolCall]]:
    """Recover leaked local-model tool calls from ``message.content`` when ``tool_calls`` is empty.

    Only accepts tool names declared in ``allowed_tool_names`` so ordinary prose or
    structured non-tool JSON is never misinterpreted as a tool invocation.
    """
    if not text or not allowed_tool_names:
        return text, []

    # 1. Explicit <tool_call>...</tool_call> blocks (Qwen/Hermes JSON or Qwen3.5 XML tags)
    if "<tool_call>" in text.lower():
        extracted: list[ToolCall] = []
        spans_to_strip: list[tuple[int, int]] = []
        for match in _TOOL_CALL_TAG_RE.finditer(text):
            body = match.group(1).strip()
            block_calls: list[ToolCall] = []
            xml_funcs = list(_QWEN_XML_FUNC_RE.finditer(body))
            if xml_funcs:
                for fn_match in xml_funcs:
                    fn_name = fn_match.group(1).strip()
                    if fn_name not in allowed_tool_names:
                        continue
                    fn_body = fn_match.group(2)
                    params: dict[str, Any] = {}
                    for pm in _QWEN_XML_PARAM_RE.finditer(fn_body):
                        params[pm.group(1).strip()] = _coerce_xml_param_value(pm.group(2))
                    call_idx = len(extracted) + len(block_calls)
                    block_calls.append(
                        ToolCall(
                            id=f"call_fallback_{call_idx}_{uuid4().hex[:8]}",
                            name=fn_name,
                            arguments=params,
                        )
                    )
            else:
                unwrapped = _strip_single_markdown_fence(body)
                parsed_obj: Any = None
                for attempt in (unwrapped, _TRAILING_COMMA_RE.sub(r"\1", unwrapped)):
                    try:
                        parsed_obj = json.loads(attempt)
                        break
                    except json.JSONDecodeError:
                        continue
                if isinstance(parsed_obj, dict):
                    tc = _coerce_fallback_tool_call_dict(
                        parsed_obj,
                        allowed_tool_names=allowed_tool_names,
                        idx=len(extracted),
                    )
                    if tc is not None:
                        block_calls.append(tc)
                elif isinstance(parsed_obj, list):
                    for item in parsed_obj:
                        tc = _coerce_fallback_tool_call_dict(
                            item,
                            allowed_tool_names=allowed_tool_names,
                            idx=len(extracted) + len(block_calls),
                        )
                        if tc is not None:
                            block_calls.append(tc)
            if block_calls:
                extracted.extend(block_calls)
                spans_to_strip.append(match.span())
        if extracted:
            parts: list[str] = []
            cursor = 0
            for start, end in spans_to_strip:
                parts.append(text[cursor:start])
                cursor = end
            parts.append(text[cursor:])
            remaining = "".join(parts).strip()
            logger.warning(
                "OpenAICompatProvider recovered %d <tool_call> block(s) from message.content",
                len(extracted),
            )
            return remaining, extracted

    # 2. Whole-message bare or fenced JSON tool call(s) matching declared tool names
    candidate = _strip_single_markdown_fence(text)
    if candidate.startswith(("{", "[")):
        parsed_whole: Any = None
        for attempt in (candidate, _TRAILING_COMMA_RE.sub(r"\1", candidate)):
            try:
                parsed_whole = json.loads(attempt)
                break
            except json.JSONDecodeError:
                continue
        if isinstance(parsed_whole, dict):
            tc = _coerce_fallback_tool_call_dict(
                parsed_whole,
                allowed_tool_names=allowed_tool_names,
                idx=0,
            )
            if tc is not None:
                logger.warning(
                    "OpenAICompatProvider recovered JSON tool call '%s' from message.content",
                    tc.name,
                )
                return "", [tc]
        elif isinstance(parsed_whole, list) and parsed_whole:
            all_calls: list[ToolCall] = []
            for idx, item in enumerate(parsed_whole):
                tc = _coerce_fallback_tool_call_dict(
                    item,
                    allowed_tool_names=allowed_tool_names,
                    idx=idx,
                )
                if tc is None:
                    all_calls = []
                    break
                all_calls.append(tc)
            if all_calls:
                logger.warning(
                    "OpenAICompatProvider recovered %d JSON tool call(s) from message.content",
                    len(all_calls),
                )
                return "", all_calls

    return text, []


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
        health_cache: OllamaHealthCache | None = None,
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
        self._health_cache = health_cache
        self._tools_cache_key: tuple[bool, tuple[tuple[str, str, int], ...]] | None = None
        self._tools_cache_refs: tuple[ToolDefinition, ...] | None = None
        self._tools_cache_value: list[dict[str, Any]] | None = None

    def _get_openai_tools_cached(self, tools: list[ToolDefinition]) -> list[dict[str, Any]]:
        key = (
            self.compact_tool_schemas,
            tuple((t.name, t.description, id(t.input_schema)) for t in tools),
        )
        if self._tools_cache_key == key and self._tools_cache_value is not None:
            return self._tools_cache_value
        converted = _to_openai_tools(tools, compact=self.compact_tool_schemas)
        self._tools_cache_key = key
        self._tools_cache_refs = tuple(tools)
        self._tools_cache_value = converted
        return converted

    @property
    def model_name(self) -> str:
        return self.model

    def _effective_health_cache(self) -> OllamaHealthCache | None:
        """Return the active Ollama health cache for localhost endpoints."""
        if not is_localhost_url(self.base_url):
            return None
        if self._health_cache is not None:
            return self._health_cache
        if self._transport is None and self._injected_client is None:
            return get_ollama_health_cache()
        return None

    def is_endpoint_offline(self) -> bool:
        """Return True in <1ms if this localhost endpoint is in COOLDOWN_OFFLINE."""
        cache = self._effective_health_cache()
        if cache is None:
            return False
        return cache.is_offline(self.base_url)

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

    @staticmethod
    def _normalize_reasoning_effort(raw: str | None, *, is_local: bool) -> str | None:
        if not isinstance(raw, str):
            return None
        cleaned = raw.strip().lower()
        if not cleaned:
            return None
        if cleaned in {"minimal", "min"}:
            return "none" if is_local else "low"
        if cleaned == "med":
            return "medium"
        if cleaned in {"xhigh", "max"}:
            return "high"
        return cleaned

    def _build_payload(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": _to_openai_messages(messages, system_prompt),
            "stream": False,
        }
        is_local = is_localhost_url(self.base_url)
        effective_effort = (
            self._normalize_reasoning_effort(reasoning_effort, is_local=is_local)
            if isinstance(reasoning_effort, str) and reasoning_effort.strip()
            else self.reasoning_effort
        )
        if effective_effort is not None:
            # Top-level reasoning_effort (supported by Ollama /v1/chat/completions & OpenAI).
            # Never send Ollama-native "think": false which /v1/chat/completions ignores.
            payload["reasoning_effort"] = effective_effort
        if max_output_tokens is not None and int(max_output_tokens) > 0:
            payload["max_tokens"] = int(max_output_tokens)
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if tools:
            payload["tools"] = self._get_openai_tools_cached(tools)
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
        thinking_level: str | None = None,
        reasoning_effort: str | None = None,
        max_output_tokens: int | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Execute one OpenAI-compatible Chat Completions turn and yield Clea StreamChunks."""
        cache = self._effective_health_cache()
        if cache is not None and cache.is_offline(self.base_url):
            rem = cache.remaining_cooldown_seconds(self.base_url)
            raise OpenAICompatError(
                f"Local planner endpoint unreachable ({self.base_url}); "
                f"Ollama health cache in COOLDOWN_OFFLINE ({rem:.0f}s remaining)."
            )

        # Explicit reasoning_effort always wins; Gemini adaptive thinking_level hints
        # must NEVER override a configured self.reasoning_effort (e.g. "none" on local
        # Ollama qwen3.5:4b) or implicitly enable thinking on localhost endpoints.
        resolved_effort: str | None = reasoning_effort
        if resolved_effort is None and self.reasoning_effort is None:
            if thinking_level is not None and not is_localhost_url(self.base_url):
                resolved_effort = thinking_level

        payload = self._build_payload(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            response_format=response_format,
            reasoning_effort=resolved_effort,
            max_output_tokens=max_output_tokens,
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
            if cache is not None:
                cache.mark_offline(self.base_url, error=str(exc))
            if is_localhost_url(self.base_url):
                raise OpenAICompatError(
                    f"Local planner endpoint unreachable ({self.base_url}); "
                    "ensure Ollama is running."
                ) from exc
            raise OpenAICompatError(
                f"OpenAI-compatible endpoint unreachable ({self.base_url}): {exc}"
            ) from exc
        except httpx.TimeoutException as exc:
            if cache is not None:
                cache.mark_offline(self.base_url, error=str(exc))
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

        if cache is not None:
            cache.mark_healthy(self.base_url)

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
        cleaned_text = ""
        if isinstance(raw_content, str) and raw_content:
            cleaned_text = _strip_inline_think_blocks(raw_content)
        elif isinstance(raw_content, list):
            text_parts = [
                str(part.get("text") or "")
                for part in raw_content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            cleaned_text = _strip_inline_think_blocks("".join(text_parts))

        emitted_tool_calls: list[ToolCall] = []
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
                emitted_tool_calls.append(ToolCall(id=call_id, name=name, arguments=args))

        if not emitted_tool_calls and cleaned_text and tools:
            allowed_names = {t.name for t in tools}
            cleaned_text, emitted_tool_calls = _extract_fallback_tool_calls_from_content(
                cleaned_text,
                allowed_tool_names=allowed_names,
            )

        if cleaned_text:
            yield StreamChunk(type="text_delta", text=cleaned_text)

        for tool_call in emitted_tool_calls:
            yield StreamChunk(type="tool_call", tool_call=tool_call)

        usage = _parse_usage(data.get("usage"))
        normalized_finish: str | None = None
        if finish_reason == "length":
            normalized_finish = "MAX_TOKENS"
        elif finish_reason in {"stop", "tool_calls"}:
            normalized_finish = "STOP"
        elif finish_reason:
            normalized_finish = finish_reason.upper()
        yield StreamChunk(type="done", usage=usage, finish_reason=normalized_finish)
