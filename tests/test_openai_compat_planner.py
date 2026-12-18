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
