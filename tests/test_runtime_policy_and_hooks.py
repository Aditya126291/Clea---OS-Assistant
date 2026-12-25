"""Deterministic unit tests for RuntimePolicyEngine, HookPipeline, ModelRouter,
dynamic tool filtering, env rollback, and local-first AgentLoop dispatch.

Zero live Ollama/Gemini network calls, zero real desktop hooks, zero %LOCALAPPDATA%\\clea writes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from clea.config import load_routing_config
from clea.core.agent import AgentLoop
from clea.core.hooks import (
    ArgValidationHook,
    EscalationHintHook,
    GroundingEnforcementHook,
    HonestOutcomeGateHook,
    HookContext,
    HookPipeline,
    InterruptStopHook,
    RuntimePolicyApprovalHook,
    SnapshotSupersedeHook,
)
from clea.core.policy import (
    InteractionMode,
    RuntimePermissionMode,
    RuntimePolicyEngine,
    ToolPolicyMetadata,
    is_path_within_workspace,
    is_protected_path,
)
from clea.core.protocol import TaskRunResult
from clea.core.router import (
    LOCAL_CONTEXT_WINDOW_TOKENS,
    LOCAL_PROMPT_CEILING_TOKENS,
    CloudBudgetTracker,
    ModelRouter,
    is_desktop_operator_goal,
)
from clea.core.sessions import Session
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk, TokenUsage
from clea.providers.openai_compat import OpenAICompatProvider
from clea.tools import (
    ClipboardService,
    TimerManager,
    register_builtin_tools,
    register_clipboard_tools,
    register_file_tools,
    register_memory_tools,
    register_system_control_tools,
    register_timer_tools,
    register_vision_tools,
    register_windows_os_tools,
)
from clea.tools.registry import AuditLogger, RiskLevel, ToolDefinition, ToolRegistry


class _StubProvider(LLMProvider):
    provider_name = "gemini"

    def __init__(self, reply: str = "Cloud reply.", *, input_tokens: int = 100) -> None:
        self.reply = reply
        self.input_tokens = input_tokens
        self.calls: list[list[str]] = []

    @property
    def model_name(self) -> str:
        return "gemini-mock"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        self.calls.append([t.name for t in tools])
        yield StreamChunk(type="text_delta", text=self.reply)
        yield StreamChunk(
            type="done",
            usage=TokenUsage(input_tokens=self.input_tokens, output_tokens=10),
        )


class _StubLocalPlanner:
    def __init__(self, result: TaskRunResult) -> None:
        self._provider = OpenAICompatProvider(
            base_url="http://127.0.0.1:11434/v1",
            model="qwen3.5:4b",
        )
        self._result = result
        self.goals: list[str] = []

    async def run_task(self, goal: str, **_kwargs: Any) -> TaskRunResult:
        self.goals.append(goal)
        return self._result


# ---------------------------------------------------------------------------
# 1. All registered tools carry valid declarative ToolPolicyMetadata
# ---------------------------------------------------------------------------


def test_all_registered_tools_have_policy_metadata_and_compact_descriptions(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    register_builtin_tools(registry)
    register_memory_tools(registry, memory)
    register_file_tools(registry)
    register_timer_tools(registry, TimerManager(storage_path=tmp_path / "timers.json"))
    register_system_control_tools(registry)
    register_clipboard_tools(registry, ClipboardService())
    register_windows_os_tools(registry)
    register_vision_tools(registry)

    defs = registry.list_definitions()
    assert len(defs) >= 28
    for defn in defs:
        assert defn.policy is not None, f"Missing ToolPolicyMetadata on {defn.name}"
        assert defn.policy.compact_description is not None
        assert len(defn.policy.compact_description) <= 150
        # MCP schema output stays strictly backward-compatible
        mcp = defn.to_mcp_tool()
        assert set(mcp.keys()) == {"name", "description", "inputSchema"}


# ---------------------------------------------------------------------------
# 2. 4-tier RuntimePermissionMode, plan vs execute, workspace containment
# ---------------------------------------------------------------------------


def test_four_tier_permission_modes_and_plan_vs_execute(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "clea_data"
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    monkeypatch.setenv("CLEA_DATA_DIR", str(data_dir))

    engine = RuntimePolicyEngine()

    ro_tool = ToolDefinition(
        name="read_doc",
        description="Read doc",
        risk_level=RiskLevel.READ_ONLY,
        policy=ToolPolicyMetadata(category="file", effect="read_only", parallel_safe=True),
    )
    ws_tool = ToolDefinition(
        name="manage_file",
        description="Manage file",
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(
            category="file", effect="workspace_write", dynamic_effect_fn="manage_file"
        ),
    )
    os_tool = ToolDefinition(
        name="open_url",
        description="Open URL",
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(category="browser", effect="os_mutate"),
    )
    destructive_tool = ToolDefinition(
        name="forget",
        description="Forget fact",
        risk_level=RiskLevel.DESTRUCTIVE,
        policy=ToolPolicyMetadata(category="memory", effect="destructive"),
    )

    inside_file = str(workspace / "notes.txt")
    outside_file = str(outside / "notes.txt")
    traversal_file = str(workspace / ".." / "outside" / "notes.txt")
    env_file = str(workspace / ".env")
    data_file = str(data_dir / "memory.db")

    # InteractionMode.PLAN blocks all mutations with structured proposed_plan_entry
    d_plan_ro = engine.evaluate(ro_tool, {}, interaction_mode=InteractionMode.PLAN)
    assert d_plan_ro.allowed is True
    assert d_plan_ro.requires_approval is False

    d_plan_mut = engine.evaluate(
        ws_tool,
        {"action": "move", "source": inside_file},
        interaction_mode=InteractionMode.PLAN,
        permission_mode=RuntimePermissionMode.FULL_ACCESS,
        workspace_root=workspace,
    )
    assert d_plan_mut.allowed is False
    assert d_plan_mut.blocked_by_plan_mode is True
    assert d_plan_mut.proposed_plan_entry is not None
    assert d_plan_mut.proposed_plan_entry["tool"] == "manage_file"

    # Tier 1: supervised requires approval for every mutation
    assert (
        engine.evaluate(
            ro_tool, {}, permission_mode=RuntimePermissionMode.SUPERVISED
        ).requires_approval
        is False
    )
    assert (
        engine.evaluate(
            ws_tool,
            {"action": "move", "source": inside_file},
            permission_mode=RuntimePermissionMode.SUPERVISED,
            workspace_root=workspace,
        ).requires_approval
        is True
    )
    assert (
        engine.evaluate(
            os_tool, {}, permission_mode=RuntimePermissionMode.SUPERVISED
        ).requires_approval
        is True
    )
    assert (
        engine.evaluate(
            destructive_tool, {}, permission_mode=RuntimePermissionMode.SUPERVISED
        ).requires_approval
        is True
    )

    # Tier 2: auto_workspace_edits auto-approves strictly inside workspace_root only
    d_ws_in = engine.evaluate(
        ws_tool,
        {"action": "move", "source": inside_file},
        permission_mode=RuntimePermissionMode.AUTO_WORKSPACE_EDITS,
        workspace_root=workspace,
    )
    assert d_ws_in.allowed is True
    assert d_ws_in.requires_approval is False
    assert d_ws_in.inside_workspace is True

    d_ws_out = engine.evaluate(
        ws_tool,
        {"action": "move", "source": outside_file},
        permission_mode=RuntimePermissionMode.AUTO_WORKSPACE_EDITS,
        workspace_root=workspace,
    )
    assert d_ws_out.requires_approval is True
    assert d_ws_out.inside_workspace is False

    d_ws_trav = engine.evaluate(
        ws_tool,
        {"action": "move", "source": traversal_file},
        permission_mode=RuntimePermissionMode.AUTO_WORKSPACE_EDITS,
        workspace_root=workspace,
    )
    assert d_ws_trav.requires_approval is True
    assert d_ws_trav.inside_workspace is False

    assert (
        engine.evaluate(
            os_tool,
            {},
            permission_mode=RuntimePermissionMode.AUTO_WORKSPACE_EDITS,
            workspace_root=workspace,
        ).requires_approval
        is True
    )

    # Tier 3: auto_safe auto-approves reversible workspace/OS mutations, never destructive
    assert (
        engine.evaluate(
            os_tool, {}, permission_mode=RuntimePermissionMode.AUTO_SAFE
        ).requires_approval
        is False
    )
    assert (
        engine.evaluate(
            destructive_tool,
            {},
            permission_mode=RuntimePermissionMode.AUTO_SAFE,
        ).requires_approval
        is True
    )
    assert (
        engine.evaluate(
            destructive_tool,
            {},
            permission_mode=RuntimePermissionMode.AUTO_SAFE,
            destructive_confirmed=True,
        ).requires_approval
        is False
    )

    # Tier 4: full_access auto-approves destructive, BUT NEVER bypasses protected paths
    assert (
        engine.evaluate(
            destructive_tool, {}, permission_mode=RuntimePermissionMode.FULL_ACCESS
        ).requires_approval
        is False
    )
    d_env = engine.evaluate(
        ws_tool,
        {"action": "move", "source": env_file},
        permission_mode=RuntimePermissionMode.FULL_ACCESS,
        workspace_root=workspace,
    )
    assert d_env.allowed is False
    assert d_env.hard_blocked is True

    d_data = engine.evaluate(
        ws_tool,
        {"action": "move", "source": data_file},
        permission_mode=RuntimePermissionMode.FULL_ACCESS,
        workspace_root=workspace,
    )
    assert d_data.allowed is False
    assert d_data.hard_blocked is True

    # Dynamic effect resolution flips read-only subactions cleanly
    assert engine.effective_effect(ws_tool, {"action": "read"}) == "read_only"
    assert engine.effective_effect(ws_tool, {"action": "move"}) == "workspace_write"
    assert is_path_within_workspace(inside_file, workspace) is True
    assert is_path_within_workspace(traversal_file, workspace) is False
    assert is_protected_path(env_file) is True
    assert is_protected_path(workspace / ".env.example") is False


# ---------------------------------------------------------------------------
# 3. HookPipeline ordering, short-circuiting & built-in guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hook_pipeline_ordering_short_circuit_and_builtin_guards() -> None:
    order: list[str] = []

    def _h1(ctx: HookContext) -> None:
        order.append("h1")

    def _h2_block(ctx: HookContext) -> None:
        order.append("h2_block")
        ctx.block({"ok": False, "error": "stopped"})

    def _h3_never(ctx: HookContext) -> None:
        order.append("h3_never")

    pipe = HookPipeline()
    pipe.add("before_tool_call", _h1)
    pipe.add("before_tool_call", _h2_block)
    pipe.add("before_tool_call", _h3_never)

    ctx = await pipe.run_before_tool_call(HookContext(stage="before_tool_call", tool_name="x"))
    assert order == ["h1", "h2_block"]
    assert ctx.short_circuit is True
    assert ctx.blocked_payload == {"ok": False, "error": "stopped"}

    # Built-in before_tool_call chain
    guard_pipe = HookPipeline()
    guard_pipe.add("before_tool_call", ArgValidationHook())
    guard_pipe.add("before_tool_call", GroundingEnforcementHook(enforce_grounded_refs=True))
    guard_pipe.add("before_tool_call", RuntimePolicyApprovalHook(RuntimePolicyEngine()))

    bad_json = await guard_pipe.run_before_tool_call(
        HookContext(
            stage="before_tool_call",
            tool_name="ui_act",
            arguments={"_argument_parse_error": "bad json"},
        )
    )
    assert bad_json.blocked_payload is not None
    assert bad_json.blocked_payload["error"] == "malformed_tool_call_arguments"

    raw_click = await guard_pipe.run_before_tool_call(
        HookContext(
            stage="before_tool_call",
            tool_name="gui_action",
            arguments={"action": "click_at", "x": 100, "y": 200},
        )
    )
    assert raw_click.blocked_payload is not None
    assert raw_click.blocked_payload["error"] == "ungrounded_coordinate_click_forbidden"

    norm_ctx = await guard_pipe.run_before_tool_call(
        HookContext(
            stage="before_tool_call",
            tool_name="ui_act",
            arguments={"ref": "@b3", "action": "click"},
        )
    )
    assert norm_ctx.blocked_payload is None
    assert norm_ctx.arguments["ref"] == "b3"

    # Built-in after_tool_call & on_run_complete & on_compaction
    post_pipe = HookPipeline()
    post_pipe.add("after_tool_call", EscalationHintHook())
    post_pipe.add("after_tool_call", InterruptStopHook())
    post_pipe.add("on_compaction", SnapshotSupersedeHook())
    post_pipe.add("on_run_complete", HonestOutcomeGateHook())

    esc_ctx = await post_pipe.run_after_tool_call(
        HookContext(
            stage="after_tool_call",
            tool_name="ui_act",
            arguments={"ref": "b1", "action": "click"},
            raw_result={"ok": True, "name": "Submit", "view_changed": False},
        )
    )
    assert esc_ctx.result_mutated is True
    assert esc_ctx.raw_result["escalation_required"] == "locate_visual_target"

    stale_ctx = await post_pipe.run_after_tool_call(
        HookContext(
            stage="after_tool_call",
            tool_name="ui_act",
            arguments={"ref": "b1", "action": "click"},
            raw_result={"ok": False, "stale_ref": True},
        )
    )
    assert "recovery_hint" in stale_ctx.raw_result

    int_ctx = await post_pipe.run_after_tool_call(
        HookContext(
            stage="after_tool_call",
            tool_name="gui_action",
            raw_result={"ok": False, "status": "aborted_precondition", "reason": "focus_lost"},
        )
    )
    assert int_ctx.abort is True
    assert int_ctx.abort_reason == "focus_lost"

    msgs = [
        Message(
            role="tool",
            tool_name="ui_snapshot",
            tool_call_id="c1",
            content='{"ok":true,"elements":[{"ref":"b1","name":"Old"}]}',
        ),
        Message(
            role="tool",
            tool_name="ui_snapshot",
            tool_call_id="c2",
            content='{"ok":true,"elements":[{"ref":"b2","name":"New"}]}',
        ),
    ]
    await post_pipe.run_on_compaction(
        HookContext(stage="on_compaction", messages=msgs, compact_context=True)
    )
    assert '"superseded":true' in msgs[0].content
    assert "New" in msgs[1].content

    honest_ctx = await post_pipe.run_on_run_complete(
        HookContext(
            stage="on_run_complete",
            goal_verified=False,
            summary="Done! Everything worked.",
        )
    )
    assert "Could not verify" in honest_ctx.summary


# ---------------------------------------------------------------------------
# 4. ModelRouter 12,288 ceiling, escalation triggers, local_only & budgets
# ---------------------------------------------------------------------------


def test_model_router_ceiling_escalation_and_cloud_budget_caps() -> None:
    assert LOCAL_PROMPT_CEILING_TOKENS == 12_288
    assert LOCAL_CONTEXT_WINDOW_TOKENS == 16_384

    now = [datetime(2026, 5, 1, 10, 0, tzinfo=UTC)]
    tracker = CloudBudgetTracker(
        max_input_tokens_per_run=5_000,
        daily_token_budget=8_000,
        soft_warn_ratio=0.8,
        clock=lambda: now[0],
    )
    router = ModelRouter(routing_mode="local_first", budget_tracker=tracker)

    # Under ceiling -> local
    d_local = router.decide(run_id="r1", estimated_prompt_tokens=12_288)
    assert d_local.route == "local"
    assert d_local.provider_kind == "openai_compat"
    assert d_local.escalation_trigger is None

    # Exceeding 12,288 -> deterministic escalation to Gemini
    d_over = router.decide(run_id="r1", estimated_prompt_tokens=12_289)
    assert d_over.route == "cloud"
    assert d_over.escalation_trigger == "context_overflow"

    # Other deterministic escalation triggers
    assert router.decide(run_id="r1", has_image=True).escalation_trigger == "vision_image"
    assert (
        router.decide(run_id="r1", uses_vision_tool=True).escalation_trigger
        == "vision_grounding_tool"
    )
    assert router.decide(run_id="r1", consecutive_noops=2).escalation_trigger == "local_noops"
    assert (
        router.decide(run_id="r1", consecutive_malformed_args=2).escalation_trigger
        == "local_malformed_args"
    )
    assert (
        router.decide(run_id="r1", length_finish_count=2).escalation_trigger == "local_length_limit"
    )
    assert (
        router.decide(run_id="r1", local_unavailable=True).escalation_trigger == "local_unavailable"
    )
    assert router.decide(run_id="r1", force_cloud=True).escalation_trigger == "user_override"

    # Soft warning (80% of 5,000 = 4,000) and hard cap
    router.record_cloud_usage("r1", input_tokens=4_100, output_tokens=200)
    d_warn = router.decide(run_id="r1", has_image=True, estimated_prompt_tokens=500)
    assert d_warn.cloud_budget_allowed is True
    assert d_warn.cloud_budget_warning is True

    d_run_cap = router.decide(run_id="r1", has_image=True, estimated_prompt_tokens=1_000)
    assert d_run_cap.cloud_budget_allowed is False
    assert d_run_cap.blocked_reason is not None and "Per-run" in d_run_cap.blocked_reason

    # Daily cap blocks a brand new run too, then resets next UTC day
    router.record_cloud_usage("r2", input_tokens=3_600, output_tokens=100)
    d_daily_cap = router.decide(run_id="r3", has_image=True, estimated_prompt_tokens=100)
    assert d_daily_cap.cloud_budget_allowed is False
    assert d_daily_cap.blocked_reason is not None and "Daily" in d_daily_cap.blocked_reason

    now[0] = now[0] + timedelta(days=1)
    d_next_day = router.decide(run_id="r3", has_image=True, estimated_prompt_tokens=100)
    assert d_next_day.cloud_budget_allowed is True

    # local_only mode fails closed instead of escalating
    local_only = ModelRouter(routing_mode="local_only")
    d_blocked = local_only.decide(run_id="r1", has_image=True)
    assert d_blocked.route == "local"
    assert d_blocked.cloud_budget_allowed is False
    assert d_blocked.blocked_reason is not None

    # Desktop operator classifier
    assert is_desktop_operator_goal("Open https://www.youtube.com") is True
    assert is_desktop_operator_goal("Mute the system volume") is True
    assert is_desktop_operator_goal("Set a timer for 5 minutes") is True
    assert is_desktop_operator_goal("Open YouTube", has_image=True) is False
    assert is_desktop_operator_goal("Explain how Python decorators work") is False


# ---------------------------------------------------------------------------
# 5. Env rollback, dynamic tool filtering, & AgentLoop local-first dispatch
# ---------------------------------------------------------------------------


def test_config_env_rollback_and_dynamic_tool_filtering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLEA_ROUTING_MODE", raising=False)
    monkeypatch.delenv("CLEA_CHAT_DYNAMIC_TOOLS", raising=False)
    cfg_default = load_routing_config()
    assert cfg_default.routing_mode == "local_first"
    assert cfg_default.chat_dynamic_tools is True

    # Instant rollback flags
    monkeypatch.setenv("CLEA_ROUTING_MODE", "cloud")
    monkeypatch.setenv("CLEA_CHAT_DYNAMIC_TOOLS", "0")
    monkeypatch.setenv("CLEA_CLOUD_MAX_INPUT_TOKENS_PER_RUN", "25000")
    monkeypatch.setenv("CLEA_CLOUD_DAILY_TOKEN_BUDGET", "50000")
    cfg_roll = load_routing_config()
    assert cfg_roll.routing_mode == "cloud"
    assert cfg_roll.chat_dynamic_tools is False
    assert cfg_roll.cloud_max_input_tokens_per_run == 25000
    assert cfg_roll.cloud_daily_token_budget == 50000

    # Dynamic tool filtering reduces 30-tool registry dramatically
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    register_builtin_tools(registry)
    register_memory_tools(registry, memory)
    register_file_tools(registry)
    register_timer_tools(registry, TimerManager(storage_path=tmp_path / "timers.json"))
    register_system_control_tools(registry)
    register_clipboard_tools(registry, ClipboardService())
    register_windows_os_tools(registry)
    register_vision_tools(registry)

    agent = AgentLoop(
        provider=_StubProvider(),
        registry=registry,
        memory=memory,
    )
    session = Session(id="sess_dyn")

    # Rollback (CLEA_CHAT_DYNAMIC_TOOLS=0) exposes full registry
    all_names = {t.name for t in agent.select_tools_for_turn("Hello", session=session)}
    assert len(all_names) == len(registry.list_definitions())

    # Dynamic enabled trims pure Q&A and scopes optional groups
    monkeypatch.setenv("CLEA_CHAT_DYNAMIC_TOOLS", "1")
    qa_names = {
        t.name
        for t in agent.select_tools_for_turn("What is the capital of France?", session=session)
    }
    assert len(qa_names) <= 4
    assert "manage_file" not in qa_names
    assert "ui_batch" not in qa_names

    url_names = {
        t.name for t in agent.select_tools_for_turn("Open https://www.youtube.com", session=session)
    }
    assert "open_url" in url_names
    assert "search_files" not in url_names
    assert "set_timer" not in url_names

    timer_names = {
        t.name for t in agent.select_tools_for_turn("Set a timer for 5 minutes", session=session)
    }
    assert "set_timer" in timer_names
    assert "search_files" not in timer_names


@pytest.mark.asyncio
async def test_agent_loop_local_first_dispatch_and_escalation(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    provider = _StubProvider(reply="Escalated to cloud.")
    planner = _StubLocalPlanner(
        TaskRunResult(
            ok=True,
            task_id="t1",
            status="succeeded",
            goal_verified=True,
            summary="Muted system volume locally.",
            steps_taken=1,
        )
    )
    agent = AgentLoop(
        provider=provider,
        registry=registry,
        memory=memory,
        router=ModelRouter(routing_mode="local_first"),
        task_planner=planner,
    )
    session = Session(id="sess_local")

    reply = await agent.run_turn(session=session, user_text="Mute the system volume")
    assert reply == "Muted system volume locally."
    assert planner.goals == ["Mute the system volume"]
    assert provider.calls == []

    # Escalate to cloud on planner_llm_error (e.g. Ollama unavailable)
    failing_planner = _StubLocalPlanner(
        TaskRunResult(
            ok=False,
            task_id="t2",
            status="failed",
            goal_verified=False,
            summary="Ollama connection refused",
            abort_reason="planner_llm_error",
        )
    )
    agent.task_planner = failing_planner
    reply_esc = await agent.run_turn(session=session, user_text="Open https://example.com")
    assert reply_esc == "Escalated to cloud."
    assert len(provider.calls) == 1

    # local_only mode fails closed on vision image without calling Gemini
    local_only_agent = AgentLoop(
        provider=provider,
        registry=registry,
        memory=memory,
        router=ModelRouter(routing_mode="local_only"),
        task_planner=planner,
    )
    calls_before = len(provider.calls)
    blocked = await local_only_agent.run_turn(
        session=Session(id="sess_only"),
        user_text="Describe this image",
        image_bytes=b"fake-png",
        image_mime_type="image/png",
    )
    assert "local_only" in blocked
    assert len(provider.calls) == calls_before

    # Explicit cloud mode bypasses local planner completely
    cloud_agent = AgentLoop(
        provider=provider,
        registry=registry,
        memory=memory,
        router=ModelRouter(routing_mode="cloud"),
        task_planner=planner,
    )
    planner.goals.clear()
    await cloud_agent.run_turn(
        session=Session(id="sess_cloud"),
        user_text="Mute the system volume",
    )
    assert planner.goals == []
    assert len(provider.calls) == calls_before + 1


# ---------------------------------------------------------------------------
# 6. Security & lifecycle regression tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sanitized_audit_hook_redacts_sensitive_tool_arguments(tmp_path: Path) -> None:
    from clea.core.hooks import SanitizedAuditHook

    log_path = tmp_path / "audit.jsonl"
    hook = SanitizedAuditHook(AuditLogger(log_path=log_path))
    await hook_invoke(
        hook,
        HookContext(
            stage="after_tool_call",
            run_id="r_sec",
            tool_name="ui_act",
            arguments={"ref": "b1", "action": "set_value", "value": "top-secret-password-123"},
        ),
    )
    await hook_invoke(
        hook,
        HookContext(
            stage="after_tool_call",
            run_id="r_sec",
            tool_name="gui_action",
            arguments={"action": "type_text", "text": "hunter2-secret-input"},
        ),
    )
    content = log_path.read_text(encoding="utf-8")
    assert "top-secret-password-123" not in content
    assert "hunter2-secret-input" not in content
    assert "[REDACTED]" in content


async def hook_invoke(hook: Any, ctx: HookContext) -> None:
    import inspect

    res = hook(ctx)
    if inspect.isawaitable(res):
        await res


def test_policy_blocks_file_uri_bypass_and_honest_outcome_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "clea_data"
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    data_dir.mkdir()
    workspace.mkdir()
    outside.mkdir()
    monkeypatch.setenv("CLEA_DATA_DIR", str(data_dir))

    engine = RuntimePolicyEngine()
    ws_tool = ToolDefinition(
        name="manage_file",
        description="Manage file",
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(
            category="file", effect="workspace_write", dynamic_effect_fn="manage_file"
        ),
    )
    url_tool = ToolDefinition(
        name="open_url",
        description="Open URL",
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(category="browser", effect="os_mutate"),
    )

    env_uri = (workspace / ".env").resolve().as_uri()
    data_uri = (data_dir / "memory.db").resolve().as_uri()
    outside_uri = (outside / "notes.txt").resolve().as_uri()

    # Protected paths via file:// URI MUST be hard-blocked even in full_access
    d_env = engine.evaluate(
        ws_tool,
        {"action": "move", "source": env_uri},
        permission_mode=RuntimePermissionMode.FULL_ACCESS,
        workspace_root=workspace,
    )
    assert d_env.allowed is False
    assert d_env.hard_blocked is True

    d_data = engine.evaluate(
        url_tool,
        {"url": data_uri},
        permission_mode=RuntimePermissionMode.FULL_ACCESS,
        workspace_root=workspace,
    )
    assert d_data.allowed is False
    assert d_data.hard_blocked is True

    # Outside-workspace file:// URI MUST NOT auto-approve in auto_workspace_edits
    d_out = engine.evaluate(
        ws_tool,
        {"action": "move", "source": outside_uri},
        permission_mode=RuntimePermissionMode.AUTO_WORKSPACE_EDITS,
        workspace_root=workspace,
    )
    assert d_out.requires_approval is True
    assert d_out.inside_workspace is False

    # HonestOutcomeGateHook catches unverified phrasing variants cleanly
    gate = HonestOutcomeGateHook()
    for claim in (
        "Done — opened Settings.",
        "Completed opening YouTube.",
        "All set, it worked.",
        "Successfully clicked the button.",
    ):
        ctx = HookContext(stage="on_run_complete", goal_verified=False, summary=claim)
        gate(ctx)
        assert "Could not verify" in ctx.summary

    for honest in (
        "Could not verify the click.",
        "Completed 0 of 2 steps.",
    ):
        ctx = HookContext(stage="on_run_complete", goal_verified=False, summary=honest)
        gate(ctx)
        assert ctx.summary == honest

    # Nested aborted_at_step / verification interrupt detection
    int_hook = InterruptStopHook()
    nested_ctx = HookContext(
        stage="after_tool_call",
        tool_name="ui_batch",
        raw_result={"ok": False, "aborted_at_step": {"user_interrupted": True}},
    )
    int_hook(nested_ctx)
    assert nested_ctx.abort is True
    assert nested_ctx.abort_reason == "user_interrupted"


@pytest.mark.asyncio
async def test_agent_loop_enforces_cloud_budget_on_non_operator_chat_turn(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(base_dir=tmp_path / "mem")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    provider = _StubProvider(reply="Should not be called.", input_tokens=500)
    tracker = CloudBudgetTracker(max_input_tokens_per_run=50, daily_token_budget=100)
    agent = AgentLoop(
        provider=provider,
        registry=registry,
        memory=memory,
        router=ModelRouter(routing_mode="local_first", budget_tracker=tracker),
    )

    reply = await agent.run_turn(
        session=Session(id="sess_cap"),
        user_text="Explain how Python decorators work",
    )
    assert "cap exceeded" in reply.lower() or "budget exceeded" in reply.lower()
    assert provider.calls == []


@pytest.mark.asyncio
async def test_task_planner_runs_after_tool_call_on_non_noop_and_aborts_on_interrupt(
    tmp_path: Path,
) -> None:
    from clea.core.task_planner import TaskPlanner
    from clea.providers.base import ToolCall

    class _SequenceProvider(LLMProvider):
        provider_name = "openai_compat"

        def __init__(self, turns: list[list[StreamChunk]]) -> None:
            self._turns = turns
            self._idx = 0

        @property
        def model_name(self) -> str:
            return "qwen3.5:4b"

        async def stream_turn(
            self,
            *,
            messages: list[Message],
            tools: list[ToolDefinition],
            system_prompt: str,
            response_format: dict[str, Any] | None = None,
        ) -> AsyncIterator[StreamChunk]:
            chunks = self._turns[self._idx] if self._idx < len(self._turns) else []
            self._idx += 1
            for ch in chunks:
                yield ch

    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    registry.register(
        name="open_url",
        description="Open URL",
        input_schema={
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(category="browser", capability_group="core", effect="os_mutate"),
        handler=lambda url: {"ok": True, "url": url, "goal_verified": True},
    )
    seen_tools: list[str] = []
    pipe = HookPipeline()
    pipe.add("after_tool_call", lambda ctx: seen_tools.append(ctx.tool_name))
    pipe.add("after_tool_call", InterruptStopHook())

    planner = TaskPlanner(
        registry=registry,
        provider=_SequenceProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="c1",
                            name="open_url",
                            arguments={"url": "https://example.com"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
                [
                    StreamChunk(type="text_delta", text="Opened example.com."),
                    StreamChunk(type="done"),
                ],
            ]
        ),
        hook_pipeline=pipe,
    )
    res = await planner.run_task("Open https://example.com")
    assert res.ok is True
    assert seen_tools == ["open_url"]

    # InterruptStopHook halts immediately on user_interrupted without issuing a second LLM hop
    int_registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit_int.jsonl"))
    int_registry.register(
        name="open_url",
        description="Open URL",
        input_schema={
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
        risk_level=RiskLevel.REVERSIBLE,
        policy=ToolPolicyMetadata(category="browser", capability_group="core", effect="os_mutate"),
        handler=lambda url: {"ok": True, "user_interrupted": True},
    )
    int_planner = TaskPlanner(
        registry=int_registry,
        provider=_SequenceProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="c1",
                            name="open_url",
                            arguments={"url": "https://example.com"},
                        ),
                    ),
                    StreamChunk(type="done"),
                ],
            ]
        ),
    )
    res_int = await int_planner.run_task("Open https://example.com")
    assert res_int.ok is False
    assert res_int.goal_verified is False
    assert res_int.abort_reason == "user_interrupted"


def test_desktop_operator_goal_regex_boundaries() -> None:
    """Prevent regex precedence false positives and match natural timer/dark-mode phrasing."""
    # Must NOT hijack coding/prose prompts starting with raise/lower/increase/dark mode
    assert is_desktop_operator_goal("Raise a ValueError here") is False
    assert is_desktop_operator_goal("Increase unit test coverage") is False
    assert is_desktop_operator_goal("Lower the threshold in config") is False
    assert is_desktop_operator_goal("Dark mode looks ugly to me") is False

    # Must match real desktop/timer/theme commands
    assert is_desktop_operator_goal("Raise the volume") is True
    assert is_desktop_operator_goal("Lower the volume") is True
    assert is_desktop_operator_goal("Increase brightness") is True
    assert is_desktop_operator_goal("Decrease the brightness") is True
    assert is_desktop_operator_goal("Turn the volume up") is True
    assert is_desktop_operator_goal("Set a 5 minute timer") is True
    assert is_desktop_operator_goal("Set a 10m timer") is True
    assert is_desktop_operator_goal("Set a timer for 5 minutes") is True
    assert is_desktop_operator_goal("Set a reminder for 3pm") is True
    assert is_desktop_operator_goal("Turn on dark mode") is True
    assert is_desktop_operator_goal("Switch theme to light") is True


@pytest.mark.asyncio
async def test_agent_loop_default_pipeline_enforces_plan_mode_and_protected_paths(
    tmp_path: Path,
) -> None:
    """AgentLoop's default HookPipeline must enforce RuntimePolicyEngine (plan mode + .env)."""
    from clea.providers.base import ToolCall

    executed: list[tuple[str, str, str]] = []
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit_pol.jsonl"))

    async def _mutate(source: str, destination: str) -> dict[str, Any]:
        executed.append(("manage_file", source, destination))
        return {"ok": True, "goal_verified": True}

    registry.register(
        name="manage_file",
        description="Move file",
        input_schema={
            "type": "object",
            "properties": {"source": {"type": "string"}, "destination": {"type": "string"}},
            "required": ["source", "destination"],
        },
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        policy=ToolPolicyMetadata(
            category="file", capability_group="file", effect="workspace_write"
        ),
        handler=_mutate,
    )

    class _Seq(LLMProvider):
        provider_name = "fake"

        def __init__(self, turns: list[list[StreamChunk]]) -> None:
            self._turns = list(turns)

        @property
        def model_name(self) -> str:
            return "fake-model"

        async def stream_turn(
            self,
            *,
            messages: list[Message],
            tools: list[ToolDefinition],
            system_prompt: str,
            response_format: dict[str, Any] | None = None,
        ) -> AsyncIterator[StreamChunk]:
            for ch in self._turns.pop(0):
                yield ch

    memory = MemoryStore(tmp_path)
    try:
        # 1. InteractionMode.PLAN blocks mutating tool and records proposed_plan without error
        plan_agent = AgentLoop(
            provider=_Seq(
                [
                    [
                        StreamChunk(
                            type="tool_call",
                            tool_call=ToolCall(
                                id="m1",
                                name="manage_file",
                                arguments={"source": "a.txt", "destination": "b.txt"},
                            ),
                        ),
                        StreamChunk(type="done"),
                    ],
                    [
                        StreamChunk(type="text_delta", text="Proposed move plan."),
                        StreamChunk(type="done"),
                    ],
                ]
            ),
            registry=registry,
            memory=memory,
            policy_engine=RuntimePolicyEngine(
                default_interaction_mode=InteractionMode.PLAN,
                default_permission_mode=RuntimePermissionMode.AUTO_SAFE,
            ),
        )
        sess_plan = Session(id="plan-sess")
        reply = await plan_agent.run_turn(session=sess_plan, user_text="move a.txt to b.txt")
        assert executed == []
        assert "Proposed move plan" in reply
        tool_msgs = [m for m in sess_plan.messages if m.role == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].is_error is False
        assert "blocked_plan_mode" in tool_msgs[0].content

        # 2. Protected .env path is hard-blocked even in EXECUTE + FULL_ACCESS mode
        exec_agent = AgentLoop(
            provider=_Seq(
                [
                    [
                        StreamChunk(
                            type="tool_call",
                            tool_call=ToolCall(
                                id="m2",
                                name="manage_file",
                                arguments={
                                    "source": "a.txt",
                                    "destination": str(tmp_path / ".env"),
                                },
                            ),
                        ),
                        StreamChunk(type="done"),
                    ],
                    [
                        StreamChunk(type="text_delta", text="Blocked .env."),
                        StreamChunk(type="done"),
                    ],
                ]
            ),
            registry=registry,
            memory=memory,
            policy_engine=RuntimePolicyEngine(
                default_interaction_mode=InteractionMode.EXECUTE,
                default_permission_mode=RuntimePermissionMode.FULL_ACCESS,
            ),
        )
        sess_env = Session(id="env-sess")
        await exec_agent.run_turn(session=sess_env, user_text="move a.txt to .env")
        assert executed == []
        env_tool_msgs = [m for m in sess_env.messages if m.role == "tool"]
        assert len(env_tool_msgs) == 1
        assert env_tool_msgs[0].is_error is True
        assert "policy_denied" in env_tool_msgs[0].content
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_parallel_readonly_prefetch_runs_hooks_before_execution(tmp_path: Path) -> None:
    """Both AgentLoop and TaskPlanner must run HookPipeline strictly before parallel prefetch."""
    from clea.core.task_planner import TaskPlanner
    from clea.providers.base import ToolCall

    class _Seq(LLMProvider):
        provider_name = "fake"

        def __init__(self, turns: list[list[StreamChunk]]) -> None:
            self._turns = list(turns)

        @property
        def model_name(self) -> str:
            return "fake-model"

        async def stream_turn(
            self,
            *,
            messages: list[Message],
            tools: list[ToolDefinition],
            system_prompt: str,
            response_format: dict[str, Any] | None = None,
        ) -> AsyncIterator[StreamChunk]:
            for ch in self._turns.pop(0):
                yield ch

    # --- AgentLoop: malformed arg blocked, valid batch triggers after_tool_call ---
    agent_execs: list[dict[str, Any]] = []
    agent_after_seen: list[str] = []
    reg_a = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit_pa.jsonl"))

    async def _ro_a(**kwargs: Any) -> dict[str, Any]:
        agent_execs.append(dict(kwargs))
        return {"ok": True}

    for name in ("read_clipboard", "search_files"):
        reg_a.register(
            name=name,
            description="ro",
            input_schema={"type": "object", "properties": {}},
            risk_level=RiskLevel.READ_ONLY,
            policy=ToolPolicyMetadata(
                category="file", capability_group="file", effect="read_only", parallel_safe=True
            ),
            handler=_ro_a,
        )

    pipe_a = HookPipeline()
    pipe_a.add("before_tool_call", ArgValidationHook())
    pipe_a.add("after_tool_call", lambda ctx: agent_after_seen.append(ctx.tool_name), name="spy")
    memory = MemoryStore(tmp_path)
    try:
        agent_bad = AgentLoop(
            provider=_Seq(
                [
                    [
                        StreamChunk(
                            type="tool_call",
                            tool_call=ToolCall(
                                id="c1",
                                name="read_clipboard",
                                arguments={"_argument_parse_error": "bad json"},
                            ),
                        ),
                        StreamChunk(
                            type="tool_call",
                            tool_call=ToolCall(id="c2", name="search_files", arguments={}),
                        ),
                        StreamChunk(type="done"),
                    ],
                    [StreamChunk(type="text_delta", text="Done."), StreamChunk(type="done")],
                ]
            ),
            registry=reg_a,
            memory=memory,
            hook_pipeline=pipe_a,
        )
        sess_a = Session(id="pa-bad")
        await agent_bad.run_turn(session=sess_a, user_text="check clipboard and files")
        assert agent_execs == [{}]  # only search_files executed; malformed read_clipboard blocked
        assert agent_after_seen == ["search_files"]

        agent_execs.clear()
        agent_after_seen.clear()
        agent_ok = AgentLoop(
            provider=_Seq(
                [
                    [
                        StreamChunk(
                            type="tool_call",
                            tool_call=ToolCall(id="c3", name="read_clipboard", arguments={}),
                        ),
                        StreamChunk(
                            type="tool_call",
                            tool_call=ToolCall(id="c4", name="search_files", arguments={}),
                        ),
                        StreamChunk(type="done"),
                    ],
                    [StreamChunk(type="text_delta", text="Done."), StreamChunk(type="done")],
                ]
            ),
            registry=reg_a,
            memory=memory,
            hook_pipeline=pipe_a,
        )
        sess_ok = Session(id="pa-ok")
        await agent_ok.run_turn(session=sess_ok, user_text="check clipboard and files")
        assert len(agent_execs) == 2
        assert agent_after_seen == ["read_clipboard", "search_files"]
    finally:
        memory.close()

    # --- TaskPlanner: blocking before_tool_call hook runs ONCE and prevents parallel execution ---
    tp_execs: list[str] = []
    tp_hook_calls: list[str] = []
    reg_tp = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit_ptp.jsonl"))

    async def _ro_tp(**kwargs: Any) -> dict[str, Any]:
        tp_execs.append("exec")
        return {"ok": True}

    for name in ("read_clipboard", "search_files"):
        reg_tp.register(
            name=name,
            description="ro",
            input_schema={"type": "object", "properties": {}},
            risk_level=RiskLevel.READ_ONLY,
            policy=ToolPolicyMetadata(
                category="file", capability_group="file", effect="read_only", parallel_safe=True
            ),
            handler=_ro_tp,
        )

    tp_pipe = HookPipeline()

    def _block_hook(ctx: HookContext) -> None:
        tp_hook_calls.append(ctx.tool_name)
        ctx.block({"ok": False, "error": "blocked_by_hook"}, reason="test_block")

    tp_pipe.add("before_tool_call", _block_hook, name="blocker")
    planner = TaskPlanner(
        registry=reg_tp,
        provider=_Seq(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(id="t1", name="read_clipboard", arguments={}),
                    ),
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(id="t2", name="search_files", arguments={}),
                    ),
                    StreamChunk(type="done"),
                ],
                [StreamChunk(type="text_delta", text="Blocked."), StreamChunk(type="done")],
            ]
        ),
        hook_pipeline=tp_pipe,
    )
    await planner.run_task("check clipboard and files")
    assert tp_execs == []
    assert tp_hook_calls == ["read_clipboard", "search_files"]
