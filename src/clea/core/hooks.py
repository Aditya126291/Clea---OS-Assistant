"""Composable async HookPipeline unifying shared guards for AgentLoop and TaskPlanner.

Provides ordered lifecycle stages:
- ``before_turn``: ``MemoryInjectionHook``, ``ArtifactExpiryHook``, ``ContextBudgetHook``
- ``before_tool_call``: ``ArgValidationHook``, ``GroundingEnforcementHook``,
  ``LaunchDedupeHook``, ``CircuitBreakerHook``, ``RuntimePolicyApprovalHook``,
  ``FocusPreconditionHook``, ``BeforeStateCaptureHook``
- ``after_tool_call``: ``AfterStateDiffHook``, ``VerificationHonestyHook``,
  ``EscalationHintHook``, ``InterruptStopHook``, ``SanitizedAuditHook``,
  ``TrajectoryEmitHook``
- ``on_compaction``: ``SnapshotSupersedeHook``, ``SmallContextFoldHook``
- ``on_run_complete``: ``HonestOutcomeGateHook``, ``CheckpointCaptureHook``,
  ``EpisodicSummaryHook``
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from clea.core.circuit_breaker import (
    ActionCircuitBreaker,
    compute_state_diff,
    merge_tool_state_diff,
    should_escalate_view_unchanged,
)
from clea.core.policy import (
    InteractionMode,
    PolicyDecision,
    RuntimePermissionMode,
    RuntimePolicyEngine,
)
from clea.core.router import ModelRouter, RoutingDecision
from clea.memory.working import compact_superseded_ui_artifacts

if TYPE_CHECKING:
    from clea.providers.base import Message
    from clea.tools.registry import AuditLogger, ToolDefinition

HookStage = Literal[
    "before_turn",
    "before_tool_call",
    "after_tool_call",
    "on_compaction",
    "on_run_complete",
]

UNGROUNDED_GUI_ACTIONS: frozenset[str] = frozenset(
    {"click_at", "double_click", "double_click_at", "right_click", "right_click_at", "move"}
)
GROUNDED_REF_RE = re.compile(r"^[beov]\d+$", re.IGNORECASE)

_INTERRUPT_STATUSES: frozenset[str] = frozenset(
    {
        "user_interrupted",
        "focus_lost",
        "aborted_focus_lost",
        "aborted_user_interrupted",
    }
)
_INTERRUPT_REASONS: frozenset[str] = frozenset(
    {
        "user_interrupted",
        "focus_lost",
        "foreground_changed",
        "user_switched_window",
    }
)

_SUPERSEDED_SNAPSHOT_JSON = '{"ok":true,"superseded":true,"status":"superseded_snapshot"}'


# ---------------------------------------------------------------------------
# Shared pure-Python guard helpers (used by both AgentLoop and TaskPlanner)
# ---------------------------------------------------------------------------


def normalize_grounded_ref(raw_ref: Any) -> Any:
    """Normalize local-model ref quirks like ``'@b1'`` or ``' e2 '`` into canonical refs."""
    if not isinstance(raw_ref, str):
        return raw_ref
    stripped = raw_ref.strip()
    candidate = stripped.lstrip("@")
    if candidate != raw_ref and GROUNDED_REF_RE.match(candidate):
        return candidate
    return raw_ref


def normalize_grounded_tool_args(
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Normalize grounded ref strings in *arguments* without mutating invalid refs."""
    if tool_name in {"ui_act", "gui_action"} and "ref" in arguments:
        norm_ref = normalize_grounded_ref(arguments.get("ref"))
        if norm_ref != arguments.get("ref"):
            updated = dict(arguments)
            updated["ref"] = norm_ref
            return updated
        return arguments
    if tool_name == "ui_batch" and isinstance(arguments.get("steps"), list):
        changed = False
        new_steps: list[Any] = []
        for step in arguments["steps"]:
            if isinstance(step, dict) and "ref" in step:
                norm_ref = normalize_grounded_ref(step.get("ref"))
                if norm_ref != step.get("ref"):
                    step_copy = dict(step)
                    step_copy["ref"] = norm_ref
                    new_steps.append(step_copy)
                    changed = True
                    continue
            new_steps.append(step)
        if changed:
            updated = dict(arguments)
            updated["steps"] = new_steps
            return updated
    return arguments


def check_malformed_tool_args(
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """Return a structured rejection payload when *arguments* carry ``_argument_parse_error``."""
    if "_argument_parse_error" not in arguments:
        return None
    return {
        "ok": False,
        "error": "malformed_tool_call_arguments",
        "details": str(arguments.get("_argument_parse_error") or "Invalid JSON arguments"),
        "goal_verified": False,
        "verification_scope": "dispatch_only",
        "hint": (
            f"Tool call '{tool_name}' contained invalid JSON arguments. "
            "Retry with strictly valid JSON matching the tool's parameter schema."
        ),
    }


def validate_grounded_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """Return a structured rejection dict if *tool_name* attempts an ungrounded action."""
    if tool_name == "gui_action":
        act = str(arguments.get("action") or "").strip().lower()
        if act in UNGROUNDED_GUI_ACTIONS:
            return {
                "ok": False,
                "error": "ungrounded_coordinate_click_forbidden",
                "goal_verified": False,
                "verification_scope": "dispatch_only",
                "hint": (
                    f"gui_action(action={act!r}) with raw coordinates is forbidden in TaskPlanner. "
                    "Use ui_act(ref='b#'|'e#'|'o#'|'v#') or locate_visual_target(action='click')."
                ),
            }
        if act == "click":
            ref = str(arguments.get("ref") or "").strip()
            if not GROUNDED_REF_RE.match(ref):
                return {
                    "ok": False,
                    "error": "ungrounded_coordinate_click_forbidden",
                    "goal_verified": False,
                    "verification_scope": "dispatch_only",
                    "hint": (
                        "gui_action(action='click') requires a grounded ref (b#, e#, o#, or v#). "
                        "Use ui_snapshot or locate_visual_target first."
                    ),
                }

    if tool_name == "ui_act":
        ref = str(arguments.get("ref") or "").strip()
        if not GROUNDED_REF_RE.match(ref):
            return {
                "ok": False,
                "error": "ungrounded_ref_forbidden",
                "goal_verified": False,
                "verification_scope": "dispatch_only",
                "hint": (f"ui_act ref {ref!r} is not a grounded ref (expected b#, e#, o#, or v#)."),
            }

    if tool_name == "ui_batch":
        steps = arguments.get("steps")
        if isinstance(steps, list):
            seen_grounded_step = False
            for idx, step in enumerate(steps):
                if not isinstance(step, dict):
                    continue
                op = str(step.get("op") or "").strip().lower()
                if op in UNGROUNDED_GUI_ACTIONS:
                    return {
                        "ok": False,
                        "error": "ungrounded_coordinate_click_forbidden",
                        "goal_verified": False,
                        "verification_scope": "dispatch_only",
                        "hint": (
                            f"ui_batch step {idx} op={op!r} is forbidden in TaskPlanner. "
                            "Use op='ui_act' with a grounded ref (b#, e#, o#, or v#)."
                        ),
                    }
                if op == "type_text" and not seen_grounded_step:
                    return {
                        "ok": False,
                        "error": "ungrounded_type_text_forbidden",
                        "goal_verified": False,
                        "verification_scope": "dispatch_only",
                        "hint": (
                            f"ui_batch step {idx} op='type_text' has no grounded target ref. "
                            "Call ui_act(ref='b#', action='set_value', value='...') on the "
                            "input ref instead."
                        ),
                    }
                if op == "gui_action":
                    ga = str(step.get("gui_action") or step.get("action") or "").strip().lower()
                    if ga in UNGROUNDED_GUI_ACTIONS:
                        return {
                            "ok": False,
                            "error": "ungrounded_coordinate_click_forbidden",
                            "goal_verified": False,
                            "verification_scope": "dispatch_only",
                            "hint": (
                                f"ui_batch step {idx} gui_action={ga!r} is forbidden "
                                "in TaskPlanner."
                            ),
                        }
                    if ga == "type_text" and not seen_grounded_step:
                        return {
                            "ok": False,
                            "error": "ungrounded_type_text_forbidden",
                            "goal_verified": False,
                            "verification_scope": "dispatch_only",
                            "hint": (
                                f"ui_batch step {idx} gui_action='type_text' has no grounded "
                                "target ref. Use ui_act(ref='b#', action='set_value', value='...')."
                            ),
                        }
                    if ga == "click":
                        ref = str(step.get("ref") or "").strip()
                        if not GROUNDED_REF_RE.match(ref):
                            return {
                                "ok": False,
                                "error": "ungrounded_coordinate_click_forbidden",
                                "goal_verified": False,
                                "verification_scope": "dispatch_only",
                                "hint": (
                                    f"ui_batch step {idx} gui_action='click' requires a grounded "
                                    "ref (b#, e#, o#, or v#)."
                                ),
                            }
                        seen_grounded_step = True
                if op in {"act", "ui_act"}:
                    ref = str(step.get("ref") or "").strip()
                    if not GROUNDED_REF_RE.match(ref):
                        return {
                            "ok": False,
                            "error": "ungrounded_ref_forbidden",
                            "goal_verified": False,
                            "verification_scope": "dispatch_only",
                            "hint": (
                                f"ui_batch step {idx} ref {ref!r} must be a grounded ref "
                                "(b#, e#, o#, or v#)."
                            ),
                        }
                    seen_grounded_step = True

    return None


def apply_stale_ref_recovery_hint(result: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Attach a ``recovery_hint`` when *result* indicates a stale UI ref."""
    is_stale = bool(
        result.get("stale_ref") is True
        or str(result.get("status") or "").strip().lower() in {"stale_ref", "stale_bounds"}
    )
    if is_stale and "recovery_hint" not in result:
        updated = dict(result)
        updated["recovery_hint"] = (
            "UI ref is stale because the view or window changed. Call "
            "ui_snapshot() once to get fresh refs, then act on the fresh ref."
        )
        return updated, True
    return result, False


def apply_view_unchanged_escalation_hint(
    tool_name: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Attach ``escalation_required='locate_visual_target'`` when a click made no change."""
    if not should_escalate_view_unchanged(tool_name, arguments, result):
        return result, False
    updated = dict(result)
    updated["escalation_required"] = "locate_visual_target"
    if updated.get("name"):
        updated["suggested_target_description"] = str(updated["name"])
    updated["hint"] = (
        "Click returned view_changed=false. Do NOT repeat this click; "
        "escalate to locate_visual_target(target_description, action='click') "
        "or try another grounded target."
    )
    return updated, True


def supersede_prior_snapshots(
    messages: list[Message],
    *,
    compact_context: bool = False,
    min_snapshot_chars: int | None = None,
) -> None:
    """Supersede older successful ``ui_snapshot`` messages while preserving the latest."""
    if compact_context:
        for idx in range(len(messages) - 1):
            prev_msg = messages[idx]
            if (
                prev_msg.role == "tool"
                and prev_msg.tool_name == "ui_snapshot"
                and not prev_msg.is_error
                and not prev_msg.artifact_expired
            ):
                try:
                    prev_parsed = json.loads(prev_msg.content or "")
                except Exception:
                    prev_parsed = None
                if isinstance(prev_parsed, dict) and (
                    prev_parsed.get("ok") is False or prev_parsed.get("is_error")
                ):
                    continue
                messages[idx] = prev_msg.model_copy(
                    update={
                        "content": _SUPERSEDED_SNAPSHOT_JSON,
                        "artifact_expired": True,
                    }
                )
        compact_superseded_ui_artifacts(
            messages,
            keep_latest_snapshots=1,
            keep_latest_images=1,
        )
    elif min_snapshot_chars is not None:
        compact_superseded_ui_artifacts(
            messages,
            keep_latest_snapshots=1,
            keep_latest_images=1,
            min_snapshot_chars=min_snapshot_chars,
        )
    else:
        compact_superseded_ui_artifacts(
            messages,
            keep_latest_snapshots=1,
            keep_latest_images=1,
        )


def _extract_nested_interrupt(
    raw_result: dict[str, Any],
) -> tuple[bool, str, str]:
    """Check top-level and nested ``aborted_at_step`` / ``verification`` dicts."""
    status = str(raw_result.get("status") or "").strip().lower()
    reason = str(raw_result.get("reason") or raw_result.get("abort_reason") or "").strip().lower()
    user_interrupted = bool(raw_result.get("user_interrupted") is True)
    focus_lost = raw_result.get("focus_lost") is True

    for nested_key in ("aborted_at_step", "verification"):
        nested = raw_result.get(nested_key)
        if not isinstance(nested, dict):
            continue
        if nested.get("user_interrupted") is True:
            user_interrupted = True
        if nested.get("focus_lost") is True:
            focus_lost = True
        if not reason:
            n_reason = str(nested.get("reason") or nested.get("abort_reason") or "").strip().lower()
            if n_reason in _INTERRUPT_REASONS:
                reason = n_reason
        if not status:
            n_status = str(nested.get("status") or "").strip().lower()
            if n_status in _INTERRUPT_STATUSES:
                status = n_status
    return user_interrupted, status, reason if not focus_lost else (reason or "focus_lost")


def detect_interrupt_or_focus_lost(
    tool_name: str,
    raw_result: Any,
) -> dict[str, Any] | None:
    """Return structured interrupt details if *raw_result* reports user interrupt / focus loss."""
    if not isinstance(raw_result, dict):
        return None
    user_interrupted, status, reason = _extract_nested_interrupt(raw_result)
    focus_lost = (
        status in _INTERRUPT_STATUSES
        or reason in _INTERRUPT_REASONS
        or raw_result.get("focus_lost") is True
    )
    if not (user_interrupted or focus_lost):
        return None
    return {
        "tool": tool_name,
        "reason": reason or ("user_interrupted" if user_interrupted else status or "focus_lost"),
        "expected_title": str(raw_result.get("expected_title") or ""),
        "actual_title": str(raw_result.get("actual_title") or ""),
        "detail": str(raw_result.get("message") or raw_result.get("error") or ""),
    }


# ---------------------------------------------------------------------------
# HookContext & HookPipeline
# ---------------------------------------------------------------------------


@dataclass
class HookContext:
    """Mutable context flowing through ordered ``HookPipeline`` stages."""

    stage: HookStage
    run_id: str = "default"
    user_text: str = ""
    tool_name: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    tool_definition: ToolDefinition | None = None
    interaction_mode: InteractionMode = InteractionMode.EXECUTE
    permission_mode: RuntimePermissionMode = RuntimePermissionMode.SUPERVISED
    workspace_root: Path | None = None
    destructive_confirmed: bool = False
    is_mcp: bool = False
    compact_context: bool = False

    # Turn / routing fields
    messages: list[Any] = field(default_factory=list)
    estimated_prompt_tokens: int = 0
    has_image: bool = False
    uses_vision_tool: bool = False
    routing_decision: RoutingDecision | None = None
    system_prompt: str = ""

    # Guard / policy outcomes
    blocked_payload: dict[str, Any] | None = None
    policy_decision: PolicyDecision | None = None
    short_circuit: bool = False
    abort: bool = False
    abort_reason: str | None = None

    # Pre/post tool state
    before_state: dict[str, Any] | None = None
    after_state: dict[str, Any] | None = None
    state_diff: dict[str, Any] | None = None
    raw_result: Any = None
    is_error: bool = False
    result_mutated: bool = False
    interrupt_info: dict[str, Any] | None = None

    # Completion fields
    goal_verified: bool | None = None
    summary: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def block(self, payload: dict[str, Any], *, reason: str | None = None) -> None:
        """Stop further ``before_tool_call`` hooks and return *payload* to the model."""
        self.blocked_payload = payload
        self.short_circuit = True
        if reason is not None:
            self.abort_reason = reason


HookCallable = Callable[[HookContext], Awaitable[None] | None]


async def _invoke_hook(fn: HookCallable, ctx: HookContext) -> None:
    res = fn(ctx)
    if inspect.isawaitable(res):
        await res


class HookPipeline:
    """Composable ordered async pipeline for agent and planner lifecycle hooks."""

    def __init__(self) -> None:
        self._stages: dict[HookStage, list[tuple[str, HookCallable]]] = {
            "before_turn": [],
            "before_tool_call": [],
            "after_tool_call": [],
            "on_compaction": [],
            "on_run_complete": [],
        }

    def add(self, stage: HookStage, hook: HookCallable, *, name: str | None = None) -> HookPipeline:
        """Append a hook callable to *stage* preserving registration order."""
        hook_name = name or getattr(hook, "name", None) or getattr(hook, "__name__", repr(hook))
        self._stages[stage].append((str(hook_name), hook))
        return self

    def hook_names(self, stage: HookStage) -> list[str]:
        """Return ordered hook names registered on *stage*."""
        return [name for name, _ in self._stages[stage]]

    async def run(self, stage: HookStage, ctx: HookContext) -> HookContext:
        """Execute registered hooks for *stage* in order, honoring short-circuit flags."""
        ctx.stage = stage
        for _name, fn in self._stages[stage]:
            await _invoke_hook(fn, ctx)
            if ctx.short_circuit:
                break
        return ctx

    async def run_before_turn(self, ctx: HookContext) -> HookContext:
        return await self.run("before_turn", ctx)

    async def run_before_tool_call(self, ctx: HookContext) -> HookContext:
        return await self.run("before_tool_call", ctx)

    async def run_after_tool_call(self, ctx: HookContext) -> HookContext:
        return await self.run("after_tool_call", ctx)

    async def run_on_compaction(self, ctx: HookContext) -> HookContext:
        return await self.run("on_compaction", ctx)

    async def run_on_run_complete(self, ctx: HookContext) -> HookContext:
        return await self.run("on_run_complete", ctx)


# ---------------------------------------------------------------------------
# Built-in composable hooks (ordered per docs/architecture/antigravity-harness-plan.md)
# ---------------------------------------------------------------------------


class MemoryInjectionHook:
    """before_turn: invokes an injected memory-context builder into ``ctx.system_prompt``."""

    name = "MemoryInjectionHook"

    def __init__(self, builder: Callable[[], Awaitable[str] | str] | None = None) -> None:
        self._builder = builder

    async def __call__(self, ctx: HookContext) -> None:
        if self._builder is None:
            return
        res = self._builder()
        text = await res if inspect.isawaitable(res) else res
        if isinstance(text, str) and text:
            ctx.system_prompt = text


class ArtifactExpiryHook:
    """before_turn: expires stale UI artifacts via an injected callback."""

    name = "ArtifactExpiryHook"

    def __init__(self, expire_fn: Callable[[list[Any], int], Any] | None = None) -> None:
        self._expire_fn = expire_fn

    def __call__(self, ctx: HookContext) -> None:
        if self._expire_fn is None:
            return
        turn_num = int(ctx.metadata.get("turn_number") or 0)
        self._expire_fn(ctx.messages, turn_num)


class ContextBudgetHook:
    """before_turn: evaluates ``ModelRouter`` against the 12,288 / 16,384 local ceiling."""

    name = "ContextBudgetHook"

    def __init__(self, router: ModelRouter) -> None:
        self._router = router

    def __call__(self, ctx: HookContext) -> None:
        decision = self._router.decide(
            run_id=ctx.run_id,
            estimated_prompt_tokens=ctx.estimated_prompt_tokens,
            has_image=ctx.has_image,
            uses_vision_tool=ctx.uses_vision_tool,
            consecutive_noops=int(ctx.metadata.get("consecutive_noops") or 0),
            consecutive_malformed_args=int(ctx.metadata.get("consecutive_malformed_args") or 0),
            length_finish_count=int(ctx.metadata.get("length_finish_count") or 0),
            local_unavailable=bool(ctx.metadata.get("local_unavailable")),
            force_cloud=bool(ctx.metadata.get("force_cloud")),
        )
        ctx.routing_decision = decision
        if decision.blocked_reason is not None and not decision.cloud_budget_allowed:
            ctx.metadata["routing_blocked_reason"] = decision.blocked_reason


class ArgValidationHook:
    """before_tool_call: rejects malformed JSON tool arguments before handler execution."""

    name = "ArgValidationHook"

    def __call__(self, ctx: HookContext) -> None:
        rejection = check_malformed_tool_args(ctx.tool_name, ctx.arguments)
        if rejection is not None:
            ctx.block(rejection, reason="malformed_tool_call_arguments")


class GroundingEnforcementHook:
    """before_tool_call: normalizes ``@ref`` quirks and enforces grounded refs."""

    name = "GroundingEnforcementHook"

    def __init__(self, *, enforce_grounded_refs: bool = True) -> None:
        self._enforce = enforce_grounded_refs

    def __call__(self, ctx: HookContext) -> None:
        ctx.arguments = normalize_grounded_tool_args(ctx.tool_name, ctx.arguments)
        if not self._enforce:
            return
        rejection = validate_grounded_tool_call(ctx.tool_name, ctx.arguments)
        if rejection is not None:
            ctx.block(rejection, reason=str(rejection.get("error") or "ungrounded_action"))


class LaunchDedupeHook:
    """before_tool_call: prevents duplicate app/URL launches within a single turn."""

    name = "LaunchDedupeHook"

    def __init__(self, dedupe_check: Callable[[HookContext], dict[str, Any] | None]) -> None:
        self._dedupe_check = dedupe_check

    def __call__(self, ctx: HookContext) -> None:
        payload = self._dedupe_check(ctx)
        if payload is not None:
            ctx.block(payload, reason="deduplicated")


class CircuitBreakerHook:
    """before_tool_call: enforces ``ActionCircuitBreaker`` before tool dispatch."""

    name = "CircuitBreakerHook"

    def __init__(self, breaker: ActionCircuitBreaker) -> None:
        self._breaker = breaker

    def __call__(self, ctx: HookContext) -> None:
        blocked = self._breaker.check_before_tool(ctx.tool_name, ctx.arguments)
        if blocked is not None:
            ctx.block(blocked, reason="blocked_by_circuit_breaker")


class RuntimePolicyApprovalHook:
    """before_tool_call: evaluates ``RuntimePolicyEngine`` modes and workspace containment."""

    name = "RuntimePolicyApprovalHook"

    def __init__(self, policy_engine: RuntimePolicyEngine) -> None:
        self._engine = policy_engine

    def __call__(self, ctx: HookContext) -> None:
        if ctx.tool_definition is None:
            return
        decision = self._engine.evaluate(
            ctx.tool_definition,
            ctx.arguments,
            interaction_mode=ctx.interaction_mode,
            permission_mode=ctx.permission_mode,
            workspace_root=ctx.workspace_root,
            destructive_confirmed=ctx.destructive_confirmed,
        )
        ctx.policy_decision = decision
        if not decision.allowed:
            payload: dict[str, Any] = {
                "ok": False,
                "status": "blocked_plan_mode" if decision.blocked_by_plan_mode else "policy_denied",
                "error": decision.reason,
                "goal_verified": False,
                "verification_scope": "dispatch_only",
            }
            if decision.proposed_plan_entry is not None:
                payload["proposed_plan"] = decision.proposed_plan_entry
            ctx.block(payload, reason=payload["status"])


class FocusPreconditionHook:
    """before_tool_call: optional injected foreground HWND precondition check."""

    name = "FocusPreconditionHook"

    def __init__(self, check_fn: Callable[[HookContext], dict[str, Any] | None]) -> None:
        self._check_fn = check_fn

    def __call__(self, ctx: HookContext) -> None:
        payload = self._check_fn(ctx)
        if payload is not None:
            ctx.block(payload, reason="aborted_precondition")


class BeforeStateCaptureHook:
    """before_tool_call: captures lightweight desktop/CDP/media state before mutations."""

    name = "BeforeStateCaptureHook"

    def __init__(
        self,
        capture_fn: Callable[
            [HookContext], Awaitable[dict[str, Any] | None] | dict[str, Any] | None
        ],
    ) -> None:
        self._capture_fn = capture_fn

    async def __call__(self, ctx: HookContext) -> None:
        res = self._capture_fn(ctx)
        state = await res if inspect.isawaitable(res) else res
        if isinstance(state, dict):
            ctx.before_state = state


class AfterStateDiffHook:
    """after_tool_call: computes and merges ``state_diff`` after mutating calls."""

    name = "AfterStateDiffHook"

    def __init__(
        self,
        capture_fn: Callable[
            [HookContext], Awaitable[dict[str, Any] | None] | dict[str, Any] | None
        ]
        | None = None,
    ) -> None:
        self._capture_fn = capture_fn

    async def __call__(self, ctx: HookContext) -> None:
        if self._capture_fn is not None and ctx.before_state is not None:
            res = self._capture_fn(ctx)
            after = await res if inspect.isawaitable(res) else res
            if isinstance(after, dict):
                ctx.after_state = after
        captured_diff = (
            compute_state_diff(ctx.before_state, ctx.after_state)
            if (ctx.before_state is not None or ctx.after_state is not None)
            else None
        )
        merged = merge_tool_state_diff(captured_diff, ctx.raw_result)
        if merged is not None:
            ctx.state_diff = merged
            if (
                not ctx.is_error
                and isinstance(ctx.raw_result, dict)
                and ("state_diff" not in ctx.raw_result or captured_diff is not None)
            ):
                updated = dict(ctx.raw_result)
                updated["state_diff"] = merged
                ctx.raw_result = updated
                ctx.result_mutated = True


class VerificationHonestyHook:
    """after_tool_call: records ``goal_verified`` honesty metadata onto context."""

    name = "VerificationHonestyHook"

    def __call__(self, ctx: HookContext) -> None:
        if isinstance(ctx.raw_result, dict):
            gv = ctx.raw_result.get("goal_verified")
            if isinstance(gv, bool):
                ctx.goal_verified = gv
            elif ctx.is_error or ctx.raw_result.get("ok") is False:
                ctx.goal_verified = False


class EscalationHintHook:
    """after_tool_call: injects ``stale_ref`` recovery and visual-escalation hints."""

    name = "EscalationHintHook"

    def __call__(self, ctx: HookContext) -> None:
        if not isinstance(ctx.raw_result, dict):
            return
        updated, changed_stale = apply_stale_ref_recovery_hint(ctx.raw_result)
        changed_esc = False
        if not ctx.is_error:
            updated, changed_esc = apply_view_unchanged_escalation_hint(
                ctx.tool_name,
                ctx.arguments,
                updated,
            )
        if changed_stale or changed_esc:
            ctx.raw_result = updated
            ctx.result_mutated = True


class InterruptStopHook:
    """after_tool_call: flags ``ctx.abort`` immediately on user interrupt or focus loss."""

    name = "InterruptStopHook"

    def __call__(self, ctx: HookContext) -> None:
        info = detect_interrupt_or_focus_lost(ctx.tool_name, ctx.raw_result)
        if info is not None:
            ctx.interrupt_info = info
            ctx.abort = True
            ctx.abort_reason = info["reason"]


class SanitizedAuditHook:
    """after_tool_call: writes redacted event metadata via ``AuditLogger``."""

    name = "SanitizedAuditHook"

    def __init__(self, audit_logger: AuditLogger | None = None) -> None:
        self._audit = audit_logger

    def __call__(self, ctx: HookContext) -> None:
        if self._audit is None:
            return
        from clea.tools.registry import _sanitize_audit_arguments

        self._audit.record_event(
            action="hook_tool_call",
            details={
                "run_id": ctx.run_id,
                "tool": ctx.tool_name,
                "is_error": ctx.is_error,
                "goal_verified": ctx.goal_verified,
                "arguments": _sanitize_audit_arguments(ctx.tool_name, ctx.arguments),
            },
        )


class TrajectoryEmitHook:
    """after_tool_call: forwards structured step metadata to an optional observer."""

    name = "TrajectoryEmitHook"

    def __init__(
        self, emitter: Callable[[HookContext], Awaitable[None] | None] | None = None
    ) -> None:
        self._emitter = emitter

    async def __call__(self, ctx: HookContext) -> None:
        if self._emitter is None:
            return
        res = self._emitter(ctx)
        if inspect.isawaitable(res):
            await res


class SnapshotSupersedeHook:
    """on_compaction: supersedes older ``ui_snapshot`` payloads and image artifacts."""

    name = "SnapshotSupersedeHook"

    def __call__(self, ctx: HookContext) -> None:
        raw_min = ctx.metadata.get("min_snapshot_chars")
        min_chars = int(raw_min) if isinstance(raw_min, int) else None
        supersede_prior_snapshots(
            ctx.messages,
            compact_context=ctx.compact_context,
            min_snapshot_chars=min_chars,
        )


class SmallContextFoldHook:
    """on_compaction: delegates small-context turn folding to an injected folder."""

    name = "SmallContextFoldHook"

    def __init__(self, fold_fn: Callable[[list[Any]], None] | None = None) -> None:
        self._fold_fn = fold_fn

    def __call__(self, ctx: HookContext) -> None:
        if self._fold_fn is None or not ctx.compact_context:
            return
        self._fold_fn(ctx.messages)


_UNVERIFIED_CLAIM_PREFIX_RE = re.compile(
    r"^\s*(?:done\b|completed\b(?!\s+0\b)|all\s+set\b|succeeded\b|successfully\b)",
    re.IGNORECASE,
)


class HonestOutcomeGateHook:
    """on_run_complete: prevents claiming success when ``goal_verified`` is False."""

    name = "HonestOutcomeGateHook"

    def __call__(self, ctx: HookContext) -> None:
        if ctx.goal_verified is False and _UNVERIFIED_CLAIM_PREFIX_RE.search(ctx.summary or ""):
            ctx.summary = "Could not verify completion of the requested action."


class CheckpointCaptureHook:
    """on_run_complete: placeholder hook delegating to PR 4 checkpoint callback if provided."""

    name = "CheckpointCaptureHook"

    def __init__(
        self, callback: Callable[[HookContext], Awaitable[None] | None] | None = None
    ) -> None:
        self._callback = callback

    async def __call__(self, ctx: HookContext) -> None:
        if self._callback is None:
            return
        res = self._callback(ctx)
        if inspect.isawaitable(res):
            await res


class EpisodicSummaryHook:
    """on_run_complete: optional callback for recording concise run summaries."""

    name = "EpisodicSummaryHook"

    def __init__(
        self, callback: Callable[[HookContext], Awaitable[None] | None] | None = None
    ) -> None:
        self._callback = callback

    async def __call__(self, ctx: HookContext) -> None:
        if self._callback is None:
            return
        res = self._callback(ctx)
        if inspect.isawaitable(res):
            await res


def build_default_hook_pipeline(
    *,
    policy_engine: RuntimePolicyEngine | None = None,
    router: ModelRouter | None = None,
    enforce_grounded_refs: bool = False,
    audit_logger: AuditLogger | None = None,
    trajectory_emitter: Callable[[HookContext], Awaitable[None] | None] | None = None,
) -> HookPipeline:
    """Construct a standard ``HookPipeline`` with ordered core guard hooks."""
    pipeline = HookPipeline()
    if router is not None:
        pipeline.add("before_turn", ContextBudgetHook(router))
    pipeline.add("before_tool_call", ArgValidationHook())
    pipeline.add(
        "before_tool_call",
        GroundingEnforcementHook(enforce_grounded_refs=enforce_grounded_refs),
    )
    if policy_engine is not None:
        pipeline.add("before_tool_call", RuntimePolicyApprovalHook(policy_engine))
    pipeline.add("after_tool_call", VerificationHonestyHook())
    pipeline.add("after_tool_call", EscalationHintHook())
    pipeline.add("after_tool_call", InterruptStopHook())
    if audit_logger is not None:
        pipeline.add("after_tool_call", SanitizedAuditHook(audit_logger))
    if trajectory_emitter is not None:
        pipeline.add("after_tool_call", TrajectoryEmitHook(trajectory_emitter))
    pipeline.add("on_compaction", SnapshotSupersedeHook())
    pipeline.add("on_run_complete", HonestOutcomeGateHook())
    return pipeline
