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
import urllib.parse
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
    outcome_ledger: TurnOutcomeLedger | None = None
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


AttemptOutcome = Literal["succeeded", "failed", "unverified", "blocked"]
IntentClass = Literal[
    "file_write",
    "file_read",
    "browser_render",
    "visual_verify",
    "app_launch",
    "ui_interact",
    "agent_spawn",
    "agent_control",
    "agent_read",
    "command_exec",
    "system_mutate",
    "other",
]

_FILE_WRITE_TOOLS: frozenset[str] = frozenset({"write_file", "edit_file", "save_clipboard_to_file"})
_FILE_READ_TOOLS: frozenset[str] = frozenset(
    {"read_file", "read_document", "list_directory", "search_files"}
)
_BROWSER_RENDER_TOOLS: frozenset[str] = frozenset({"open_url", "browser_snapshot", "browser_act"})
_VISUAL_VERIFY_TOOLS: frozenset[str] = frozenset(
    {"inspect_screen", "look_at_screen", "ui_snapshot", "locate_visual_target"}
)
_UI_INTERACT_TOOLS_LEDGER: frozenset[str] = frozenset(
    {"gui_action", "ui_act", "ui_batch", "click_ui_element"}
)
_APP_LAUNCH_TOOLS: frozenset[str] = frozenset({"open_or_focus_app", "manage_window"})
_BROWSER_LAUNCH_CMD_RE = re.compile(
    r"(?:\b(?:start\s+(?:(?:\"\"|\'\')\s+)?(?:chrome|msedge|edge|firefox|brave|opera|iexplore)|"
    r"chrome(?:\.exe)?|msedge(?:\.exe)?|firefox(?:\.exe)?|brave(?:\.exe)?|"
    r"invoke-item)\b|"
    r"\bstart-process\s+['\"]?(?:chrome|msedge|edge|firefox|brave|https?://|file://)|"
    r"\bfile://)",
    re.IGNORECASE,
)
_SHELL_FILE_MUTATE_RE = re.compile(
    r"(?:>>?|\battrib\b|\bset-content\b|\badd-content\b|\bout-file\b|\bset-itemproperty\b|"
    r"\bcopy-item\b|\bmove-item\b|\bnew-item\b|\bremove-item\b|\bchmod\b|\btee\b|\bcp\b|\bmv\b|"
    r"\bcopy\b|\bmove\b|\bwrite_text\b|\bwrite_bytes\b|\bopen\s*\(|"
    r"\bos\.(?:replace|rename)\b|\bshutil\.(?:copy|move)\b)",
    re.IGNORECASE,
)
_PLACEHOLDER_SUMMARY_RE = re.compile(
    r"^(?:running\.{0,3}|queued\.{0,3}|started\.{0,3}|pending\.{0,3}|"
    r"run\s+(?:cancelled|canceled|stopped|aborted|started|created).*|"
    r"(?:cancelled|canceled|stopped|aborted)\.?|"
    r"running\s+follow-up\s+turn\.{0,3}|"
    r"failed\s+to\s+start.*)$",
    re.IGNORECASE,
)


def _normalize_path_token(raw: str) -> str:
    s = (raw or "").strip().strip("\"'")
    if not s:
        return ""
    if s.lower().startswith("file://"):
        parsed = urllib.parse.urlsplit(s)
        p = urllib.parse.unquote(parsed.path or "")
        if len(p) >= 3 and p[0] == "/" and p[2] == ":":
            p = p[1:]
        s = p
    s = s.replace("\\", "/")
    while "//" in s:
        s = s.replace("//", "/")
    return s.rstrip("/").lower()


def _path_basename(norm_path: str) -> str:
    if not norm_path:
        return ""
    return norm_path.rsplit("/", 1)[-1]


def _is_absolute_norm_path(norm_path: str) -> bool:
    if not norm_path:
        return False
    if "://" in norm_path:
        return True
    if norm_path.startswith("/"):
        return True
    return len(norm_path) >= 3 and norm_path[0].isalpha() and norm_path[1:3] == ":/"


def _targets_match(target_a: str, target_b: str) -> bool:
    """Return True when two normalized attempt target keys refer to the same target.

    Two distinct absolute paths (e.g. ``c:/a/index.html`` vs ``c:/b/index.html``) never
    match merely by basename, and prefix/substring collisions (``app.py`` vs ``app.py.bak``)
    are rejected via path-segment boundary matching.
    """
    a = _normalize_path_token(target_a)
    b = _normalize_path_token(target_b)
    if not a or not b:
        return False
    if a == b:
        return True
    a_rel = a[2:] if a.startswith("./") else a
    b_rel = b[2:] if b.startswith("./") else b
    if a_rel == b_rel:
        return True
    abs_a = _is_absolute_norm_path(a)
    abs_b = _is_absolute_norm_path(b)
    if abs_a and abs_b:
        return False
    if not abs_b and a.endswith("/" + b_rel):
        return True
    if not abs_a and b.endswith("/" + a_rel):
        return True
    return False


def _token_boundary_present(haystack: str, needle: str) -> bool:
    if not haystack or not needle:
        return False
    pattern = r"(?<![A-Za-z0-9._-])" + re.escape(needle) + r"(?![A-Za-z0-9._-])"
    return bool(re.search(pattern, haystack, re.IGNORECASE))


def _shell_mentions_target(command: str, target_key: str) -> bool:
    cmd_norm = _normalize_path_token(command)
    tgt_norm = _normalize_path_token(target_key)
    if not cmd_norm or not tgt_norm:
        return False
    if _token_boundary_present(cmd_norm, tgt_norm):
        return True
    base = _path_basename(tgt_norm)
    return bool(base and len(base) >= 3 and _token_boundary_present(cmd_norm, base))


def classify_attempt_intent(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> IntentClass:
    """Map a tool invocation to a semantic intent class for recovery tracking."""
    norm = (tool_name or "").strip().lower()
    if norm.startswith("os."):
        norm = norm[3:]
    args = arguments or {}

    if norm in _FILE_WRITE_TOOLS:
        return "file_write"
    if norm == "manage_file":
        act = str(args.get("action") or "").strip().lower()
        if act in {"read", "list", "info", "stat", "exists"}:
            return "file_read"
        return "file_write"
    if norm in _FILE_READ_TOOLS:
        return "file_read"
    if norm in _BROWSER_RENDER_TOOLS:
        return "browser_render"
    if norm == "open_path_or_url":
        raw_t = str(args.get("target") or args.get("url") or "").strip().lower()
        if raw_t.startswith(("http://", "https://", "file://", "www.")) or raw_t.endswith(
            (".html", ".htm")
        ):
            return "browser_render"
        return "app_launch"
    if norm == "locate_visual_target":
        act = str(args.get("action") or "locate").strip().lower()
        return "ui_interact" if act != "locate" else "visual_verify"
    if norm == "gui_action":
        act = str(args.get("action") or "").strip().lower()
        return "other" if act == "wait" else "ui_interact"
    if norm in _VISUAL_VERIFY_TOOLS:
        return "visual_verify"
    if norm in _UI_INTERACT_TOOLS_LEDGER:
        return "ui_interact"
    if norm in _APP_LAUNCH_TOOLS:
        return "app_launch"
    if norm in {"harness_spawn_agent", "harness_spawn_batch"}:
        return "agent_spawn"
    if norm in {"harness_message_agent", "harness_stop_agent"}:
        return "agent_control"
    if norm in {"harness_read_agent", "harness_wait_agents"}:
        return "agent_read"
    if norm in {"run_shell_command", "run_command", "execute_command", "shell", "powershell"}:
        cmd = str(args.get("command") or "")
        if _BROWSER_LAUNCH_CMD_RE.search(cmd):
            return "browser_render"
        return "command_exec"
    if norm in {
        "system_control",
        "control_media_volume",
        "set_timer",
        "manage_memory",
        "write_clipboard",
        "forget",
        "system_diagnostics",
    }:
        return "system_mutate"
    return "other"


def extract_attempt_target_key(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    raw_result: Any = None,
) -> str:
    """Extract a stable normalized target key for matching attempts and recoveries."""
    norm = (tool_name or "").strip().lower()
    if norm.startswith("os."):
        norm = norm[3:]
    args = arguments or {}

    if norm in _FILE_WRITE_TOOLS | _FILE_READ_TOOLS | {"manage_file"}:
        for key in ("path", "file_path", "destination", "target", "source", "saved_path"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                return _normalize_path_token(val)
        if isinstance(raw_result, dict):
            for key in ("path", "saved_path", "file_path"):
                val = raw_result.get(key)
                if isinstance(val, str) and val.strip():
                    return _normalize_path_token(val)
        return norm

    if norm in _BROWSER_RENDER_TOOLS | {"open_path_or_url"}:
        raw_u = str(args.get("url") or args.get("target") or "").strip()
        if raw_u:
            if raw_u.lower().startswith("file://") or re.match(r"^[a-zA-Z]:[\\/]", raw_u):
                return _normalize_path_token(raw_u)
            return raw_u.lower()
        return "browser"

    if norm in {"run_shell_command", "run_command", "execute_command", "shell", "powershell"}:
        cmd = str(args.get("command") or "").strip()
        return cmd.lower()[:240]

    if norm in _APP_LAUNCH_TOOLS:
        for key in ("app_name", "title_query", "app", "name", "target"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
        return norm

    if norm in _UI_INTERACT_TOOLS_LEDGER | _VISUAL_VERIFY_TOOLS:
        for key in ("app_name", "target_app", "window_title", "title_query", "mode"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
        return "screen" if norm in _VISUAL_VERIFY_TOOLS else "ui"

    if norm in {"harness_spawn_agent", "harness_spawn_batch"}:
        ws = str(args.get("workspace_path") or args.get("remote_path") or "").strip()
        return _normalize_path_token(ws) if ws else "agent_spawn"

    if norm in {
        "harness_read_agent",
        "harness_wait_agents",
        "harness_stop_agent",
        "harness_message_agent",
    }:
        rid = str(args.get("run_id") or "").strip()
        if not rid and isinstance(args.get("run_ids"), list) and args["run_ids"]:
            rid = ",".join(str(r).strip() for r in args["run_ids"] if str(r).strip())[:120]
        return rid or norm

    for key in ("target", "name", "path", "url", "action", "query"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return f"{norm}:{val.strip().lower()[:120]}"
    return norm


def _has_substantive_agent_output(payload: dict[str, Any]) -> tuple[bool, int]:
    """Return ``(observed, total_chars)`` for subagent output in ``harness_read_agent``."""
    total_chars = 0

    def _is_meaningful(text: Any) -> int:
        if not isinstance(text, str):
            return 0
        cleaned = text.strip()
        if not cleaned or _PLACEHOLDER_SUMMARY_RE.match(cleaned):
            return 0
        return len(cleaned)

    status = str(payload.get("status") or "").strip().lower()
    is_failed_or_cancelled = status in {"cancelled", "canceled", "queued", "failed", "error"}

    if not is_failed_or_cancelled:
        for key in ("final_text", "output", "text", "result_text"):
            total_chars += _is_meaningful(payload.get(key))

    live = payload.get("live_output")
    if not is_failed_or_cancelled:
        if isinstance(live, str):
            total_chars += _is_meaningful(live)
        elif isinstance(live, dict):
            for val in live.values():
                total_chars += _is_meaningful(val)

    summary = payload.get("summary")
    if not is_failed_or_cancelled:
        total_chars += _is_meaningful(summary)

    for list_key in ("items", "latest_items", "timeline", "recent_items"):
        items = payload.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            item_status = str(item.get("status") or "").strip().lower()
            if kind in {"user_goal", "steering"}:
                continue
            if kind == "summary" and item_status in {"failed", "cancelled", "canceled", "error"}:
                continue
            total_chars += _is_meaningful(item.get("text"))
            res = item.get("result")
            if isinstance(res, dict):
                for rk in ("output", "summary", "text", "diff_stat", "stdout"):
                    total_chars += _is_meaningful(res.get(rk))

    return (total_chars > 0, total_chars)


@dataclass
class AttemptNode:
    """Single tool-call outcome recorded in a turn's ``TurnOutcomeLedger``."""

    call_id: str
    tool: str
    target_key: str
    intent_class: IntentClass
    outcome: AttemptOutcome
    goal_verified: bool | None = None
    superseded_by: str | None = None
    reason: str = ""
    detail: str = ""
    unknown_tool: bool = False
    is_mutating: bool = False
    step_index: int = 0
    raw_command: str = ""


@dataclass
class SpawnedRunProvenance:
    """Tracks lifecycle and output provenance for a Harness subagent spawned in this turn."""

    run_id: str
    adapter: str
    goal: str = ""
    status: str = "running"
    stopped_by_commander: bool = False
    output_observed: bool = False
    output_chars: int = 0
    last_read_status: str = ""
    summary: str = ""


class TurnOutcomeLedger:
    """Per-turn recovery-aware outcome ledger and subagent provenance tracker."""

    def __init__(self) -> None:
        self.nodes: list[AttemptNode] = []
        self.spawned_runs: dict[str, SpawnedRunProvenance] = {}
        self._step_counter: int = 0
        self._shell_file_recoveries: list[tuple[int, str, str]] = []  # (step, call_id, command)
        self._browser_launch_recoveries: list[tuple[int, str, str]] = []  # (step, call_id, target)

    def record_attempt(
        self,
        *,
        call_id: str,
        tool: str,
        arguments: dict[str, Any] | None,
        raw_result: Any = None,
        outcome: AttemptOutcome,
        goal_verified: bool | None = None,
        reason: str = "",
        detail: str = "",
        unknown_tool: bool = False,
        is_mutating: bool = False,
    ) -> AttemptNode:
        """Record a tool execution attempt and apply strict recovery supersession rules."""
        self._step_counter += 1
        step_idx = self._step_counter
        args = arguments or {}
        intent = classify_attempt_intent(tool, args)
        target_key = extract_attempt_target_key(tool, args, raw_result)
        raw_cmd = (
            str(args.get("command") or "")
            if tool.strip().lower()
            in {
                "run_shell_command",
                "run_command",
                "execute_command",
                "shell",
                "powershell",
            }
            else ""
        )

        node = AttemptNode(
            call_id=call_id or f"step-{step_idx}",
            tool=tool,
            target_key=target_key,
            intent_class=intent,
            outcome=outcome,
            goal_verified=goal_verified,
            reason=reason,
            detail=detail,
            unknown_tool=unknown_tool,
            is_mutating=is_mutating,
            step_index=step_idx,
            raw_command=raw_cmd,
        )
        self.nodes.append(node)

        # Track Harness subagent provenance across spawn / read / stop calls.
        self._update_subagent_provenance(tool, args, raw_result, outcome)

        # Only successful, non-unverified calls can record recoveries or supersede prior failures.
        if outcome == "succeeded" and goal_verified is not False:
            if intent == "command_exec" and raw_cmd:
                self._shell_file_recoveries.append((step_idx, node.call_id, raw_cmd))
            if intent == "browser_render" and tool.strip().lower() in {
                "run_shell_command",
                "run_command",
                "execute_command",
                "shell",
                "powershell",
            }:
                self._browser_launch_recoveries.append(
                    (step_idx, node.call_id, raw_cmd or target_key)
                )
            elif intent == "app_launch" and any(
                b in target_key for b in ("chrome", "edge", "msedge", "firefox", "brave", "browser")
            ):
                self._browser_launch_recoveries.append((step_idx, node.call_id, target_key))

            self._apply_supersession(node)

        return node

    def _update_subagent_provenance(
        self,
        tool: str,
        args: dict[str, Any],
        raw_result: Any,
        outcome: AttemptOutcome,
    ) -> None:
        norm = (tool or "").strip().lower()
        data = raw_result if isinstance(raw_result, dict) else {}

        if norm == "harness_spawn_agent" and outcome == "succeeded" and data.get("ok") is True:
            rid = str(data.get("run_id") or "").strip()
            if rid:
                self.spawned_runs[rid] = SpawnedRunProvenance(
                    run_id=rid,
                    adapter=str(data.get("adapter") or args.get("adapter") or "clea_local"),
                    goal=str(args.get("goal") or ""),
                    status=str(data.get("status") or "running").strip().lower() or "running",
                    summary=str(data.get("summary") or ""),
                )
        elif norm == "harness_read_agent" and outcome == "succeeded" and data.get("ok") is True:
            rid = str(data.get("run_id") or args.get("run_id") or "").strip()
            if rid:
                prov = self.spawned_runs.get(rid)
                if prov is None:
                    prov = SpawnedRunProvenance(
                        run_id=rid,
                        adapter=str(data.get("adapter") or "unknown"),
                    )
                    self.spawned_runs[rid] = prov
                st = str(data.get("status") or "").strip().lower()
                if st:
                    prov.last_read_status = st
                    if not prov.stopped_by_commander or st == "succeeded":
                        prov.status = st
                observed, chars = _has_substantive_agent_output(data)
                if observed:
                    prov.output_observed = True
                    prov.output_chars = max(prov.output_chars, chars)
                if isinstance(data.get("summary"), str) and data["summary"].strip():
                    prov.summary = data["summary"].strip()
        elif norm == "harness_spawn_batch" and outcome == "succeeded":
            batch_agents = data.get("agents")
            if isinstance(batch_agents, list):
                for entry in batch_agents:
                    if not isinstance(entry, dict) or not entry.get("ok"):
                        continue
                    rid = str(entry.get("run_id") or "").strip()
                    if not rid:
                        continue
                    st = str(entry.get("status") or "running").strip().lower() or "running"
                    prov = SpawnedRunProvenance(
                        run_id=rid,
                        adapter=str(entry.get("adapter") or "antigravity"),
                        goal=str(entry.get("goal") or entry.get("title") or ""),
                        status=st,
                        summary=str(entry.get("summary") or entry.get("final_text") or ""),
                    )
                    if data.get("waited"):
                        prov.last_read_status = st
                        observed, chars = _has_substantive_agent_output(entry)
                        if observed:
                            prov.output_observed = True
                            prov.output_chars = max(prov.output_chars, chars)
                    self.spawned_runs[rid] = prov
        elif norm == "harness_wait_agents" and outcome == "succeeded" and data.get("ok") is True:
            wait_results = data.get("results")
            if isinstance(wait_results, list):
                for entry in wait_results:
                    if not isinstance(entry, dict):
                        continue
                    rid = str(entry.get("run_id") or "").strip()
                    if not rid:
                        continue
                    prov = self.spawned_runs.get(rid)
                    if prov is None:
                        prov = SpawnedRunProvenance(
                            run_id=rid,
                            adapter=str(entry.get("adapter") or "unknown"),
                        )
                        self.spawned_runs[rid] = prov
                    st = str(entry.get("status") or "").strip().lower()
                    if st:
                        prov.last_read_status = st
                        if not prov.stopped_by_commander or st == "succeeded":
                            prov.status = st
                    observed, chars = _has_substantive_agent_output(entry)
                    if observed:
                        prov.output_observed = True
                        prov.output_chars = max(prov.output_chars, chars)
                    text_val = entry.get("final_text") or entry.get("summary")
                    if isinstance(text_val, str) and text_val.strip():
                        prov.summary = text_val.strip()
        elif norm == "harness_stop_agent" and outcome == "succeeded":
            rid = str(data.get("run_id") or args.get("run_id") or "").strip()
            if rid:
                prov = self.spawned_runs.get(rid)
                if prov is None:
                    prov = SpawnedRunProvenance(run_id=rid, adapter="unknown")
                    self.spawned_runs[rid] = prov
                prov.stopped_by_commander = True
                if not prov.output_observed:
                    prov.status = "cancelled"

    def _apply_supersession(self, success_node: AttemptNode) -> None:
        """Mark earlier failed/unverified nodes superseded when *success_node* resolves them."""
        for prev in self.nodes:
            if prev is success_node or prev.superseded_by is not None:
                continue
            if prev.outcome == "succeeded" and prev.goal_verified is not False:
                continue

            # Rule 1: Unknown tool mistakes are superseded by any later verified mutating success.
            if prev.unknown_tool and success_node.is_mutating:
                prev.superseded_by = success_node.call_id
                continue

            # Rule 1b: Recoverable adapter_unavailable spawn failure is superseded when
            # the model pivots to either another agent spawn OR a direct tool.
            if (
                prev.intent_class == "agent_spawn"
                and "adapter_unavailable" in (prev.reason or "").lower()
                and success_node.intent_class
                in {
                    "agent_spawn",
                    "file_write",
                    "file_read",
                    "command_exec",
                    "browser_render",
                    "visual_verify",
                    "ui_interact",
                }
            ):
                prev.superseded_by = success_node.call_id
                continue

            # Rule 2: File read NEVER supersedes visual_verify or browser_render!
            if success_node.intent_class == "file_read" and prev.intent_class in {
                "visual_verify",
                "browser_render",
            }:
                continue

            # Rule 3: File write recovery via shell command + read_file verification
            # (e.g., write_file WinError 5 -> run_shell_command + read_file verified).
            if prev.intent_class == "file_write" and success_node.intent_class == "file_read":
                if _targets_match(prev.target_key, success_node.target_key):
                    had_shell_recovery = any(
                        s_step > prev.step_index
                        and _shell_mentions_target(s_cmd, prev.target_key)
                        and bool(_SHELL_FILE_MUTATE_RE.search(s_cmd))
                        for s_step, _s_id, s_cmd in self._shell_file_recoveries
                    )
                    if had_shell_recovery:
                        prev.superseded_by = success_node.call_id
                continue

            # Rule 4: Browser render recovery via start chrome / app launch + visual_verify
            # (e.g., open_url file:// -> start chrome + inspect_screen verified).
            if (
                prev.intent_class == "browser_render"
                and success_node.intent_class == "visual_verify"
            ):
                had_browser_launch = any(
                    b_step > prev.step_index
                    for b_step, _b_id, _b_tgt in self._browser_launch_recoveries
                )
                if had_browser_launch:
                    prev.superseded_by = success_node.call_id
                continue

            # Rule 5: Same intent class supersession.
            if prev.intent_class == success_node.intent_class:
                if prev.intent_class == "file_write":
                    if _targets_match(prev.target_key, success_node.target_key):
                        prev.superseded_by = success_node.call_id
                elif prev.intent_class == "browser_render":
                    # Direct open_url/browser_snapshot retry on same target supersedes;
                    # raw shell launch alone requires visual_verify unless target is same
                    # direct browser tool.
                    is_shell_launch = success_node.tool.strip().lower() in {
                        "run_shell_command",
                        "run_command",
                        "execute_command",
                        "shell",
                        "powershell",
                    }
                    if not is_shell_launch and (
                        _targets_match(prev.target_key, success_node.target_key)
                        or success_node.tool.strip().lower() == "browser_snapshot"
                    ):
                        prev.superseded_by = success_node.call_id
                elif prev.intent_class == "visual_verify":
                    prev.superseded_by = success_node.call_id
                elif prev.intent_class == "ui_interact":
                    prev.superseded_by = success_node.call_id
                elif prev.intent_class == "agent_spawn":
                    prev.superseded_by = success_node.call_id
                elif prev.intent_class in {"app_launch", "system_mutate", "command_exec"}:
                    if (
                        prev.tool.strip().lower() == success_node.tool.strip().lower()
                        or _targets_match(prev.target_key, success_node.target_key)
                    ):
                        prev.superseded_by = success_node.call_id

    def unrecovered_failures(self, *, mutating_only: bool = False) -> list[AttemptNode]:
        """Return active failed/unverified attempts that were NOT superseded by a recovery."""
        out: list[AttemptNode] = []
        for node in self.nodes:
            if node.superseded_by is not None:
                continue
            if node.outcome == "succeeded" and node.goal_verified is not False:
                continue
            if (
                mutating_only
                and not node.is_mutating
                and node.intent_class
                not in {
                    "file_write",
                    "browser_render",
                    "visual_verify",
                    "app_launch",
                    "ui_interact",
                    "agent_spawn",
                    "system_mutate",
                }
            ):
                continue
            out.append(node)
        return out

    def recovered_nodes(self) -> list[AttemptNode]:
        """Return failed attempts that were cleanly superseded by a later verified recovery."""
        return [n for n in self.nodes if n.superseded_by is not None]

    def subagent_provenance_failed(self) -> bool:
        """Return True when spawned Harness runs were killed/failed with 0 observed output."""
        if not self.spawned_runs:
            return False
        runs = list(self.spawned_runs.values())
        any_real_output = any(r.output_observed for r in runs)
        if any_real_output:
            return False
        # Every spawned agent produced 0 observed output; fail provenance if any was
        # stopped/cancelled/failed (e.g. Commander killed spawned agents with 0 output).
        any_killed_or_failed = any(
            r.stopped_by_commander or r.status in {"cancelled", "canceled", "failed"} for r in runs
        )
        return any_killed_or_failed

    def unverified_subagent_reason(self) -> str | None:
        if not self.subagent_provenance_failed():
            return None
        stopped_ids = [
            f"{r.run_id[:8]} ({r.adapter}, status={r.status}, output=0)"
            for r in self.spawned_runs.values()
        ]
        return (
            "Could not verify gathered results because the spawned agent run(s) "
            f"[{', '.join(stopped_ids)}] were stopped or ended without producing any observed "
            "output."
        )

    def effective_goal_verified(self) -> bool | None:
        """Compute turn-level verification status from active failures and provenance."""
        if self.subagent_provenance_failed():
            return False
        if self.unrecovered_failures(mutating_only=True):
            return False
        if any(n.outcome == "succeeded" and n.goal_verified is True for n in self.nodes):
            return True
        if self.recovered_nodes():
            return True
        return None


_UNVERIFIED_CLAIM_PREFIX_RE = re.compile(
    r"^\s*(?:done\b|completed\b(?!\s+0\b)|all\s+set\b|succeeded\b|successfully\b)",
    re.IGNORECASE,
)

_UNVERIFIED_MID_SENTENCE_CLAIM_RE = re.compile(
    r"\b(?:"
    r"here\s+(?:are|is)\s+(?:the\s+)?(?:results?|findings?|summary|report|output|analysis|files?)|"
    r"(?:i|we)\s+(?:have\s+|'ve\s+)?(?:gathered|collected|compiled|verified|confirmed|"
    r"completed|finished|written|updated|created|saved|opened|rendered|fixed|resolved)\b|"
    r"(?:i|we)\s+(?:found|discovered|determined|concluded)\s+that\b|"
    r"(?:has|have)\s+been\s+(?:written|updated|created|saved|opened|rendered|fixed|resolved|"
    r"completed|verified)\b|"
    r"is\s+now\s+(?:open|opened|saved|updated|written|ready|fixed|rendered|verified)\b|"
    r"(?:the\s+)?(?:agents?|subagents?|workers?)\s+(?:have\s+)?(?:completed|finished|found|"
    r"returned|reported|gathered|analyzed|produced)|"
    r"based\s+on\s+(?:the\s+)?(?:agents?|subagents?)(?:'s|s')?\s+(?:results?|findings?|output|analysis)|"
    r"summary\s+of\s+(?:the\s+)?(?:results?|findings?)|"
    r"successfully\s+(?:completed|finished|written|updated|created|saved|opened|rendered|"
    r"verified|gathered|executed|clicked|snapped|fixed)|"
    r"all\s+(?:tasks?|steps?|checks?|agents?)\s+(?:are\s+|were\s+)?(?:completed|finished|done|verified)|"
    r"everything\s+(?:is\s+|was\s+)?(?:ready|done|complete|completed|verified|working)"
    r")\b",
    re.IGNORECASE,
)

_HONEST_NON_SUCCESS_RE = re.compile(
    r"\b(?:could\s+not|couldn't|cannot|can't|unable\s+to|failed|failure|incomplete|"
    r"not\s+verified|unverified|did\s+not\s+(?:complete|succeed|verify|produce|return|finish)|"
    r"didn't\s+(?:complete|succeed|verify|produce|return|finish)|"
    r"no\s+(?:observed\s+)?(?:output|results?)|0\s+output|zero\s+output|"
    r"completed\s+0\s+of|aborted|interrupted|focus\s+lost|stopped\s+without|"
    r"do\s+not\s+have\s+(?:the\s+)?results?|don't\s+have\s+(?:the\s+)?results?)\b",
    re.IGNORECASE,
)


def looks_like_unverified_success_claim(
    text: str,
    *,
    strict_provenance: bool = False,
) -> bool:
    """Return True if *text* asserts success or gathered results when verification failed."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if _UNVERIFIED_CLAIM_PREFIX_RE.search(cleaned):
        return True
    claim_matches = list(_UNVERIFIED_MID_SENTENCE_CLAIM_RE.finditer(cleaned))
    if not claim_matches:
        return False
    if strict_provenance:
        # Even if the text mentions "stopped" or "failed" elsewhere, asserting gathered
        # results when spawned agents returned 0 output must be blocked.
        return True
    honest_matches = list(_HONEST_NON_SUCCESS_RE.finditer(cleaned))
    if not honest_matches:
        return True
    # Catch contradictory replies like "open_url failed, so I have verified the page renders!"
    # where an affirmative success/verification claim follows the last failure acknowledgment.
    last_honest_end = honest_matches[-1].end()
    return any(m.start() >= last_honest_end for m in claim_matches)


class HonestOutcomeGateHook:
    """on_run_complete: ledger- & provenance-aware gate preventing false success claims."""

    name = "HonestOutcomeGateHook"

    def __call__(self, ctx: HookContext) -> None:
        ledger = ctx.outcome_ledger
        provenance_failed = bool(ledger is not None and ledger.subagent_provenance_failed())
        unrecovered = ledger.unrecovered_failures(mutating_only=True) if ledger is not None else []

        if provenance_failed:
            ctx.goal_verified = False
        elif unrecovered:
            ctx.goal_verified = False
        elif ledger is not None and ledger.recovered_nodes() and ctx.goal_verified is None:
            ctx.goal_verified = True

        if ctx.goal_verified is not False:
            return

        summary = ctx.summary or ""
        if provenance_failed:
            if looks_like_unverified_success_claim(summary, strict_provenance=True) or not bool(
                _HONEST_NON_SUCCESS_RE.search(summary)
            ):
                assert ledger is not None
                ctx.summary = (
                    ledger.unverified_subagent_reason()
                    or "Could not verify gathered results because spawned agents had no output."
                )
            return

        if looks_like_unverified_success_claim(summary, strict_provenance=False):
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
