"""Deterministic mocked tests for OpenAICompatProvider, TaskPlanner/Consolidation wiring,
and GeminiProvider 503 retry / timeout collision fixes.

Zero live Ollama or Gemini calls, zero real desktop hooks, zero %LOCALAPPDATA%\\clea writes.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

try:
    import httpx
except ImportError:  # pragma: no cover - Clea's venv bundles httpx2
    import httpx2 as httpx  # type: ignore[no-redef]

from google.genai import errors as genai_errors

from clea.config import (
    DEFAULT_GEMINI_FIRST_EVENT_TIMEOUT_S,
    build_planner_provider,
    load_planner_config,
    resolve_consolidation_provider,
)
from clea.core.agent import AgentLoop
from clea.core.daemon import CleaDaemon, build_daemon
from clea.core.task_planner import TaskPlanner
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk, ToolCall
from clea.providers.gemini import (
    DEFAULT_FIRST_EVENT_TIMEOUT,
    DEFAULT_MAX_RETRIES,
    GeminiProvider,
)
from clea.providers.openai_compat import (
    OpenAICompatError,
    OpenAICompatProvider,
    _compact_schema_descriptions,
    _compact_tool_description,
    _parse_tool_call_arguments,
    _strip_inline_think_blocks,
    _to_openai_messages,
)
from clea.tools.registry import AuditLogger, RiskLevel, ToolRegistry

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _json_response(payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code=status_code, json=payload)


class _DummyProvider(LLMProvider):
    provider_name = "dummy"

    @property
    def model_name(self) -> str:
        return "dummy-model"

    async def stream_turn(self, **_kwargs: Any):
        yield StreamChunk(type="done")


# ---------------------------------------------------------------------------
# 1. Multi-step TaskPlanner backed by mocked OpenAICompatProvider
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_planner_multistep_openai_compat_wire_format_and_reasoning_effort(
    tmp_path: Path,
) -> None:
    captured_requests: list[dict[str, Any]] = []
    captured_headers: list[dict[str, str]] = []
    turn = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        assert str(request.url) == "http://127.0.0.1:11434/v1/chat/completions"
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        captured_headers.append(dict(request.headers))

        if turn == 1:
            return _json_response(
                {
                    "id": "chatcmpl-1",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "reasoning": "Internal hidden chain of thought to ignore",
                                "tool_calls": [
                                    {
                                        "id": "call_open_1",
                                        "type": "function",
                                        "function": {
                                            "name": "open_url",
                                            "arguments": json.dumps(
                                                {"url": "https://www.youtube.com"}
                                            ),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 180, "completion_tokens": 22, "total_tokens": 202},
                }
            )
        if turn == 2:
            return _json_response(
                {
                    "id": "chatcmpl-2",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_snap_2",
                                        "type": "function",
                                        "function": {
                                            "name": "ui_snapshot",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                }
            )
        if turn == 3:
            return _json_response(
                {
                    "id": "chatcmpl-3",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_act_3",
                                        "type": "function",
                                        "function": {
                                            "name": "ui_act",
                                            "arguments": json.dumps(
                                                {"ref": "b1", "action": "click"}
                                            ),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                }
            )
        return _json_response(
            {
                "id": "chatcmpl-4",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": (
                                "<think>Verify final summary</think>"
                                "Opened YouTube and started playing the first video."
                            ),
                            "reasoning": "Should never leak into summary",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 310, "completion_tokens": 14, "total_tokens": 324},
            }
        )

    transport = httpx.MockTransport(_handler)
    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        reasoning_effort="none",
        timeout_s=45.0,
        transport=transport,
    )

    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    executed: list[tuple[str, dict[str, Any]]] = []
    registry.register(
        name="open_url",
        description="Open a URL in the browser.",
        input_schema={
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: (
            executed.append(("open_url", kw))
            or {
                "ok": True,
                "status": "opened",
                "url": kw["url"],
                "transport": "mv3_extension",
                "goal_verified": True,
                "verification_scope": "browser_dom",
            }
        ),
    )
    registry.register(
        name="ui_snapshot",
        description="Inspect UI elements.",
        input_schema={"type": "object", "properties": {}},
        handler=lambda **kw: (
            executed.append(("ui_snapshot", kw))
            or {
                "ok": True,
                "source": "cdp",
                "elements": [{"ref": "b1", "role": "link", "name": "Lofi Girl"}],
            }
        ),
    )
    registry.register(
        name="ui_act",
        description="Act on a grounded UI ref.",
        input_schema={
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "action": {"type": "string"},
            },
            "required": ["ref"],
        },
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: (
            executed.append(("ui_act", kw))
            or {
                "ok": True,
                "ref": kw["ref"],
                "view_changed": True,
                "goal_verified": True,
                "verification_scope": "browser_dom",
            }
        ),
    )

    planner = TaskPlanner(registry=registry, provider=provider)
    result = await planner.run_task("Open YouTube and play Lofi Girl")

    assert result.ok is True
    assert result.status == "succeeded"
    assert result.goal_verified is True
    assert result.steps_taken == 3
    assert result.verification_scope == "browser_dom"
    assert result.summary == "Opened YouTube and started playing the first video."
    assert "Internal hidden" not in result.summary
    assert "<think>" not in result.summary
    assert [name for name, _ in executed] == ["open_url", "ui_snapshot", "ui_act"]

    # Wire-level assertions
    assert len(captured_requests) == 4
    for req_body in captured_requests:
        assert req_body["model"] == "qwen3.5:4b"
        assert req_body["reasoning_effort"] == "none"
        assert "think" not in req_body
        assert req_body["messages"][0]["role"] == "system"
        assert all(t["type"] == "function" and "function" in t for t in req_body["tools"])

    # Default localhost API key sent in Authorization header
    assert captured_headers[0]["authorization"] == "Bearer ollama"

    # Verify multi-turn assistant tool_calls + tool role serialization on final turn
    final_msgs = captured_requests[-1]["messages"]
    assistant_with_calls = [
        m for m in final_msgs if m["role"] == "assistant" and m.get("tool_calls")
    ]
    tool_role_msgs = [m for m in final_msgs if m["role"] == "tool"]
    assert len(assistant_with_calls) == 3
    assert len(tool_role_msgs) == 3
    assert tool_role_msgs[0]["tool_call_id"] == "call_open_1"
    assert tool_role_msgs[1]["tool_call_id"] == "call_snap_2"
    assert tool_role_msgs[2]["tool_call_id"] == "call_act_3"
    # Assistant tool_calls arguments serialized as JSON strings per OpenAI spec
    assert isinstance(assistant_with_calls[0]["tool_calls"][0]["function"]["arguments"], str)


# ---------------------------------------------------------------------------
# 2. Graceful error handling: Ollama unreachable & malformed tool-call JSON
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_compat_connect_error_gives_actionable_ollama_message(
    tmp_path: Path,
) -> None:
    def _refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        transport=httpx.MockTransport(_refused),
    )

    with pytest.raises(OpenAICompatError, match="Local planner endpoint unreachable.*Ollama"):
        async for _ in provider.stream_turn(
            messages=[Message(role="user", content="hi")],
            tools=[],
            system_prompt="You are helpful.",
        ):
            pass

    # TaskPlanner wraps it cleanly into a failed TaskRunResult without crashing
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    planner = TaskPlanner(registry=registry, provider=provider)
    res = await planner.run_task("Open Notepad")
    assert res.ok is False
    assert res.status == "failed"
    assert res.goal_verified is False
    assert res.abort_reason == "planner_llm_error"
    assert "Ollama" in res.summary
    assert "unreachable" in res.summary.lower()


@pytest.mark.asyncio
async def test_openai_compat_malformed_tool_call_json_recovery_and_rejection(
    tmp_path: Path,
) -> None:
    # Recoverable JSON (markdown fence + trailing comma) parses cleanly
    recovered = _parse_tool_call_arguments(
        '```json\n{"ref": "b1", "action": "click",}\n```',
        tool_name="ui_act",
    )
    assert recovered == {"ref": "b1", "action": "click"}

    # Unrecoverable JSON produces structured error marker instead of raising JSONDecodeError
    broken = _parse_tool_call_arguments("{ref: broken", tool_name="ui_act")
    assert "_argument_parse_error" in broken

    # End-to-end TaskPlanner: turn 1 returns malformed JSON -> rejected without invoking handler
    # -> model sees malformed_tool_call_arguments feedback and succeeds on turn 2!
    turn = 0
    seen_tool_feedback: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        body = json.loads(request.content.decode("utf-8"))
        for msg in body["messages"]:
            if msg["role"] == "tool":
                seen_tool_feedback.append(msg["content"])

        if turn == 1:
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_bad_1",
                                        "type": "function",
                                        "function": {
                                            "name": "ui_act",
                                            "arguments": '{"ref": "b1", "action": ',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if turn == 2:
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_good_2",
                                        "type": "function",
                                        "function": {
                                            "name": "ui_act",
                                            "arguments": '{"ref": "b1", "action": "click"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Clicked button b1 successfully.",
                        }
                    }
                ]
            }
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        transport=httpx.MockTransport(_handler),
    )
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    invocations: list[dict[str, Any]] = []
    registry.register(
        name="ui_act",
        description="Act on grounded ref.",
        input_schema={"type": "object", "properties": {"ref": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: (
            invocations.append(kw)
            or {"ok": True, "ref": kw["ref"], "view_changed": True, "goal_verified": True}
        ),
    )

    planner = TaskPlanner(registry=registry, provider=provider)
    res = await planner.run_task("Click button b1")

    assert res.ok is True
    assert res.goal_verified is True
    assert invocations == [{"ref": "b1", "action": "click"}]
    assert any("malformed_tool_call_arguments" in fb for fb in seen_tool_feedback)


@pytest.mark.asyncio
async def test_openai_compat_context_length_400_adds_ollama_hint() -> None:
    def _too_long(_request: httpx.Request) -> httpx.Response:
        return _json_response(
            {"error": {"message": "the prompt is longer than the context length"}},
            status_code=400,
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        transport=httpx.MockTransport(_too_long),
    )
    with pytest.raises(OpenAICompatError, match="OLLAMA_CONTEXT_LENGTH"):
        async for _ in provider.stream_turn(
            messages=[Message(role="user", content="test")],
            tools=[],
            system_prompt="sys",
        ):
            pass


# ---------------------------------------------------------------------------
# 3. Config & Memory Consolidation Routing via OpenAICompatProvider
# ---------------------------------------------------------------------------


def test_config_defaults_to_gemini_and_autoselects_openai_compat_on_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "CLEA_PLANNER_PROVIDER",
        "CLEA_PLANNER_BASE_URL",
        "CLEA_PLANNER_API_KEY",
        "CLEA_PLANNER_MODEL",
        "CLEA_PLANNER_REASONING_EFFORT",
        "CLEA_PLANNER_TIMEOUT_S",
        "CLEA_PLANNER_TEMPERATURE",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg_default = load_planner_config()
    assert cfg_default.provider == "gemini"
    assert cfg_default.model == "gemini-3.8-flash"

    # Setting CLEA_PLANNER_BASE_URL auto-selects openai_compat + localhost key "ollama"
    monkeypatch.setenv("CLEA_PLANNER_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("CLEA_PLANNER_REASONING_EFFORT", "none")
    cfg_local = load_planner_config()
    assert cfg_local.provider == "openai_compat"
    assert cfg_local.model == "qwen3.5:4b"
    assert cfg_local.api_key == "ollama"
    assert cfg_local.reasoning_effort == "none"
    assert cfg_local.timeout_s == 45.0

    built = build_planner_provider()
    assert isinstance(built, OpenAICompatProvider)
    assert built.model_name == "qwen3.5:4b"
    assert built.reasoning_effort == "none"
    assert built.compact_tool_schemas is True

    # Cloud endpoint (Groq/OpenRouter) does not default api_key to "ollama"
    monkeypatch.setenv("CLEA_PLANNER_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setenv("CLEA_PLANNER_API_KEY", "gsk_test_key")
    monkeypatch.setenv("CLEA_PLANNER_MODEL", "llama-3.3-70b-versatile")
    built_cloud = build_planner_provider()
    assert isinstance(built_cloud, OpenAICompatProvider)
    assert built_cloud.api_key == "gsk_test_key"
    assert built_cloud.compact_tool_schemas is False

    # Invalid provider raises ValueError
    monkeypatch.setenv("CLEA_PLANNER_PROVIDER", "unknown_backend")
    with pytest.raises(ValueError, match="Unsupported CLEA_PLANNER_PROVIDER"):
        load_planner_config()


@pytest.mark.asyncio
async def test_memory_consolidation_routes_through_openai_compat_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "summary": (
                                        "User stated they run Ollama locally with qwen3.5:4b "
                                        "and prefer dark mode."
                                    ),
                                    "operations": [
                                        {
                                            "op": "add",
                                            "target_section": "Preferences",
                                            "text": (
                                                "User prefers dark mode and local Ollama "
                                                "qwen3.5:4b for planning."
                                            ),
                                            "source_tag": "stated",
                                            "reason": "Explicitly stated by user",
                                        }
                                    ],
                                }
                            ),
                        }
                    }
                ]
            }
        )

    planner_provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        reasoning_effort="none",
        transport=httpx.MockTransport(_handler),
    )

    monkeypatch.setenv("CLEA_CONSOLIDATION_USE_PLANNER", "1")
    monkeypatch.delenv("CLEA_CONSOLIDATION_PROVIDER", raising=False)
    monkeypatch.delenv("CLEA_CONSOLIDATION_MODEL", raising=False)

    # Verify daemon wires ConsolidationManager to reuse planner's OpenAICompatProvider
    mem = MemoryStore(base_dir=tmp_path / "clea_data")
    mem.ensure_initialized()
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    agent = AgentLoop(provider=_DummyProvider(), registry=registry, memory=mem)
    daemon = CleaDaemon(agent=agent, port=0, planner_provider=planner_provider)
    assert daemon.consolidation.provider is planner_provider
    assert daemon.task_planner._provider is planner_provider

    # Run real ConsolidationManager end-to-end against mocked OpenAICompatProvider
    sid = "sess-local-ollama-1"
    mem.append_transcript_message(
        session_id=sid,
        role="user",
        text="I prefer dark mode everywhere.",
    )
    mem.append_transcript_message(
        session_id=sid,
        role="assistant",
        text="Got it, dark mode noted.",
    )
    mem.append_transcript_message(
        session_id=sid,
        role="user",
        text="I also run Ollama with qwen3.5:4b locally for task planning.",
    )
    mem.append_transcript_message(
        session_id=sid,
        role="assistant",
        text="Noted your local Ollama setup.",
    )

    ok = await daemon.consolidation.consolidate_session(sid, force=True)
    assert ok is True
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["reasoning_effort"] == "none"
    # Clea's Gemini-style response_format translated to OpenAI json_schema on the wire
    assert captured_payloads[0]["response_format"]["type"] == "json_schema"
    assert "schema" in captured_payloads[0]["response_format"]["json_schema"]
    memory_text = (mem.memory_dir / "MEMORY.md").read_text(encoding="utf-8")
    assert "qwen3.5:4b" in memory_text

    # Verify explicit CLEA_CONSOLIDATION_PROVIDER + MODEL creates a dedicated client
    monkeypatch.delenv("CLEA_CONSOLIDATION_USE_PLANNER", raising=False)
    monkeypatch.setenv("CLEA_CONSOLIDATION_PROVIDER", "openai_compat")
    monkeypatch.setenv("CLEA_CONSOLIDATION_MODEL", "qwen3.5:7b")
    resolved = resolve_consolidation_provider(
        default_provider=_DummyProvider(),
        planner_provider=planner_provider,
    )
    assert isinstance(resolved, OpenAICompatProvider)
    assert resolved.model == "qwen3.5:7b"
    assert resolved.base_url == "http://127.0.0.1:11434/v1"


# ---------------------------------------------------------------------------
# 4. GeminiProvider 503 retry recovery, preserved status, & SDK retry disable
# ---------------------------------------------------------------------------


def test_gemini_provider_disables_nested_sdk_retries_and_uses_20s_default_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLEA_GEMINI_FIRST_EVENT_TIMEOUT_S", raising=False)
    monkeypatch.delenv("CLEA_FIRST_EVENT_TIMEOUT", raising=False)

    provider = GeminiProvider(api_key="test-key")
    assert DEFAULT_FIRST_EVENT_TIMEOUT == 20.0
    assert DEFAULT_GEMINI_FIRST_EVENT_TIMEOUT_S == 20.0
    assert DEFAULT_MAX_RETRIES == 3
    assert provider.first_event_timeout_s == 20.0
    assert provider.max_retries == 3

    # Verify google-genai SDK nested retries are disabled (attempts=1)
    retry_opts = provider._client._api_client._http_options.retry_options
    assert retry_opts is not None
    assert retry_opts.attempts == 1

    # Verify CLEA_GEMINI_FIRST_EVENT_TIMEOUT_S overrides default
    monkeypatch.setenv("CLEA_GEMINI_FIRST_EVENT_TIMEOUT_S", "27.5")
    provider_custom = GeminiProvider(api_key="test-key")
    assert provider_custom.first_event_timeout_s == 27.5


@pytest.mark.asyncio
async def test_gemini_provider_retries_503_with_backoff_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr("clea.providers.gemini.asyncio.sleep", _fake_sleep)

    class _FakeSuccessStream:
        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            yield SimpleNamespace(
                event_type="step.delta",
                index=0,
                delta=SimpleNamespace(type="text", text="Recovered after 503."),
            )
            yield SimpleNamespace(
                event_type="interaction.completed",
                interaction=SimpleNamespace(status="completed", usage=None, steps=[]),
            )

    async def _create(**_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise genai_errors.ServerError(
                503,
                {"error": {"code": 503, "message": "Service Unavailable", "status": "UNAVAILABLE"}},
                None,
            )
        return _FakeSuccessStream()

    provider = GeminiProvider(api_key="test-key", max_retries=3)
    provider._client = SimpleNamespace(
        aio=SimpleNamespace(interactions=SimpleNamespace(create=_create))
    )

    chunks = [
        c
        async for c in provider.stream_turn(
            messages=[Message(role="user", content="hello")],
            tools=[],
            system_prompt="Be concise.",
        )
    ]

    assert attempts == 3
    assert [c.text for c in chunks if c.type == "text_delta"] == ["Recovered after 503."]
    # Short jittered backoff: first delay in [0.6, 0.72], second in [1.5, 1.8]
    assert len(sleep_delays) == 2
    assert 0.6 <= sleep_delays[0] <= 0.75
    assert 1.5 <= sleep_delays[1] <= 1.85


@pytest.mark.asyncio
async def test_gemini_provider_preserves_503_status_on_retry_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr("clea.providers.gemini.asyncio.sleep", _fake_sleep)

    async def _always_503(**_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise genai_errors.ServerError(
            503,
            {"error": {"code": 503, "message": "Service Unavailable", "status": "UNAVAILABLE"}},
            None,
        )

    provider = GeminiProvider(api_key="test-key", max_retries=3)
    provider._client = SimpleNamespace(
        aio=SimpleNamespace(interactions=SimpleNamespace(create=_always_503))
    )

    with pytest.raises(genai_errors.ServerError) as exc_info:
        async for _ in provider.stream_turn(
            messages=[Message(role="user", content="hello")],
            tools=[],
            system_prompt="Be concise.",
        ):
            pass

    assert attempts == 4  # 1 initial + 3 retries
    assert len(sleep_delays) == 3
    assert exc_info.value.code == 503
    assert "503" in str(exc_info.value)
    assert "Service Unavailable" in str(exc_info.value)


@pytest.mark.asyncio
async def test_gemini_provider_does_not_retry_non_retryable_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep_mock = AsyncMock()
    monkeypatch.setattr("clea.providers.gemini.asyncio.sleep", sleep_mock)
    attempts = 0

    async def _always_400(**_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise genai_errors.ClientError(
            400,
            {"error": {"code": 400, "message": "Invalid argument", "status": "INVALID_ARGUMENT"}},
            None,
        )

    provider = GeminiProvider(api_key="test-key", max_retries=3)
    provider._client = SimpleNamespace(
        aio=SimpleNamespace(interactions=SimpleNamespace(create=_always_400))
    )

    with pytest.raises(genai_errors.ClientError) as exc_info:
        async for _ in provider.stream_turn(
            messages=[Message(role="user", content="hello")],
            tools=[],
            system_prompt="Be concise.",
        ):
            pass

    assert attempts == 1
    assert exc_info.value.code == 400
    sleep_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# 5. Repeated ui_snapshot anti-loop escalation & stale snapshot superseding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_planner_escalates_repeated_ui_snapshots_and_supersedes_old_snapshots(
    tmp_path: Path,
) -> None:
    captured_turns: list[list[dict[str, Any]]] = []
    turn = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        body = json.loads(request.content.decode("utf-8"))
        captured_turns.append(body["messages"])
        if turn in {1, 2}:
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"call_snap_{turn}",
                                        "type": "function",
                                        "function": {"name": "ui_snapshot", "arguments": "{}"},
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if turn == 3:
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_vis_3",
                                        "type": "function",
                                        "function": {
                                            "name": "locate_visual_target",
                                            "arguments": json.dumps(
                                                {
                                                    "target_description": "Green Play icon",
                                                    "action": "click",
                                                }
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Clicked the green Play icon.",
                        }
                    }
                ]
            }
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        transport=httpx.MockTransport(_handler),
    )
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        handler=lambda **_kw: {
            "ok": True,
            "source": "uia_com",
            "elements": [{"ref": "o1", "role": "ocr_text", "name": "Top result"}],
        },
    )
    registry.register(
        name="locate_visual_target",
        description="Visual grounding",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **_kw: {
            "ok": True,
            "found": True,
            "ref": "v1",
            "view_changed": True,
            "goal_verified": True,
            "verification_scope": "in_app_view",
        },
    )

    planner = TaskPlanner(registry=registry, provider=provider)
    res = await planner.run_task("Click the green Play icon")

    assert res.ok is True
    assert res.goal_verified is True
    assert "visual_grounding" in res.used_tiers

    # Turn 3 messages should show turn 1's snapshot superseded AND turn 2 carrying escalation hint
    tool_msgs_turn3 = [m for m in captured_turns[2] if m["role"] == "tool"]
    assert len(tool_msgs_turn3) == 2
    assert json.loads(tool_msgs_turn3[0]["content"]).get("superseded") is True
    snap2 = json.loads(tool_msgs_turn3[1]["content"])
    assert snap2["escalation_required"] == "locate_visual_target"


# ---------------------------------------------------------------------------
# 6. Edge-case hardening: think blocks, double-encoded JSON, compact schemas,
#    cross-host credential isolation, Gemini env/cancel handling, routing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_compat_think_stripping_double_encoded_json_and_length_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Complete, orphan closing </think>, and unclosed <think> blocks are all stripped
    assert _strip_inline_think_blocks("<think>hidden</think>Visible") == "Visible"
    assert _strip_inline_think_blocks("leaked chain of thought</think>\nFinal answer.") == (
        "Final answer."
    )
    assert _strip_inline_think_blocks("Answer.<think>cut off mid thought") == "Answer."

    # Double-encoded JSON string tool arguments recover cleanly
    double_encoded = json.dumps(json.dumps({"ref": "b1", "action": "click"}))
    assert _parse_tool_call_arguments(double_encoded, tool_name="ui_act") == {
        "ref": "b1",
        "action": "click",
    }

    # Non-JSON-serializable values in prior tool calls serialize safely via default=str
    wire_msgs = _to_openai_messages(
        [
            Message(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCall(id="c1", name="open_path_or_url", arguments={"path": Path("a/b.txt")})
                ],
            )
        ],
        system_prompt="sys",
    )
    assert "b.txt" in wire_msgs[1]["tool_calls"][0]["function"]["arguments"]

    # Abbreviation-safe compaction never chops mid-"e.g." and strips additionalProperties
    desc = "Navigate directly to an http/https URL (e.g. youtube.com, github.com) in the browser."
    compacted_desc = _compact_tool_description(desc, max_len=120)
    assert compacted_desc == desc
    assert not compacted_desc.endswith("(e.g")

    compacted_schema = _compact_schema_descriptions(
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "browser": {
                    "type": "string",
                    "description": "Optional explicit browser (e.g. chrome, edge).",
                }
            },
        }
    )
    assert "additionalProperties" not in compacted_schema
    assert "(e.g. chrome, edge)" in compacted_schema["properties"]["browser"]["description"]

    # finish_reason == "length" emits an actionable truncation warning for localhost
    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        transport=httpx.MockTransport(
            lambda _req: _json_response(
                {
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": "Truncated output"},
                            "finish_reason": "length",
                        }
                    ]
                }
            )
        ),
    )
    with caplog.at_level("WARNING"):
        chunks = [
            c
            async for c in provider.stream_turn(
                messages=[Message(role="user", content="hi")],
                tools=[],
                system_prompt="sys",
            )
        ]
    assert any(c.type == "text_delta" and c.text == "Truncated output" for c in chunks)
    assert any("finish_reason='length'" in rec.message for rec in caplog.records)
    assert any("OLLAMA_CONTEXT_LENGTH" in rec.message for rec in caplog.records)


def test_consolidation_config_does_not_leak_api_key_across_different_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    groq_planner = OpenAICompatProvider(
        base_url="https://api.groq.com/openai/v1",
        model="llama-3.3-70b-versatile",
        api_key="gsk_super_secret",
        reasoning_effort="low",
    )

    # Different consolidation host must NEVER receive Groq's secret key or model
    monkeypatch.setenv("CLEA_CONSOLIDATION_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.delenv("CLEA_CONSOLIDATION_API_KEY", raising=False)
    monkeypatch.delenv("CLEA_CONSOLIDATION_MODEL", raising=False)
    resolved_local = resolve_consolidation_provider(
        default_provider=_DummyProvider(),
        planner_provider=groq_planner,
    )
    assert isinstance(resolved_local, OpenAICompatProvider)
    assert resolved_local.base_url == "http://127.0.0.1:11434/v1"
    assert resolved_local.api_key == "ollama"
    assert resolved_local.model == "qwen3.5:4b"
    assert resolved_local.temperature == 0.1

    # Different cloud host without explicit key gets empty api_key, NOT Groq's key
    monkeypatch.setenv("CLEA_CONSOLIDATION_BASE_URL", "https://openrouter.ai/api/v1")
    resolved_other_cloud = resolve_consolidation_provider(
        default_provider=_DummyProvider(),
        planner_provider=groq_planner,
    )
    assert isinstance(resolved_other_cloud, OpenAICompatProvider)
    assert resolved_other_cloud.api_key == ""

    # Same host but different explicit api_key must NOT reuse planner_provider instance
    monkeypatch.setenv("CLEA_CONSOLIDATION_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setenv("CLEA_CONSOLIDATION_API_KEY", "gsk_consolidation_key")
    resolved_diff_key = resolve_consolidation_provider(
        default_provider=_DummyProvider(),
        planner_provider=groq_planner,
    )
    assert isinstance(resolved_diff_key, OpenAICompatProvider)
    assert resolved_diff_key is not groq_planner
    assert resolved_diff_key.api_key == "gsk_consolidation_key"

    # CLEA_CONSOLIDATION_PROVIDER=gemini with no model override preserves default Gemini model
    monkeypatch.delenv("CLEA_CONSOLIDATION_BASE_URL", raising=False)
    monkeypatch.delenv("CLEA_CONSOLIDATION_API_KEY", raising=False)
    monkeypatch.setenv("CLEA_CONSOLIDATION_PROVIDER", "gemini")
    default_gem = GeminiProvider(api_key="test-key", model="gemini-2.5-flash")
    resolved_gem = resolve_consolidation_provider(
        default_provider=default_gem,
        planner_provider=groq_planner,
    )
    assert resolved_gem is default_gem


@pytest.mark.asyncio
async def test_gemini_provider_env_fallback_and_cancelled_stream_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Whitespace in new env var falls through to legacy env var; invalid float falls back safely
    monkeypatch.setenv("CLEA_GEMINI_FIRST_EVENT_TIMEOUT_S", "   ")
    monkeypatch.setenv("CLEA_FIRST_EVENT_TIMEOUT", "14.5")
    monkeypatch.setenv("CLEA_STREAM_EVENT_TIMEOUT", "")
    p1 = GeminiProvider(api_key="test-key")
    assert p1.first_event_timeout_s == 14.5
    assert p1.stream_event_timeout_s == 25.0

    monkeypatch.setenv("CLEA_GEMINI_FIRST_EVENT_TIMEOUT_S", "not-a-number")
    monkeypatch.delenv("CLEA_FIRST_EVENT_TIMEOUT", raising=False)
    p2 = GeminiProvider(api_key="test-key")
    assert p2.first_event_timeout_s == 20.0

    # Cancellation mid-first-event closes attempt_ctx cleanly
    import asyncio

    exited = False
    started = asyncio.Event()

    class _HangingStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            nonlocal exited
            exited = True

        def __aiter__(self):
            return self

        async def __anext__(self):
            started.set()
            await asyncio.sleep(10.0)
            raise StopAsyncIteration

    async def _create(**_kwargs: Any) -> Any:
        return _HangingStream()

    p3 = GeminiProvider(api_key="test-key", first_event_timeout_s=5.0)
    p3._client = SimpleNamespace(aio=SimpleNamespace(interactions=SimpleNamespace(create=_create)))

    async def _consume() -> None:
        async for _ in p3.stream_turn(
            messages=[Message(role="user", content="hi")],
            tools=[],
            system_prompt="sys",
        ):
            pass

    task = asyncio.create_task(_consume())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert exited is True


@pytest.mark.asyncio
async def test_task_planner_tool_routing_preserves_gemini_tools_and_matches_local_phrasings(
    tmp_path: Path,
) -> None:
    from clea.tools import (
        register_builtin_tools,
        register_clipboard_tools,
        register_file_tools,
        register_system_control_tools,
        register_timer_tools,
        register_windows_os_tools,
    )
    from clea.tools.clipboard import ClipboardService
    from clea.tools.timers import TimerManager

    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    register_builtin_tools(registry)
    register_file_tools(registry)
    register_timer_tools(registry, TimerManager(storage_path=tmp_path / "timers.json"))
    register_system_control_tools(registry)
    register_clipboard_tools(registry, ClipboardService())
    register_windows_os_tools(registry)

    # Non-compact provider (e.g. Gemini / cloud) receives ALL allowlisted tools (zero regression)
    cloud_planner = TaskPlanner(registry=registry, provider=_DummyProvider())
    cloud_names = {t.name for t in cloud_planner.build_tool_definitions("Open YouTube")}
    assert "set_timer" in cloud_names
    assert "search_files" in cloud_names
    assert "read_clipboard" in cloud_names

    # Compact localhost provider routes natural phrasings accurately while keeping base prompt lean
    local_provider = OpenAICompatProvider(base_url="http://127.0.0.1:11434/v1", model="qwen3.5:4b")
    local_planner = TaskPlanner(registry=registry, provider=local_provider)
    yt_names = {t.name for t in local_planner.build_tool_definitions("Open YouTube")}
    assert "set_timer" not in yt_names
    assert "search_files" not in yt_names

    timer_names = {t.name for t in local_planner.build_tool_definitions("Wake me up in 5 mins")}
    assert "set_timer" in timer_names
    assert "set_reminder" in timer_names

    file_names = {
        t.name for t in local_planner.build_tool_definitions("Open C:\\Users\\ajeet\\notes.txt")
    }
    assert "open_path_or_url" in file_names
    assert "search_files" in file_names


@pytest.mark.asyncio
async def test_task_planner_distinct_ui_snapshots_not_flagged_as_repeated_noop(
    tmp_path: Path,
) -> None:
    turn = 0
    seen_snap2: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        body = json.loads(request.content.decode("utf-8"))
        if turn == 3:
            tool_msgs = [m for m in body["messages"] if m["role"] == "tool"]
            seen_snap2.update(json.loads(tool_msgs[-1]["content"]))
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Inspected Chrome and Spotify.",
                            }
                        }
                    ]
                }
            )
        app_name = "Chrome" if turn == 1 else "Spotify"
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": f"snap_{turn}",
                                    "type": "function",
                                    "function": {
                                        "name": "ui_snapshot",
                                        "arguments": json.dumps({"app_name": app_name}),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        transport=httpx.MockTransport(_handler),
    )
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        handler=lambda app_name="": {"ok": True, "source": "uia_com", "app": app_name},
    )
    planner = TaskPlanner(registry=registry, provider=provider)
    res = await planner.run_task("Compare Chrome and Spotify windows")
    assert res.ok is True
    assert "escalation_required" not in seen_snap2


def test_build_daemon_scales_memory_llm_timeouts_for_openai_compat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLEA_PLANNER_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("CLEA_PLANNER_TIMEOUT_S", "50.0")
    monkeypatch.setenv("CLEA_CONSOLIDATION_USE_PLANNER", "1")
    mem = MemoryStore(base_dir=tmp_path / "clea_data")
    mem.ensure_initialized()
    daemon = build_daemon(
        provider=_DummyProvider(),
        memory=mem,
        port=0,
        token="tok",
        token_file=tmp_path / "session_token",
        lock_file=tmp_path / "daemon.lock",
        mcp_config_path=tmp_path / "no_mcp.json",
    )
    assert isinstance(daemon.consolidation.provider, OpenAICompatProvider)
    assert daemon.agent.working_memory is not None
    assert daemon.agent.working_memory.llm_timeout_seconds >= 50.0
    assert daemon.agent.fact_reconciler is not None
    assert daemon.agent.fact_reconciler.llm_timeout_seconds >= 50.0


# ---------------------------------------------------------------------------
# 7. Anti-loop hardening: alternating ui_act <-> ui_snapshot, ok=True unchanged
#    cycles, failing read-only tools, compact history folding, config overrides,
#    and FactBankReconciler structured-output schema
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_planner_blocks_alternating_noop_ui_act_and_ui_snapshot_loop(
    tmp_path: Path,
) -> None:
    """Read-only ui_snapshot MUST NOT reset consecutive_noops on ui_act(view_changed=False)."""
    turn = 0
    act_calls = 0
    seen_snap2: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        body = json.loads(request.content.decode("utf-8"))
        if turn == 4:
            tool_msgs = [m for m in body["messages"] if m["role"] == "tool"]
            seen_snap2.update(json.loads(tool_msgs[-1]["content"]))
        # Alternating: ui_snapshot -> ui_act(o2) -> ui_snapshot -> ui_act(o2) -> ...
        is_snap = turn % 2 == 1
        call_name = "ui_snapshot" if is_snap else "ui_act"
        call_args = {"app_name": "Spotify"} if is_snap else {"ref": "o2", "action": "click"}
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": f"alt_{turn}",
                                    "type": "function",
                                    "function": {
                                        "name": call_name,
                                        "arguments": json.dumps(call_args),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        transport=httpx.MockTransport(_handler),
    )
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        handler=lambda **_kw: {
            "ok": True,
            "source": "uia_com",
            "app": "Spotify",
            "window_title": "Spotify",
            "elements": [
                {"ref": "o1", "role": "ocr_text", "name": "Home"},
                {"ref": "o2", "role": "ocr_text", "name": "Daily Mix 1"},
            ],
        },
    )

    def _noop_act(**kw: Any) -> dict[str, Any]:
        nonlocal act_calls
        act_calls += 1
        return {
            "ok": True,
            "ref": kw["ref"],
            "name": "Daily Mix 1",
            "view_changed": False,
            "goal_verified": False,
            "verification_scope": "in_app_view",
        }

    registry.register(
        name="ui_act",
        description="Act on ref",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=_noop_act,
    )

    planner = TaskPlanner(
        registry=registry, provider=provider, max_steps=12, max_consecutive_noops=2
    )
    res = await planner.run_task("Play Daily Mix 1 in Spotify")

    assert res.ok is False
    assert res.goal_verified is False
    assert res.abort_reason == "consecutive_noop_loop"
    assert act_calls == 2
    assert res.steps_taken == 4  # snap -> act -> snap -> act (aborted, never spun to 12!)
    assert seen_snap2.get("ui_state_unchanged_after_action") is True
    assert seen_snap2.get("escalation_required") == "locate_visual_target"


@pytest.mark.asyncio
async def test_task_planner_detects_ok_true_ui_act_plus_unchanged_ui_snapshot_cycle(
    tmp_path: Path,
) -> None:
    """Even if ui_act returns ok=True without view_changed=False, repeating it on an
    unchanged ui_snapshot injects escalation guidance and aborts cleanly instead of spinning."""
    turn = 0
    seen_snap2: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        body = json.loads(request.content.decode("utf-8"))
        if turn == 4:
            tool_msgs = [m for m in body["messages"] if m["role"] == "tool"]
            seen_snap2.update(json.loads(tool_msgs[-1]["content"]))
        is_snap = turn % 2 == 1
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": f"cyc_{turn}",
                                    "type": "function",
                                    "function": {
                                        "name": "ui_snapshot" if is_snap else "ui_act",
                                        "arguments": json.dumps(
                                            {"app_name": "Spotify"}
                                            if is_snap
                                            else {"ref": "o2", "action": "click"}
                                        ),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        transport=httpx.MockTransport(_handler),
    )
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        handler=lambda **_kw: {
            "ok": True,
            "source": "uia_com",
            "app": "Spotify",
            "window_title": "Spotify",
            "elements": [{"ref": "o2", "role": "ocr_text", "name": "Daily Mix 1"}],
        },
    )
    registry.register(
        name="ui_act",
        description="Act on ref",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        # Returns ok=True with view_changed=True (e.g. hover highlight) yet snapshot never changes
        handler=lambda **kw: {
            "ok": True,
            "ref": kw["ref"],
            "status": "clicked",
            "view_changed": True,
            "goal_verified": True,
        },
    )

    planner = TaskPlanner(
        registry=registry, provider=provider, max_steps=12, max_consecutive_noops=2
    )
    res = await planner.run_task("Play Daily Mix 1 in Spotify")

    assert res.ok is False
    assert res.goal_verified is False
    assert res.abort_reason == "consecutive_noop_loop"
    assert res.steps_taken <= 5
    assert seen_snap2.get("ui_state_unchanged_after_action") is True
    assert seen_snap2.get("escalation_required") == "locate_visual_target"


@pytest.mark.asyncio
async def test_task_planner_aborts_failing_readonly_tools_in_at_most_3_steps(
    tmp_path: Path,
) -> None:
    """Failing read-only tools (e.g. ui_snapshot on uninstalled app) must count toward no-ops."""
    turn = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        if turn == 1:
            call_name = "open_or_focus_app"
            call_args = {"app_name": "Blender"}
        else:
            # Mix case ("blender" vs "Blender") to also verify case-insensitive target keys
            call_name = "ui_snapshot"
            call_args = {"app_name": "blender" if turn % 2 == 0 else "Blender"}
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": f"fail_{turn}",
                                    "type": "function",
                                    "function": {
                                        "name": call_name,
                                        "arguments": json.dumps(call_args),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        transport=httpx.MockTransport(_handler),
    )
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    registry.register(
        name="open_or_focus_app",
        description="Open app",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda app_name="": {
            "ok": False,
            "error": f"Application '{app_name}' is not installed.",
            "goal_verified": False,
        },
    )
    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        handler=lambda app_name="": {
            "ok": False,
            "error": f"Target window '{app_name}' not found.",
            "goal_verified": False,
        },
    )

    planner = TaskPlanner(
        registry=registry, provider=provider, max_steps=12, max_consecutive_noops=2
    )
    res = await planner.run_task("Open Blender")

    assert res.ok is False
    assert res.goal_verified is False
    assert res.status == "failed"
    assert res.abort_reason == "consecutive_noop_loop"
    assert res.steps_taken <= 3


@pytest.mark.asyncio
async def test_task_planner_compact_history_folds_old_turns_and_strips_snapshot_coords(
    tmp_path: Path,
) -> None:
    """Long 10-step runs on localhost compact providers stay bounded with valid turn pairing."""
    captured_payloads: list[dict[str, Any]] = []
    turn = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)

        # Verify strict OpenAI message invariants on EVERY turn:
        # 1. No consecutive user messages
        roles = [m["role"] for m in body["messages"]]
        for prev_r, cur_r in zip(roles, roles[1:], strict=False):
            assert not (prev_r == "user" and cur_r == "user")
        # 2. Every tool message references an existing preceding assistant tool_call_id
        seen_call_ids: set[str] = set()
        for msg in body["messages"]:
            if msg["role"] == "assistant" and msg.get("tool_calls"):
                for tc in msg["tool_calls"]:
                    seen_call_ids.add(tc["id"])
            elif msg["role"] == "tool":
                assert msg["tool_call_id"] in seen_call_ids

        if turn == 1:
            call = ("open_url", {"url": "https://app.example.com/step/1"})
        elif turn in {2, 4, 6, 8}:
            call = ("ui_snapshot", {})
        elif turn in {3, 5, 7, 9}:
            call = ("ui_act", {"ref": "b1", "action": "click"})
        elif turn == 10:
            call = ("control_media_volume", {"action": "set_volume", "level": 35})
        else:
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Completed all 4 stages and set volume to 35%.",
                            }
                        }
                    ]
                }
            )
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": f"Step {turn} verbose narration that should be trimmed.",
                            "tool_calls": [
                                {
                                    "id": f"step_{turn}",
                                    "type": "function",
                                    "function": {
                                        "name": call[0],
                                        "arguments": json.dumps(call[1]),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        transport=httpx.MockTransport(_handler),
    )
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    stage = {"n": 1}
    registry.register(
        name="open_url",
        description="Open URL",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda url="": {
            "ok": True,
            "status": "opened",
            "url": url,
            "goal_verified": True,
            "details": "Verbose navigation log " * 25,
        },
    )
    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        handler=lambda **_kw: {
            "ok": True,
            "source": "cdp",
            "window_title": f"Step {stage['n']}",
            "elements": [
                {
                    "ref": "b1",
                    "role": "button",
                    "name": f"Next from step {stage['n']}",
                    "bounds": {"x": 100, "y": 200, "w": 80, "h": 30},
                    "center": {"cx": 140, "cy": 215},
                    "enabled": True,
                }
            ],
            "elements_by_ref": {"b1": {"ref": "b1", "bounds": {"x": 100, "y": 200}}},
        },
    )
    registry.register(
        name="ui_act",
        description="Act on ref",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: (
            stage.__setitem__("n", stage["n"] + 1)
            or {
                "ok": True,
                "ref": kw["ref"],
                "view_changed": True,
                "goal_verified": True,
                "details": "Verbose DOM delta telemetry " * 25,
            }
        ),
    )
    registry.register(
        name="control_media_volume",
        description="Control volume",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: {
            "ok": True,
            "level": kw.get("level"),
            "goal_verified": True,
            "details": "Verbose audio session log " * 20,
        },
    )

    planner = TaskPlanner(registry=registry, provider=provider, max_steps=12)
    res = await planner.run_task("Complete the 4-step wizard and set volume to 35%")

    assert res.ok is True
    assert res.goal_verified is True
    assert res.steps_taken == 10

    # Verify coordinate bloat was stripped from ui_snapshot messages
    turn3_tool = [m for m in captured_payloads[2]["messages"] if m["role"] == "tool"][-1]
    snap_json = json.loads(turn3_tool["content"])
    assert "elements_by_ref" not in snap_json
    assert "bounds" not in snap_json["elements"][0]
    assert "center" not in snap_json["elements"][0]

    # Verify oldest turns folded cleanly onto messages[0] and history stays bounded
    final_msgs = captured_payloads[-1]["messages"]
    user_msg = next(m for m in final_msgs if m["role"] == "user")
    assert "[Completed earlier steps]" in user_msg["content"]
    assert "open_url(" in user_msg["content"]
    # Final turn history (excl. system prompt) should remain tightly bounded (<= 4 recent turns)
    assistant_turns_in_final = [m for m in final_msgs if m["role"] == "assistant"]
    assert len(assistant_turns_in_final) <= 5
    final_history_chars = len(json.dumps(final_msgs[1:]))
    assert final_history_chars < 2200


def test_resolve_consolidation_provider_respects_overrides_and_preserves_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planner_provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        reasoning_effort="none",
        temperature=0.1,
        timeout_s=45.0,
    )

    # 1. CLEA_CONSOLIDATION_USE_PLANNER=1 with explicit overrides on SAME model must NOT ignore them
    monkeypatch.setenv("CLEA_CONSOLIDATION_USE_PLANNER", "1")
    monkeypatch.setenv("CLEA_CONSOLIDATION_REASONING_EFFORT", "low")
    monkeypatch.setenv("CLEA_CONSOLIDATION_TEMPERATURE", "0.25")
    monkeypatch.setenv("CLEA_CONSOLIDATION_TIMEOUT_S", "60")
    resolved_same_model = resolve_consolidation_provider(
        default_provider=_DummyProvider(),
        planner_provider=planner_provider,
    )
    assert isinstance(resolved_same_model, OpenAICompatProvider)
    assert resolved_same_model is not planner_provider
    assert resolved_same_model.model == "qwen3.5:4b"
    assert resolved_same_model.reasoning_effort == "low"
    assert resolved_same_model.temperature == 0.25
    assert resolved_same_model.timeout_s == 60.0

    # 2. CLEA_CONSOLIDATION_USE_PLANNER=1 with different model preserves planner temperature
    monkeypatch.delenv("CLEA_CONSOLIDATION_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("CLEA_CONSOLIDATION_TEMPERATURE", raising=False)
    monkeypatch.delenv("CLEA_CONSOLIDATION_TIMEOUT_S", raising=False)
    monkeypatch.setenv("CLEA_CONSOLIDATION_MODEL", "qwen3.5:9b")
    resolved_diff_model = resolve_consolidation_provider(
        default_provider=_DummyProvider(),
        planner_provider=planner_provider,
    )
    assert isinstance(resolved_diff_model, OpenAICompatProvider)
    assert resolved_diff_model.model == "qwen3.5:9b"
    assert resolved_diff_model.temperature == 0.1
    assert resolved_diff_model.reasoning_effort == "none"
    assert resolved_diff_model.timeout_s == 45.0

    # 3. cfg.model override on default OpenAICompatProvider preserves temperature & honors timeout
    monkeypatch.delenv("CLEA_CONSOLIDATION_USE_PLANNER", raising=False)
    monkeypatch.setenv("CLEA_CONSOLIDATION_MODEL", "qwen3.5:9b")
    monkeypatch.setenv("CLEA_CONSOLIDATION_TIMEOUT_SECONDS", "55")
    resolved_default_override = resolve_consolidation_provider(
        default_provider=planner_provider,
    )
    assert isinstance(resolved_default_override, OpenAICompatProvider)
    assert resolved_default_override.model == "qwen3.5:9b"
    assert resolved_default_override.temperature == 0.1
    assert resolved_default_override.timeout_s == 55.0


@pytest.mark.asyncio
async def test_fact_bank_reconciler_schema_requires_fact_fields_and_filters_secrets(
    tmp_path: Path,
) -> None:
    from clea.memory.facts import FactBankReconciler

    captured_schemas: list[dict[str, Any]] = []
    call_num = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_num
        call_num += 1
        body = json.loads(request.content.decode("utf-8"))
        captured_schemas.append(body["response_format"]["json_schema"]["schema"])
        if call_num == 1:
            content = json.dumps(
                {
                    "decisions": [
                        {
                            "operation": "ADD",
                            "category": "preference",
                            "fact_key": "python_editor",
                            "fact_text": "User prefers VS Code for Python.",
                            "reason": "Explicitly stated",
                        }
                    ]
                }
            )
        else:
            # Extract existing id from prompt
            user_prompt = body["messages"][-1]["content"]
            import re

            m = re.search(r"id=(pref-[a-f0-9]+)", user_prompt)
            target_id = m.group(1) if m else None
            content = json.dumps(
                {
                    "decisions": [
                        {
                            "operation": "UPDATE",
                            "category": "preference",
                            "fact_key": "python_editor",
                            "fact_text": "User switched to Neovim for Python.",
                            "target_fact_id": target_id,
                            "reason": "Updated editor preference",
                        }
                    ]
                }
            )
        return _json_response({"choices": [{"message": {"role": "assistant", "content": content}}]})

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        reasoning_effort="none",
        transport=httpx.MockTransport(_handler),
    )
    mem = MemoryStore(base_dir=tmp_path / "clea_mem")
    mem.ensure_initialized()
    reconciler = FactBankReconciler(db=mem.memory_db, provider=provider)

    r_add = await reconciler.reconcile_text("Remember that I prefer VS Code for Python.")
    assert r_add.used_llm is True
    assert len(r_add.added_ids) == 1

    r_upd = await reconciler.reconcile_text("Actually I switched to Neovim for Python.")
    assert r_upd.used_llm is True
    assert len(r_upd.updated_ids) == 1
    assert len(r_upd.superseded_ids) == 1

    # Explicit secret command must be filtered BEFORE hitting the LLM
    calls_before_secret = call_num
    r_sec = await reconciler.reconcile_text(
        "Remember that my OpenAI API key is sk-proj-supersecretkey1234567890abcdef."
    )
    assert call_num == calls_before_secret
    assert r_sec.added_ids == []
    assert r_sec.deleted_ids == []

    # Verify required fields on ReconciliationDecision schema sent to provider
    item_schema = captured_schemas[0]["properties"]["decisions"]["items"]
    for req_field in ("operation", "category", "fact_key", "fact_text"):
        assert req_field in item_schema["required"]

    active = mem.memory_db.list_facts(status="active")
    assert len(active) == 1
    assert "Neovim" in active[0].fact_text


def test_fact_bank_reconciler_inherits_openai_compat_cold_load_timeout(tmp_path: Path) -> None:
    from clea.memory.facts import FactBankReconciler

    mem = MemoryStore(base_dir=tmp_path / "clea_timeout_mem")
    mem.ensure_initialized()

    # Default with no provider stays 20.0s
    r_none = FactBankReconciler(db=mem.memory_db, provider=None)
    assert r_none.llm_timeout_seconds == 20.0

    # OpenAICompatProvider with 45.0s cold-load budget is inherited automatically
    local_provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        timeout_s=45.0,
    )
    r_local = FactBankReconciler(db=mem.memory_db, provider=local_provider)
    assert r_local.llm_timeout_seconds == 45.0

    # Explicit llm_timeout_seconds override always wins
    r_override = FactBankReconciler(
        db=mem.memory_db,
        provider=local_provider,
        llm_timeout_seconds=7.5,
    )
    assert r_override.llm_timeout_seconds == 7.5


@pytest.mark.asyncio
async def test_task_planner_escalates_on_back_to_back_snapshot_toggling_include_ocr() -> None:
    """Calling ui_snapshot(include_ocr=True) then ui_snapshot(include_ocr=False) without
    an intervening action must immediately inject escalation_required='locate_visual_target',
    while upgrading include_ocr=False -> True with genuinely new OCR elements is still allowed."""
    captured_payloads: list[dict[str, Any]] = []
    turn = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        if turn == 1:
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c1",
                                        "type": "function",
                                        "function": {
                                            "name": "ui_snapshot",
                                            "arguments": json.dumps(
                                                {"app_name": "Spotify", "include_ocr": True}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if turn == 2:
            # Model tries toggling include_ocr=False without any intervening action
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c2",
                                        "type": "function",
                                        "function": {
                                            "name": "ui_snapshot",
                                            "arguments": json.dumps(
                                                {"app_name": "Spotify", "include_ocr": False}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if turn == 3:
            # Verify escalation hint was injected immediately after the 2nd snapshot
            last_tool = [m for m in body["messages"] if m["role"] == "tool"][-1]
            parsed = json.loads(last_tool["content"])
            assert parsed.get("escalation_required") == "locate_visual_target"
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c3",
                                        "type": "function",
                                        "function": {
                                            "name": "locate_visual_target",
                                            "arguments": json.dumps(
                                                {
                                                    "target_description": "Shuffle icon",
                                                    "app_name": "Spotify",
                                                    "action": "click",
                                                }
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Enabled shuffle in Spotify.",
                        }
                    }
                ]
            }
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        reasoning_effort="none",
        transport=httpx.MockTransport(_handler),
    )
    registry = ToolRegistry()
    registry.register(
        name="ui_snapshot",
        description="Snapshot window",
        risk_level=RiskLevel.READ_ONLY,
        auto_approve=True,
        handler=lambda **kw: {
            "ok": True,
            "source": "uia",
            "app": "Spotify",
            "window_title": "Spotify",
            "ocr_element_count": 2 if kw.get("include_ocr") else 0,
            "elements": (
                [{"ref": "o1", "role": "ocr_text", "name": "Home"}]
                if kw.get("include_ocr")
                else [{"ref": "e1", "role": "window", "name": "Spotify"}]
            ),
        },
    )
    registry.register(
        name="locate_visual_target",
        description="Visual grounding",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda **kw: {
            "ok": True,
            "found": True,
            "ref": "v1",
            "view_changed": True,
            "goal_verified": True,
            "verification_scope": "in_app_view",
        },
    )

    planner = TaskPlanner(registry=registry, provider=provider, max_steps=8)
    res = await planner.run_task("Enable shuffle in Spotify")
    assert res.ok is True
    assert res.goal_verified is True
    assert res.steps_taken == 3
    assert "visual_grounding" in res.used_tiers

    # Also verify legitimate False -> True OCR upgrade with new elements is NOT flagged as noop
    upgrade_payloads: list[dict[str, Any]] = []
    uturn = 0

    def _upgrade_handler(request: httpx.Request) -> httpx.Response:
        nonlocal uturn
        uturn += 1
        body = json.loads(request.content.decode("utf-8"))
        upgrade_payloads.append(body)
        if uturn == 1:
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "u1",
                                        "type": "function",
                                        "function": {
                                            "name": "ui_snapshot",
                                            "arguments": json.dumps(
                                                {"app_name": "Spotify", "include_ocr": False}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if uturn == 2:
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "u2",
                                        "type": "function",
                                        "function": {
                                            "name": "ui_snapshot",
                                            "arguments": json.dumps(
                                                {"app_name": "Spotify", "include_ocr": True}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        last_tool = [m for m in body["messages"] if m["role"] == "tool"][-1]
        parsed = json.loads(last_tool["content"])
        assert "escalation_required" not in parsed
        return _json_response(
            {"choices": [{"message": {"role": "assistant", "content": "Found OCR controls."}}]}
        )

    upgrade_provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        reasoning_effort="none",
        transport=httpx.MockTransport(_upgrade_handler),
    )
    planner2 = TaskPlanner(registry=registry, provider=upgrade_provider, max_steps=6)
    res2 = await planner2.run_task("Inspect Spotify controls")
    assert res2.ok is True
    assert res2.steps_taken == 2


def test_compact_schema_preserves_title_param_and_map_additional_properties() -> None:
    """Compacting tool schemas must never strip parameter names like 'title' or map schemas."""
    raw = {
        "type": "object",
        "title": "CreateIssueInput",
        "additionalProperties": False,
        "properties": {
            "repo": {"type": "string", "title": "RepoTitle", "description": "Repository slug."},
            "title": {"type": "string", "description": "Issue title to create."},
            "description": {"type": "string", "description": "Detailed body text."},
            "additionalProperties": {"type": "string", "description": "Literal param name."},
            "headers": {
                "type": "object",
                "description": "Custom HTTP headers.",
                "additionalProperties": {
                    "type": "string",
                    "title": "HeaderValue",
                    "description": "Header value string.",
                },
            },
        },
        "required": ["repo", "title"],
    }
    compacted = _compact_schema_descriptions(raw)
    assert "title" not in compacted
    assert "additionalProperties" not in compacted
    props = compacted["properties"]
    assert "title" in props
    assert props["title"]["type"] == "string"
    assert "description" in props
    assert "additionalProperties" in props
    assert "title" not in props["repo"]
    assert isinstance(props["headers"]["additionalProperties"], dict)
    assert props["headers"]["additionalProperties"]["type"] == "string"
    assert "title" not in props["headers"]["additionalProperties"]


def test_compact_history_protects_parallel_turn_and_folds_past_steering_and_snapshot() -> None:
    """History compaction protects all parallel calls in latest turn and folds past blockers."""
    from clea.core.task_planner import (
        _compact_history_for_small_context,
        _compact_snapshot_result_for_context,
    )

    # 1. Snapshot compaction strips href, deduplicates placeholder==name, and caps elements
    big_snap = {
        "ok": True,
        "url": "https://www.youtube.com/",
        "elements": [
            {
                "ref": f"b{i}",
                "role": "link",
                "name": f"Video {i}",
                "placeholder": f"Video {i}",
                "href": f"https://www.youtube.com/watch?v={i}",
            }
            for i in range(1, 51)
        ],
    }
    slim_snap = _compact_snapshot_result_for_context(big_snap)
    assert len(slim_snap["elements"]) == 35
    assert slim_snap["elements_truncated"] == 15
    assert "href" not in slim_snap["elements"][0]
    assert "placeholder" not in slim_snap["elements"][0]

    # 2. Parallel 3-tool-call latest turn: none of the 3 results should be truncated
    long_clip = "X" * 400
    long_files = [f"file_{i}.txt" for i in range(10)]
    msgs_parallel = [
        Message(role="user", content="Read clipboard, search files, and check volume"),
        Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id="p1", name="read_clipboard", arguments={}),
                ToolCall(id="p2", name="search_files", arguments={"query": "file"}),
                ToolCall(id="p3", name="system_control", arguments={"control": "volume"}),
            ],
        ),
        Message(
            role="tool",
            tool_call_id="p1",
            tool_name="read_clipboard",
            content=json.dumps({"ok": True, "text": long_clip}),
        ),
        Message(
            role="tool",
            tool_call_id="p2",
            tool_name="search_files",
            content=json.dumps({"ok": True, "files": long_files}),
        ),
        Message(
            role="tool",
            tool_call_id="p3",
            tool_name="system_control",
            content=json.dumps({"ok": True, "volume": 50}),
        ),
    ]
    _compact_history_for_small_context(msgs_parallel, keep_recent_tools=2)
    assert long_clip in msgs_parallel[2].content
    assert "file_9.txt" in msgs_parallel[3].content

    # 3. Folding continues past an early steering message AND an older live snapshot turn
    msgs_steered: list[Message] = [Message(role="user", content="Original goal")]
    # Turn 1: live ui_snapshot (must be preserved)
    msgs_steered.append(
        Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="s1", name="ui_snapshot", arguments={"app_name": "App"})],
        )
    )
    msgs_steered.append(
        Message(
            role="tool",
            tool_call_id="s1",
            tool_name="ui_snapshot",
            content=json.dumps({"ok": True, "elements": [{"ref": "b1", "name": "Play"}]}),
        )
    )
    # Mid-flight steering message
    msgs_steered.append(Message(role="user", content="[Mid-flight user steering]: Also mute."))
    # Turns 2..8: non-snapshot tool calls
    for step in range(2, 9):
        msgs_steered.append(
            Message(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCall(
                        id=f"c{step}",
                        name="ui_act",
                        arguments={"ref": f"b{step}", "action": "click"},
                    )
                ],
            )
        )
        msgs_steered.append(
            Message(
                role="tool",
                tool_call_id=f"c{step}",
                tool_name="ui_act",
                content=json.dumps({"ok": True, "view_changed": True, "details": "D" * 200}),
            )
        )

    _compact_history_for_small_context(msgs_steered, keep_recent_turns=4)
    # Steering message and live snapshot must both still be present
    assert any("[Mid-flight user steering]: Also mute." in m.content for m in msgs_steered)
    assert any(m.tool_name == "ui_snapshot" and "Play" in m.content for m in msgs_steered)
    # Turns 2..4 (after the steering message!) must have been folded into messages[0]
    assert "[Completed earlier steps]" in msgs_steered[0].content
    assert "ui_act(ref=b2" in msgs_steered[0].content
    assert "ui_act(ref=b3" in msgs_steered[0].content
    # Every remaining assistant tool_call still has its matching tool response immediately after
    for i, m in enumerate(msgs_steered):
        if m.role == "assistant" and m.tool_calls:
            assert msgs_steered[i + 1].role == "tool"
            assert msgs_steered[i + 1].tool_call_id == m.tool_calls[0].id


async def test_task_planner_open_or_focus_app_failure_allows_open_url_fallback() -> None:
    """When open_or_focus_app fails for a web service, hint allows open_url fallback."""
    registry = ToolRegistry()
    registry.register(
        name="open_or_focus_app",
        description="Open or focus app.",
        input_schema={"type": "object", "properties": {"app_name": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda app_name="": {
            "ok": False,
            "error": f"App '{app_name}' is not installed.",
            "goal_verified": False,
        },
    )
    registry.register(
        name="open_url",
        description="Open URL.",
        input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda url="": {
            "ok": True,
            "status": "opened",
            "url": url,
            "goal_verified": True,
        },
    )

    turn = 0
    captured_hint = ""

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn, captured_hint
        turn += 1
        body = json.loads(request.content.decode("utf-8"))
        if turn == 1:
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "open_or_focus_app",
                                            "arguments": json.dumps({"app_name": "YouTube"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        if turn == 2:
            tool_msg = [m for m in body["messages"] if m["role"] == "tool"][-1]
            parsed = json.loads(tool_msg["content"])
            captured_hint = str(parsed.get("hint") or "")
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_2",
                                        "type": "function",
                                        "function": {
                                            "name": "open_url",
                                            "arguments": json.dumps(
                                                {"url": "https://www.youtube.com"}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        return _json_response(
            {"choices": [{"message": {"role": "assistant", "content": "Opened YouTube."}}]}
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        reasoning_effort="none",
        transport=httpx.MockTransport(_handler),
    )
    planner = TaskPlanner(registry=registry, provider=provider, max_steps=6)
    res = await planner.run_task("Open YouTube")
    assert res.ok is True
    assert res.goal_verified is True
    assert res.steps_taken == 2
    assert "open_url" in captured_hint
    assert "Do NOT retry" in captured_hint


# ---------------------------------------------------------------------------
# 8. Cross-branch seam tests (WT1 OpenAI-compat planner x WT2 perf/anti-stuck)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seam_parallel_prefetch_rejects_malformed_json_via_guard0(
    tmp_path: Path,
) -> None:
    """Parallel read-only prefetch must NOT execute calls carrying _argument_parse_error."""
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    executed: list[tuple[str, dict[str, Any]]] = []

    def _search_files(**kwargs: Any) -> dict[str, Any]:
        executed.append(("search_files", dict(kwargs)))
        return {"ok": True, "matches": ["a.py"]}

    def _read_clipboard(**kwargs: Any) -> dict[str, Any]:
        executed.append(("read_clipboard", dict(kwargs)))
        return {"ok": True, "text": "clip"}

    registry.register(
        name="search_files",
        description="Search files",
        risk_level=RiskLevel.READ_ONLY,
        handler=_search_files,
    )
    registry.register(
        name="read_clipboard",
        description="Read clipboard",
        risk_level=RiskLevel.READ_ONLY,
        handler=_read_clipboard,
    )

    class _ScriptedParallelProvider(LLMProvider):
        provider_name = "scripted"

        def __init__(self) -> None:
            self.calls: list[list[Message]] = []
            self._turn = 0

        @property
        def model_name(self) -> str:
            return "scripted-seam"

        async def stream_turn(
            self,
            *,
            messages: list[Message],
            tools: list[Any],
            system_prompt: str,
            response_format: dict[str, Any] | None = None,
        ):
            self.calls.append([m.model_copy() for m in messages])
            self._turn += 1
            if self._turn == 1:
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c_ok",
                        name="read_clipboard",
                        arguments={},
                    ),
                )
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c_bad",
                        name="search_files",
                        arguments={"_argument_parse_error": "Expecting property name"},
                    ),
                )
                yield StreamChunk(type="done")
                return
            yield StreamChunk(type="text_delta", text="Handled malformed call.")
            yield StreamChunk(type="done")

    provider = _ScriptedParallelProvider()
    planner = TaskPlanner(registry=registry, provider=provider, max_steps=6)
    await planner.run_task("Read clipboard and search files")

    assert [name for name, _ in executed] == ["read_clipboard"]
    tool_msgs = {m.tool_call_id: m for m in provider.calls[-1] if m.role == "tool"}
    bad_payload = json.loads(tool_msgs["c_bad"].content)
    assert bad_payload["ok"] is False
    assert bad_payload["error"] == "malformed_tool_call_arguments"
    assert tool_msgs["c_bad"].is_error is True


@pytest.mark.asyncio
async def test_seam_compact_repeated_ui_snapshot_turn2_escalate_turn3_soft_block_turn4_abort(
    tmp_path: Path,
) -> None:
    """Compact planner: Turn 2 escalates + streaks, Turn 3 soft-blocks, Turn 4 aborts."""
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    snap_calls = 0

    def _ui_snapshot(app_name: str = "", include_ocr: bool = False) -> dict[str, Any]:
        nonlocal snap_calls
        snap_calls += 1
        return {
            "ok": True,
            "source": "uia_com",
            "app": app_name or "Notes",
            "window_title": "Notes",
            "elements": [
                {"ref": f"e{i}", "role": "button", "name": f"Action {i}"} for i in range(1, 12)
            ],
        }

    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        risk_level=RiskLevel.READ_ONLY,
        handler=_ui_snapshot,
    )

    captured_turns: list[list[dict[str, Any]]] = []
    turn = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        body = json.loads(request.content.decode("utf-8"))
        captured_turns.append(body["messages"])
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": f"snap_{turn}",
                                    "type": "function",
                                    "function": {
                                        "name": "ui_snapshot",
                                        "arguments": json.dumps({"app_name": "Notes"}),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        reasoning_effort="none",
        transport=httpx.MockTransport(_handler),
    )
    planner = TaskPlanner(
        registry=registry, provider=provider, max_steps=8, max_consecutive_noops=2
    )
    res = await planner.run_task("Click missing icon in Notes")

    assert res.ok is False
    assert res.abort_reason == "consecutive_noop_loop"
    assert snap_calls == 2  # Turn 1 & Turn 2 ran; Turn 3 soft-blocked; Turn 4 hard-aborted
    assert turn == 4

    # Turn 3 sees Turn 1 superseded (before compaction) and Turn 2 carrying both hints
    turn3_tools = [m for m in captured_turns[2] if m["role"] == "tool"]
    snap1_after_turn2 = json.loads(turn3_tools[0]["content"])
    assert snap1_after_turn2["superseded"] is True
    assert snap1_after_turn2["status"] == "superseded_snapshot"
    snap2_payload = json.loads(turn3_tools[1]["content"])
    assert snap2_payload["escalation_required"] == "locate_visual_target"
    assert snap2_payload["no_progress_snapshot_streak"] == 2

    # Turn 4 request sees Turn 3 soft-blocked without invoking the handler
    turn4_tools = [m for m in captured_turns[3] if m["role"] == "tool"]
    snap3_payload = json.loads(turn4_tools[-1]["content"])
    assert snap3_payload["status"] == "blocked_repeated_snapshot"


@pytest.mark.asyncio
async def test_seam_include_ocr_downgrade_escalates_while_upgrade_with_new_elements_does_not(
    tmp_path: Path,
) -> None:
    """include_ocr True->False escalates; False->True with new elements does not."""
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))

    def _ui_snapshot(app_name: str = "", include_ocr: bool = False) -> dict[str, Any]:
        base = [{"ref": "e1", "role": "button", "name": "Menu"}]
        if include_ocr:
            return {
                "ok": True,
                "source": "uia_com",
                "app": app_name or "Player",
                "window_title": "Player",
                "ocr_element_count": 1,
                "elements": [*base, {"ref": "o1", "role": "text", "name": "Play"}],
            }
        return {
            "ok": True,
            "source": "uia_com",
            "app": app_name or "Player",
            "window_title": "Player",
            "ocr_element_count": 0,
            "elements": base,
        }

    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        risk_level=RiskLevel.READ_ONLY,
        handler=_ui_snapshot,
    )

    async def _run_sequence(first_ocr: bool, second_ocr: bool) -> dict[str, Any]:
        seen_second: dict[str, Any] = {}
        turn = 0

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal turn
            turn += 1
            body = json.loads(request.content.decode("utf-8"))
            if turn == 3:
                tool_msgs = [m for m in body["messages"] if m["role"] == "tool"]
                seen_second.update(json.loads(tool_msgs[-1]["content"]))
                return _json_response(
                    {"choices": [{"message": {"role": "assistant", "content": "Done."}}]}
                )
            inc = first_ocr if turn == 1 else second_ocr
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"ocr_{turn}",
                                        "type": "function",
                                        "function": {
                                            "name": "ui_snapshot",
                                            "arguments": json.dumps(
                                                {"app_name": "Player", "include_ocr": inc}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            )

        provider = OpenAICompatProvider(
            base_url="http://127.0.0.1:11434/v1",
            model="qwen3.5:4b",
            reasoning_effort="none",
            transport=httpx.MockTransport(_handler),
        )
        planner = TaskPlanner(registry=registry, provider=provider, max_steps=6)
        await planner.run_task("Inspect Player controls")
        return seen_second

    downgrade_snap2 = await _run_sequence(True, False)
    assert downgrade_snap2.get("escalation_required") == "locate_visual_target"

    upgrade_snap2 = await _run_sequence(False, True)
    assert "escalation_required" not in upgrade_snap2


@pytest.mark.asyncio
async def test_seam_non_compact_supersedes_small_and_large_snapshots_without_ok_false_wipe(
    tmp_path: Path,
) -> None:
    """Non-compact planner supersedes small & large snapshots while ignoring ok=False."""
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    call_num = 0

    def _ui_snapshot(app_name: str = "") -> dict[str, Any]:
        nonlocal call_num
        call_num += 1
        if call_num == 1:
            # Small snapshot (< 400 chars)
            return {
                "ok": True,
                "window_title": "Small View",
                "elements": [{"ref": "e1", "name": "OK"}],
            }
        if call_num == 2:
            # Large snapshot (> 400 chars)
            return {
                "ok": True,
                "window_title": "Large View",
                "elements": [
                    {"ref": f"e{i}", "name": f"Control Item Number {i}"} for i in range(1, 20)
                ],
            }
        if call_num == 3:
            # Failed ok=False snapshot — must NOT supersede call 2
            return {"ok": False, "error": "window_temporarily_unavailable"}
        return {
            "ok": True,
            "window_title": "Final View",
            "elements": [{"ref": "e1", "name": "Done"}],
        }

    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        risk_level=RiskLevel.READ_ONLY,
        handler=_ui_snapshot,
    )

    class _NonCompactProvider(LLMProvider):
        provider_name = "gemini"

        def __init__(self) -> None:
            self.calls: list[list[Message]] = []
            self._turn = 0

        @property
        def model_name(self) -> str:
            return "gemini-seam-mock"

        async def stream_turn(
            self,
            *,
            messages: list[Message],
            tools: list[Any],
            system_prompt: str,
            response_format: dict[str, Any] | None = None,
        ):
            self.calls.append([m.model_copy() for m in messages])
            self._turn += 1
            if self._turn <= 4:
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id=f"nc_{self._turn}",
                        name="ui_snapshot",
                        arguments={"app_name": f"Win{self._turn}"},
                    ),
                )
                yield StreamChunk(type="done")
                return
            yield StreamChunk(type="text_delta", text="Inspected views.")
            yield StreamChunk(type="done")

    provider = _NonCompactProvider()
    planner = TaskPlanner(registry=registry, provider=provider, max_steps=8)
    await planner.run_task("Inspect windows")

    # After Turn 3 (ok=False), Turn 2's large snapshot must still be intact (not wiped!)
    turn4_tools = {m.tool_call_id: m for m in provider.calls[3] if m.role == "tool"}
    snap1_after_t3 = json.loads(turn4_tools["nc_1"].content)
    assert snap1_after_t3["status"] == "superseded_snapshot"
    assert snap1_after_t3["superseded"] is True
    assert snap1_after_t3["window_title"] == "Small View"
    snap2_after_t3 = json.loads(turn4_tools["nc_2"].content)
    assert "elements" in snap2_after_t3
    assert snap2_after_t3.get("superseded") is not True

    # After Turn 4 (ok=True), Turn 2's large snapshot is now superseded with both markers
    final_tools = {m.tool_call_id: m for m in provider.calls[-1] if m.role == "tool"}
    snap2_final = json.loads(final_tools["nc_2"].content)
    assert snap2_final["status"] == "superseded_snapshot"
    assert snap2_final["superseded"] is True
    assert snap2_final["window_title"] == "Large View"
    assert snap2_final["element_count"] == 19
    snap4_final = json.loads(final_tools["nc_4"].content)
    assert "elements" in snap4_final


def test_seam_fact_bank_reconciler_caches_hardened_required_fields(tmp_path: Path) -> None:
    """FactBankReconciler caches WT1's hardened ADD/UPDATE required fields."""
    from clea.memory.database import MemoryDatabase
    from clea.memory.facts import FactBankReconciler

    FactBankReconciler._CACHED_RESPONSE_FORMAT = None
    db = MemoryDatabase(tmp_path / "facts.db")
    try:
        reconciler = FactBankReconciler(db=db, provider=_DummyProvider())
        kw1 = reconciler._get_response_format_kwargs()
        kw2 = reconciler._get_response_format_kwargs()
        assert kw1["response_format"] is kw2["response_format"]
        assert kw1["response_format"] is FactBankReconciler._CACHED_RESPONSE_FORMAT
        decision_schema = kw1["response_format"]["schema"]["properties"]["decisions"]["items"]
        required = set(decision_schema.get("required") or [])
        assert {"operation", "category", "fact_key", "fact_text"}.issubset(required)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_seam_soft_blocked_snapshot_allows_recovery_and_subsequent_snapshot(
    tmp_path: Path,
) -> None:
    """After Turn 3 soft-block, obeying with a successful ui_act lets Turn 5 ui_snapshot run."""
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    state = {"clicked": False, "snap_calls": 0}

    def _ui_snapshot(app_name: str = "") -> dict[str, Any]:
        state["snap_calls"] += 1
        if state["clicked"]:
            return {
                "ok": True,
                "source": "uia_com",
                "app": app_name or "Notes",
                "window_title": "Notes - Save Dialog",
                "elements": [{"ref": "e9", "role": "button", "name": "Save"}],
            }
        return {
            "ok": True,
            "source": "uia_com",
            "app": app_name or "Notes",
            "window_title": "Notes",
            "elements": [{"ref": "e1", "role": "button", "name": "Open"}],
        }

    def _ui_act(ref: str = "", action: str = "click") -> dict[str, Any]:
        state["clicked"] = True
        return {
            "ok": True,
            "ref": ref,
            "action": action,
            "view_changed": True,
            "goal_verified": True,
        }

    registry.register(
        name="ui_snapshot",
        description="Snapshot UI",
        risk_level=RiskLevel.READ_ONLY,
        handler=_ui_snapshot,
    )
    registry.register(
        name="ui_act",
        description="Act on UI",
        risk_level=RiskLevel.REVERSIBLE,
        handler=_ui_act,
    )

    class _RecoveringProvider(LLMProvider):
        provider_name = "mock"

        def __init__(self) -> None:
            self._turn = 0
            self.seen_tool_payloads: list[dict[str, Any]] = []

        @property
        def model_name(self) -> str:
            return "mock-recover"

        async def stream_turn(
            self,
            *,
            messages: list[Message],
            tools: list[Any],
            system_prompt: str,
            response_format: dict[str, Any] | None = None,
        ):
            self._turn += 1
            if messages and messages[-1].role == "tool":
                self.seen_tool_payloads.append(json.loads(messages[-1].content))
            if self._turn in (1, 2, 3, 5):
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id=f"c{self._turn}",
                        name="ui_snapshot",
                        arguments={"app_name": "Notes"},
                    ),
                )
            elif self._turn == 4:
                yield StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c4",
                        name="ui_act",
                        arguments={"ref": "e1", "action": "click"},
                    ),
                )
            else:
                yield StreamChunk(type="text_delta", text="Opened Save dialog.")
            yield StreamChunk(type="done")

    provider = _RecoveringProvider()
    planner = TaskPlanner(
        registry=registry,
        provider=provider,
        max_steps=8,
        max_consecutive_noops=2,
    )
    res = await planner.run_task("Open the save dialog in Notes")

    assert res.ok is True
    assert res.status == "succeeded"
    assert res.goal_verified is True
    assert res.abort_reason is None
    assert state["snap_calls"] == 3  # Turns 1, 2, and 5 (Turn 3 soft-blocked)
    assert provider.seen_tool_payloads[2]["status"] == "blocked_repeated_snapshot"
    assert provider.seen_tool_payloads[-1]["window_title"] == "Notes - Save Dialog"


def test_openai_compat_reuses_message_image_b64_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """_to_openai_messages caches base64 encoding on Message._image_b64_cache."""
    import base64

    from clea.providers.openai_compat import _to_openai_messages

    encode_calls = 0
    real_b64encode = base64.b64encode

    def _counting_b64encode(data: bytes) -> bytes:
        nonlocal encode_calls
        encode_calls += 1
        return real_b64encode(data)

    monkeypatch.setattr(base64, "b64encode", _counting_b64encode)

    msg = Message(
        role="user",
        content="Describe this",
        image_bytes=b"\x89PNG\r\n\x1a\nfake",
        image_mime_type="image/png",
    )
    wire1 = _to_openai_messages([msg], "sys")
    wire2 = _to_openai_messages([msg], "sys")

    assert encode_calls == 1
    assert wire1 == wire2
    assert msg._image_b64_cache is not None
    assert wire1[1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
