"""Deterministic mocked unit tests for local qwen3.5:4b / OpenAICompatProvider
compatibility edge cases and TaskPlanner resilience fixes.

Zero live Ollama/Gemini network calls, zero real desktop hooks, zero %LOCALAPPDATA%\\clea writes.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

try:
    import httpx
except ImportError:  # pragma: no cover - Clea's venv bundles httpx2
    import httpx2 as httpx  # type: ignore[no-redef]

from clea.core.task_planner import (
    TaskPlanner,
    _normalize_grounded_tool_args,
    _sanitize_tool_definition_for_planner,
)
from clea.providers.base import Message, ToolCall
from clea.providers.openai_compat import (
    OpenAICompatProvider,
    _extract_fallback_tool_calls_from_content,
    _parse_tool_call_arguments,
    _shorten_prose,
    _strip_inline_think_blocks,
    _to_openai_tools,
)
from clea.tools.registry import AuditLogger, RiskLevel, ToolDefinition, ToolRegistry


def _json_response(payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code=status_code, json=payload)


# ---------------------------------------------------------------------------
# 1. Reasoning tag stripping & malformed JSON argument recovery
# ---------------------------------------------------------------------------


def test_strip_inline_think_blocks_handles_think_thinking_and_thought_variants() -> None:
    assert _strip_inline_think_blocks("<thinking>plan step 1</thinking>Opened YouTube.") == (
        "Opened YouTube."
    )
    assert _strip_inline_think_blocks("<thought>internal check</thought>Muted volume.") == (
        "Muted volume."
    )
    assert _strip_inline_think_blocks("leaked notes</thinking>\nDone.") == "Done."
    assert _strip_inline_think_blocks("Summary.<thought>cut off mid reasoning") == "Summary."
    # Normal prose with angle-bracket-free words is untouched
    assert _strip_inline_think_blocks("I think this worked.") == "I think this worked."


def test_parse_tool_call_arguments_recovers_think_prefix_and_extra_closing_brace() -> None:
    # Leaked <think> containing braces before valid JSON object
    with_think = '<think>need {ref: b1}</think>{"ref": "b1", "action": "click"}'
    assert _parse_tool_call_arguments(with_think, tool_name="ui_act") == {
        "ref": "b1",
        "action": "click",
    }

    # Extra trailing closing brace (classic small-model typo)
    extra_brace = '{"ref": "b1", "action": "click"}}'
    assert _parse_tool_call_arguments(extra_brace, tool_name="ui_act") == {
        "ref": "b1",
        "action": "click",
    }

    # Extra trailing brace combined with trailing comma inside object
    combo = '{"ref": "b1", "action": "click",}}'
    assert _parse_tool_call_arguments(combo, tool_name="ui_act") == {
        "ref": "b1",
        "action": "click",
    }

    # Truly truncated JSON still produces _argument_parse_error
    truncated = '{"ref": "b1", "action": '
    res_trunc = _parse_tool_call_arguments(truncated, tool_name="ui_act")
    assert "_argument_parse_error" in res_trunc

    # Broken comma continuation after an object must NOT silently drop trailing fields
    broken_cont = '{"ref": "b1"}, "action": "click"'
    res_cont = _parse_tool_call_arguments(broken_cont, tool_name="ui_act")
    assert "_argument_parse_error" in res_cont


# ---------------------------------------------------------------------------
# 2. Content-fallback tool-call extraction (Qwen XML, <tool_call>, fenced JSON)
# ---------------------------------------------------------------------------


def test_extract_fallback_tool_calls_from_content_formats_and_allowlist() -> None:
    allowed = {"open_url", "ui_act", "system_control"}

    # 1. Qwen/Hermes <tool_call> JSON block
    rem1, calls1 = _extract_fallback_tool_calls_from_content(
        '<tool_call>{"name": "open_url", "arguments": {"url": "https://example.com"}}</tool_call>',
        allowed_tool_names=allowed,
    )
    assert rem1 == ""
    assert len(calls1) == 1
    assert calls1[0].name == "open_url"
    assert calls1[0].arguments == {"url": "https://example.com"}

    # 2. Qwen3.5 XML <function=...><parameter=...> format with typed coercion
    xml_body = (
        "<tool_call>\n"
        "<function=system_control>\n"
        "<parameter=control>volume</parameter>\n"
        "<parameter=action>set</parameter>\n"
        "<parameter=level>35</parameter>\n"
        "<parameter=mute>false</parameter>\n"
        "</function>\n"
        "</tool_call>"
    )
    rem2, calls2 = _extract_fallback_tool_calls_from_content(xml_body, allowed_tool_names=allowed)
    assert rem2 == ""
    assert len(calls2) == 1
    assert calls2[0].name == "system_control"
    assert calls2[0].arguments == {
        "control": "volume",
        "action": "set",
        "level": 35,
        "mute": False,
    }

    # 3. Whole-message fenced JSON tool call
    fenced = '```json\n{"name": "ui_act", "arguments": {"ref": "b1", "action": "click",}}\n```'
    rem3, calls3 = _extract_fallback_tool_calls_from_content(fenced, allowed_tool_names=allowed)
    assert rem3 == ""
    assert len(calls3) == 1
    assert calls3[0].name == "ui_act"
    assert calls3[0].arguments == {"ref": "b1", "action": "click"}

    # 4. Whole-message JSON array of multiple tool calls
    arr = json.dumps(
        [
            {"name": "open_url", "arguments": {"url": "https://a.example"}},
            {"name": "ui_act", "parameters": {"ref": "b1", "action": "click"}},
        ]
    )
    rem4, calls4 = _extract_fallback_tool_calls_from_content(arr, allowed_tool_names=allowed)
    assert rem4 == ""
    assert [c.name for c in calls4] == ["open_url", "ui_act"]

    # 5. Undeclared tool name is REJECTED (never hijacked as a tool call)
    undeclared = '<tool_call>{"name": "rm_rf", "arguments": {}}</tool_call>'
    rem5, calls5 = _extract_fallback_tool_calls_from_content(undeclared, allowed_tool_names=allowed)
    assert calls5 == []
    assert rem5 == undeclared

    # 6. Normal prose / structured non-tool JSON is untouched
    prose = 'Opened the page. JSON response was {"status": "ok"}.'
    rem6, calls6 = _extract_fallback_tool_calls_from_content(prose, allowed_tool_names=allowed)
    assert calls6 == []
    assert rem6 == prose


@pytest.mark.asyncio
async def test_openai_compat_recovers_leaked_tool_call_in_content_end_to_end(
    tmp_path: Path,
) -> None:
    """When Ollama fails to parse a Qwen <tool_call> into message.tool_calls,
    OpenAICompatProvider recovers it cleanly and TaskPlanner completes the goal."""
    turn = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        if turn == 1:
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": (
                                    "<think>Need to open YouTube directly</think>"
                                    '<tool_call>{"name": "open_url", '
                                    '"arguments": {"url": "https://www.youtube.com"}}</tool_call>'
                                ),
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 420, "completion_tokens": 25, "total_tokens": 445},
                }
            )
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Opened YouTube in your browser.",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 460, "completion_tokens": 10, "total_tokens": 470},
            }
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        reasoning_effort="none",
        transport=httpx.MockTransport(_handler),
    )
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    opened: list[str] = []
    registry.register(
        name="open_url",
        description="Open a URL.",
        input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda url="": (
            opened.append(url)
            or {"ok": True, "status": "opened", "url": url, "goal_verified": True}
        ),
    )

    planner = TaskPlanner(registry=registry, provider=provider, max_steps=6)
    res = await planner.run_task("Open YouTube")

    assert res.ok is True
    assert res.goal_verified is True
    assert res.steps_taken == 1
    assert opened == ["https://www.youtube.com"]
    assert "<tool_call>" not in res.summary
    assert res.summary == "Opened YouTube in your browser."


@pytest.mark.asyncio
async def test_openai_compat_does_not_extract_tool_calls_when_tools_empty() -> None:
    """Structured JSON responses (e.g. consolidation with tools=[]) are never hijacked."""
    json_reply = json.dumps({"name": "open_url", "arguments": {"url": "https://example.com"}})
    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        transport=httpx.MockTransport(
            lambda _req: _json_response(
                {"choices": [{"message": {"role": "assistant", "content": json_reply}}]}
            )
        ),
    )
    chunks = [
        c
        async for c in provider.stream_turn(
            messages=[Message(role="user", content="return json")],
            tools=[],
            system_prompt="Return JSON.",
        )
    ]
    assert [c for c in chunks if c.type == "tool_call"] == []
    assert [c.text for c in chunks if c.type == "text_delta"] == [json_reply]


# ---------------------------------------------------------------------------
# 3. Compact schema prose fixes & per-provider schema caching
# ---------------------------------------------------------------------------


def test_shorten_prose_avoids_dangling_parenthetical_and_planner_descriptions_stay_intact() -> None:
    raw_val_desc = (
        "Text value for 'set_value'/'type', or key name for 'press' (e.g. 'Enter', 'Tab')."
    )
    shortened = _shorten_prose(raw_val_desc, max_len=72)
    assert "(e.g." not in shortened
    assert not shortened.endswith("(...")
    assert shortened.endswith("...")

    # Sanitized gui_action and locate_visual_target descriptions fit within compact budget
    gui_defn = ToolDefinition(
        name="gui_action",
        description="Long raw description",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["click_at", "type_text", "press_keys"]},
                "x": {"type": "integer"},
            },
        },
    )
    vis_defn = ToolDefinition(
        name="locate_visual_target",
        description="Very long visual grounding description that used to truncate before click.",
        input_schema={"type": "object", "properties": {"target_description": {"type": "string"}}},
    )
    san_gui = _sanitize_tool_definition_for_planner(gui_defn)
    san_vis = _sanitize_tool_definition_for_planner(vis_defn)
    wire = _to_openai_tools([san_gui, san_vis], compact=True)
    assert "click_at is forbidden" in wire[0]["function"]["description"]
    assert "action='click'" in wire[1]["function"]["description"]


def test_openai_compat_caches_compacted_tools_across_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import clea.providers.openai_compat as oc

    calls = 0
    orig = oc._to_openai_tools

    def _counting_to_openai_tools(
        tools: list[ToolDefinition],
        *,
        compact: bool = False,
    ) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return orig(tools, compact=compact)

    monkeypatch.setattr(oc, "_to_openai_tools", _counting_to_openai_tools)
    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
    )
    tools = [
        ToolDefinition(
            name="open_url",
            description="Open a URL.",
            input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        )
    ]
    p1 = provider._build_payload(
        messages=[Message(role="user", content="step 1")],
        tools=tools,
        system_prompt="sys",
    )
    p2 = provider._build_payload(
        messages=[Message(role="user", content="step 2")],
        tools=tools,
        system_prompt="sys",
    )
    assert calls == 1
    assert p1["tools"] is p2["tools"]


# ---------------------------------------------------------------------------
# 4. TaskPlanner @ref normalization, unknown-tool hint recovery, & usage logs
# ---------------------------------------------------------------------------


def test_normalize_grounded_tool_args_strips_at_prefix_only_for_valid_refs() -> None:
    assert _normalize_grounded_tool_args("ui_act", {"ref": "@b1", "action": "click"}) == {
        "ref": "b1",
        "action": "click",
    }
    assert _normalize_grounded_tool_args("gui_action", {"ref": " @e4 ", "action": "click"}) == {
        "ref": "e4",
        "action": "click",
    }
    batch = _normalize_grounded_tool_args(
        "ui_batch",
        {"steps": [{"op": "ui_act", "ref": "@o2", "action": "click"}]},
    )
    assert batch["steps"][0]["ref"] == "o2"

    # Invalid refs remain untouched so validation rejects them cleanly
    assert _normalize_grounded_tool_args("ui_act", {"ref": "@notaref", "action": "click"}) == {
        "ref": "@notaref",
        "action": "click",
    }


@pytest.mark.asyncio
async def test_task_planner_at_ref_and_unknown_tool_hint_and_usage_logging(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    turn = 0
    seen_tool_feedback: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        body = json.loads(request.content.decode("utf-8"))
        for msg in body["messages"]:
            if msg["role"] == "tool":
                seen_tool_feedback.append(json.loads(msg["content"]))

        if turn == 1:
            # Local model hallucinates an unknown tool name first
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_hallucinated_1",
                                        "type": "function",
                                        "function": {
                                            "name": "browser_click",
                                            "arguments": json.dumps({"ref": "b1"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 18, "total_tokens": 518},
                }
            )
        if turn == 2:
            # Self-corrects to ui_act using @b1 prefix
            return _json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_fixed_2",
                                        "type": "function",
                                        "function": {
                                            "name": "ui_act",
                                            "arguments": json.dumps(
                                                {"ref": "@b1", "action": "click"}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 560, "completion_tokens": 20, "total_tokens": 580},
                }
            )
        return _json_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Clicked button b1.",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 600, "completion_tokens": 8, "total_tokens": 608},
            }
        )

    provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        reasoning_effort="none",
        transport=httpx.MockTransport(_handler),
    )
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    acted_refs: list[str] = []
    registry.register(
        name="ui_act",
        description="Act on a grounded ref.",
        input_schema={
            "type": "object",
            "properties": {"ref": {"type": "string"}, "action": {"type": "string"}},
            "required": ["ref", "action"],
        },
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        handler=lambda ref="", action="click": (
            acted_refs.append(ref)
            or {
                "ok": True,
                "ref": ref,
                "action": action,
                "view_changed": True,
                "goal_verified": True,
            }
        ),
    )

    planner = TaskPlanner(registry=registry, provider=provider, max_steps=6)
    with caplog.at_level(logging.INFO, logger="clea.core.task_planner"):
        res = await planner.run_task("Click button b1")

    assert res.ok is True
    assert res.goal_verified is True
    assert acted_refs == ["b1"]
    assert any("ui_act" in str(fb.get("hint") or "") for fb in seen_tool_feedback)
    usage_logs = [rec.message for rec in caplog.records if "task_planner_call" in rec.message]
    assert len(usage_logs) == 3
    assert any("input_tokens=500" in msg and "output_tokens=18" in msg for msg in usage_logs)


def test_compact_tool_routing_does_not_attach_file_tools_for_web_urls(
    tmp_path: Path,
) -> None:
    """Web URLs like https://www.youtube.com must not falsely trigger file/git tools."""
    from clea.tools import (
        ClipboardService,
        TimerManager,
        register_builtin_tools,
        register_clipboard_tools,
        register_file_tools,
        register_system_control_tools,
        register_timer_tools,
        register_windows_os_tools,
    )

    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    register_builtin_tools(registry)
    register_file_tools(registry)
    register_timer_tools(registry, TimerManager(storage_path=tmp_path / "timers.json"))
    register_system_control_tools(registry)
    register_clipboard_tools(registry, ClipboardService())
    register_windows_os_tools(registry)

    local_provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
    )
    planner = TaskPlanner(registry=registry, provider=local_provider)

    url_tools = {t.name for t in planner.build_tool_definitions("Open https://www.youtube.com")}
    assert "search_files" not in url_tools
    assert "manage_file" not in url_tools
    assert "inspect_git_workspace" not in url_tools

    domain_tools = {t.name for t in planner.build_tool_definitions("Go to github.com")}
    assert "search_files" not in domain_tools

    # Real local paths and file extensions still trigger the file tool group
    local_file_tools = {
        t.name for t in planner.build_tool_definitions("Open C:\\Users\\user\\notes.txt")
    }
    assert "search_files" in local_file_tools
    assert "manage_file" in local_file_tools

    ext_tools = {t.name for t in planner.build_tool_definitions("Open README.md")}
    assert "search_files" in ext_tools


def test_tool_call_model_roundtrip_smoke() -> None:
    tc = ToolCall(id="c1", name="open_url", arguments={"url": "https://example.com"})
    assert tc.name == "open_url"


def test_local_planner_slims_and_gates_ui_batch_and_gui_action(tmp_path: Path) -> None:
    """Compact local routing gates ui_batch to multi-step goals and slims overlapping schemas."""
    from clea.tools import (
        ClipboardService,
        TimerManager,
        register_builtin_tools,
        register_clipboard_tools,
        register_file_tools,
        register_system_control_tools,
        register_timer_tools,
        register_windows_os_tools,
    )

    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    register_builtin_tools(registry)
    register_file_tools(registry)
    register_timer_tools(registry, TimerManager(storage_path=tmp_path / "timers.json"))
    register_system_control_tools(registry)
    register_clipboard_tools(registry, ClipboardService())
    register_windows_os_tools(registry)

    local_provider = OpenAICompatProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
    )
    planner = TaskPlanner(registry=registry, provider=local_provider)

    # Single-step goals omit ui_batch entirely
    url_tools = planner.build_tool_definitions("Open https://www.youtube.com")
    url_names = {t.name for t in url_tools}
    assert "ui_batch" not in url_names
    assert "gui_action" in url_names

    # Multi-step goals include slimmed ui_batch
    batch_tools = planner.build_tool_definitions("Focus Notepad, then type hello and press enter")
    batch_by_name = {t.name: t for t in batch_tools}
    assert "ui_batch" in batch_by_name

    wire_batch = _to_openai_tools([batch_by_name["ui_batch"]], compact=True)[0]
    wire_gui = _to_openai_tools([batch_by_name["gui_action"]], compact=True)[0]

    # Slimmed local schemas are substantially smaller than unslimmed (~1340c each)
    assert len(json.dumps(wire_batch, separators=(",", ":"))) < 700
    assert len(json.dumps(wire_gui, separators=(",", ":"))) < 700

    # Overlapping gui_action actions/params dropped in local schema, canonical registry untouched
    gui_enum = wire_gui["function"]["parameters"]["properties"]["action"]["enum"]
    assert "click" not in gui_enum
    assert "type" not in gui_enum
    assert "press" not in gui_enum
    assert "type_text" in gui_enum
    assert "press_keys" in gui_enum
    assert "click_at is forbidden" in wire_gui["function"]["description"]

    canonical_gui = registry.get("gui_action").input_schema["properties"]["action"]["enum"]
    assert "click_at" in canonical_gui
    assert "click" in canonical_gui
    canonical_batch = registry.get("ui_batch").input_schema["properties"]["steps"]["items"][
        "properties"
    ]
    assert "gui_action" in canonical_batch
    assert "x" in canonical_batch
