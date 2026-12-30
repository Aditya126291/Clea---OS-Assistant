"""HarnessEngine orchestrating durable, concurrent, replayable agent runs."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from clea.config import load_harness_max_steps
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
    VerificationHonestyHook,
)
from clea.core.policy import (
    InteractionMode,
    RuntimePermissionMode,
    RuntimePolicyEngine,
    ToolEffect,
)
from clea.core.protocol import (
    ApprovalDecision,
    ApprovalReason,
    HarnessAdapterId,
    HarnessAdapterInfo,
    HarnessApprovalRequestedData,
    HarnessApprovalRequestedEvent,
    HarnessApprovalResolvedData,
    HarnessApprovalResolvedEvent,
    HarnessApprovalScope,
    HarnessAttachment,
    HarnessCheckpointCapturedData,
    HarnessCheckpointCapturedEvent,
    HarnessCheckpointDiffResult,
    HarnessCheckpointItem,
    HarnessCheckpointRollbackResult,
    HarnessCommandOutputData,
    HarnessCommandOutputEvent,
    HarnessEffortLevel,
    HarnessGoalMode,
    HarnessInteractionMode,
    HarnessItemDeltaData,
    HarnessItemDeltaEvent,
    HarnessItemKind,
    HarnessItemUpdatedData,
    HarnessItemUpdatedEvent,
    HarnessModelRoute,
    HarnessPermissionMode,
    HarnessProject,
    HarnessRunCreateParams,
    HarnessRunDeletedData,
    HarnessRunDeletedEvent,
    HarnessRunHistoryPageResult,
    HarnessRunSnapshotResult,
    HarnessRunStatus,
    HarnessRunSummary,
    HarnessRunUpdatedData,
    HarnessRunUpdatedEvent,
    HarnessShellSnapshotResult,
    HarnessTimelineItem,
    HarnessTokenBudget,
    RiskTier,
    TaskProgressData,
    TaskRunResult,
    VerificationScope,
    new_id,
)
from clea.core.router import (
    CloudBudgetTracker,
    ModelRouter,
    estimate_wire_request_tokens,
    scoped_model_route,
)
from clea.core.task_planner import TaskPlanner
from clea.harness.checkpoints import CheckpointService
from clea.harness.cli_runner import (
    CliRunCallbacks,
    CliToolEvent,
    CliUsage,
    ExternalCliAdapterId,
    SpawnProcessFn,
    WarmAgySession,
    WhichFn,
    discover_cli_adapters,
    format_prompt_with_attachments,
    format_ssh_workspace_uri,
    get_adapter_descriptor,
    is_external_cli_adapter,
    is_ssh_workspace_uri,
    parse_ssh_workspace_uri,
    run_cli_adapter,
)
from clea.harness.coalescer import DEFAULT_DELTA_FLUSH_INTERVAL_S, DeltaCoalescer
from clea.harness.output_hub import CommandOutputHub, OutputStream
from clea.harness.store import HarnessEventStore
from clea.mcp.host import McpClientHost
from clea.providers.base import LLMProvider, Message, StreamChunk, TokenUsage
from clea.tools.registry import (
    AuditLogger,
    ToolDefinition,
    ToolRegistry,
    _sanitize_audit_arguments,
    _sanitize_audit_string,
    _sanitize_audit_value,
)

logger = logging.getLogger(__name__)

EventCallback = Callable[[Any], Awaitable[None] | None]
CancelInflightCallback = Callable[[str], Awaitable[None] | None]

DEFAULT_APPROVAL_TIMEOUT_S = 120.0

_BROWSER_TOOLS: frozenset[str] = frozenset({"open_url", "browser_snapshot", "browser_act"})
_UIA_TOOLS: frozenset[str] = frozenset(
    {"ui_snapshot", "ui_act", "ui_batch", "gui_action", "click_ui_element", "inspect_ui_elements"}
)
_VISION_TOOLS: frozenset[str] = frozenset({"locate_visual_target", "inspect_screen"})
_FILE_TOOLS: frozenset[str] = frozenset(
    {"manage_file", "search_files", "read_document", "read_file", "list_directory"}
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _effect_to_risk_tier(effect: ToolEffect) -> RiskTier:
    if effect == "destructive":
        return "destructive"
    if effect == "read_only":
        return "read_only"
    if effect == "command_exec":
        return "reversible"
    return "reversible"


def _classify_item_kind(tool_name: str, arguments: dict[str, Any]) -> HarnessItemKind:
    norm = (tool_name or "").strip().lower()
    if norm in _BROWSER_TOOLS:
        return "browser_action"
    if norm in _VISION_TOOLS:
        return "visual_ground"
    if norm in _UIA_TOOLS:
        return "uia_action"
    if norm in {"write_file", "edit_file"}:
        return "file_diff"
    if norm == "manage_file" and str(arguments.get("action") or "").lower() in {
        "write",
        "edit",
        "create",
        "append",
        "replace",
    }:
        return "file_diff"
    if norm in {"run_shell_command", "run_command", "execute_command", "shell", "powershell"}:
        return "command"
    if norm in _FILE_TOOLS:
        return "tool_call"
    return "tool_call"


def _dict_to_run_summary(raw: dict[str, Any]) -> HarnessRunSummary:
    return HarnessRunSummary.model_validate(raw)


def _dict_to_timeline_item(raw: dict[str, Any]) -> HarnessTimelineItem:
    return HarnessTimelineItem.model_validate(raw)


_VALID_VERIFICATION_SCOPES: frozenset[str] = frozenset(
    {
        "dispatch_only",
        "window_focus",
        "window_layout",
        "media_session",
        "ui_element_delta",
        "in_app_view",
        "browser_dom",
        "mcp",
        "text_response",
    }
)
_SETTLED_RUN_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "cancelled", "paused", "awaiting_plan"}
)
_MAX_WAIT_FINAL_TEXT_CHARS = 4_000


def _canonical_call_key(tool_name: str, arguments: dict[str, Any] | None) -> tuple[str, str]:
    """Return a deterministic ``(tool_name, args_sha256)`` key binding an approval to exact args."""
    payload = json.dumps(arguments or {}, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return (tool_name, digest)


_LOCAL_UNREACHABLE_MARKERS: tuple[str, ...] = (
    "local planner endpoint unreachable",
    "endpoint unreachable",
    "connection refused",
    "failed to connect",
    "connecterror",
    "ensure ollama is running",
    "actively refused",
    "cooldown_offline",
    "ollama_offline",
)


def _is_local_provider_unreachable(
    result: Any = None,
    exc: BaseException | None = None,
) -> bool:
    """Return True if a local planner failed before any step due to an unreachable endpoint."""
    if exc is not None:
        if isinstance(exc, ConnectionError):
            return True
        msg = str(exc).lower()
        return any(marker in msg for marker in _LOCAL_UNREACHABLE_MARKERS)
    if result is None:
        return False
    if getattr(result, "status", None) != "failed":
        return False
    if int(getattr(result, "steps_taken", 0) or 0) > 0:
        return False
    combined = (
        f"{getattr(result, 'error', '') or ''} {getattr(result, 'summary', '') or ''}".lower()
    )
    return any(marker in combined for marker in _LOCAL_UNREACHABLE_MARKERS)


class _MeteredProvider(LLMProvider):
    """Wraps an ``LLMProvider`` to enforce shared cloud budget caps and report per-hop usage."""

    def __init__(
        self,
        inner: LLMProvider,
        on_usage: Callable[[TokenUsage], Awaitable[None] | None],
        *,
        budget_tracker: CloudBudgetTracker | None = None,
        run_id: str = "",
        is_cloud: bool = False,
    ) -> None:
        self._inner = inner
        self._on_usage = on_usage
        self._budget_tracker = budget_tracker
        self._run_id = run_id
        self._is_cloud = is_cloud
        self.provider_name = getattr(inner, "provider_name", "unknown")
        self.compact_tool_schemas = getattr(inner, "compact_tool_schemas", False)

    @property
    def model_name(self) -> str:
        return self._inner.model_name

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
        if self._is_cloud and self._budget_tracker is not None and self._run_id:
            est_in = estimate_wire_request_tokens(
                system_prompt=system_prompt,
                messages=messages,
                tools=tools,
                provider=self._inner,
            )
            allowed, soft_warn, block_reason = self._budget_tracker.check(
                self._run_id,
                estimated_input_tokens=est_in,
            )
            if soft_warn and allowed:
                logger.warning(
                    "harness_cloud_budget_warning run_id=%s est_input_tokens=%d",
                    self._run_id,
                    est_in,
                )
            if not allowed:
                raise RuntimeError(block_reason or "Cloud token budget exceeded.")

        extra_kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(self._inner.stream_turn)
            accepts_var_kw = any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            for k, v in (
                ("response_format", response_format),
                ("thinking_level", thinking_level),
                ("reasoning_effort", reasoning_effort),
                ("max_output_tokens", max_output_tokens),
            ):
                if v is not None and (accepts_var_kw or k in sig.parameters):
                    extra_kwargs[k] = v
        except (TypeError, ValueError):
            pass

        async for chunk in self._inner.stream_turn(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            **extra_kwargs,
        ):
            if chunk.type == "done" and chunk.usage is not None:
                res = self._on_usage(chunk.usage)
                if inspect.isawaitable(res):
                    await res
            yield chunk


class _FailClosedProvider(LLMProvider):
    """Prevents ``TaskPlanner`` from falling back to ``build_planner_provider()``."""

    provider_name = "unavailable"
    compact_tool_schemas = False

    def __init__(self, reason: str) -> None:
        self._reason = reason

    @property
    def model_name(self) -> str:
        return "unavailable"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
    ) -> AsyncIterator[StreamChunk]:
        raise RuntimeError(self._reason)
        if False:  # pragma: no cover
            yield StreamChunk(type="done")


@dataclass
class _PendingApproval:
    approval_id: str
    item_id: str
    tool: str
    arguments: dict[str, Any]
    risk_level: RiskTier
    timeout_seconds: float
    reason: str
    future: asyncio.Future[ApprovalDecision]
    effective_effect: ToolEffect = "os_mutate"
    inside_workspace: bool | None = None
    created_at: str = field(default_factory=_utc_now_iso)
    resolving: bool = False


@dataclass
class _ActiveRun:
    run_id: str
    goal: str
    max_steps: int
    interaction_mode: InteractionMode
    permission_mode: RuntimePermissionMode
    model_route: HarnessModelRoute
    workspace_root: Path | None
    workspace_path_str: str | None = None
    ssh_host: str | None = None
    remote_path: str | None = None
    planner: TaskPlanner | None = None
    adapter: HarnessAdapterId = "clea_local"
    active_model: str | None = None
    effort: HarnessEffortLevel | None = None
    json_schema: dict[str, Any] | str | None = None
    goal_mode: HarnessGoalMode = "auto"
    cli_session_id: str | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)
    provider_route: str = "local"
    task: asyncio.Task[None] | None = None
    cancel_event: asyncio.Event | None = None
    pending_approvals: dict[str, _PendingApproval] = field(default_factory=dict)
    approved_once_grants: dict[tuple[str, str], int] = field(default_factory=dict)
    approved_workspace_tools: set[str] = field(default_factory=set)
    proposed_plan: list[dict[str, Any]] = field(default_factory=list)
    artifacts: dict[str, Any] = field(default_factory=dict)
    queued_steering: list[str] = field(default_factory=list)
    queued_cli_turns: list[tuple[str, list[dict[str, Any]]]] = field(default_factory=list)
    plan_item_id: str | None = None
    cancel_requested: bool = False
    cancel_reason: str = "user_cancelled"
    steps_taken: int = 0
    step_offset: int = 0
    turn_step_budget: int | None = None
    last_verification_scope: VerificationScope = "dispatch_only"
    baseline_ref: str | None = None
    turn_index: int = 0
    checkpoint_captured_this_turn: bool = False
    external_on_progress: Callable[[TaskProgressData], Awaitable[None] | None] | None = None


def _normalize_attachments_list(
    attachments: list[HarnessAttachment] | list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not attachments:
        return []
    out: list[dict[str, Any]] = []
    for item in attachments:
        if hasattr(item, "model_dump"):
            out.append(item.model_dump(mode="json"))
        elif isinstance(item, dict):
            out.append(dict(item))
    return out


class HarnessEngine:
    """Orchestrates concurrent durable Harness runs backed by ``HarnessEventStore``."""

    def __init__(
        self,
        *,
        store: HarnessEventStore,
        registry: ToolRegistry,
        mcp_host: McpClientHost | None = None,
        local_provider: LLMProvider | None = None,
        cloud_provider: LLMProvider | None = None,
        policy_engine: RuntimePolicyEngine | None = None,
        model_router: ModelRouter | None = None,
        checkpoint_service: CheckpointService | None = None,
        audit_logger: AuditLogger | None = None,
        on_event: EventCallback | None = None,
        on_cancel_inflight: CancelInflightCallback | None = None,
        approval_timeout: float = DEFAULT_APPROVAL_TIMEOUT_S,
        delta_flush_interval_s: float = DEFAULT_DELTA_FLUSH_INTERVAL_S,
        cli_spawn_process: SpawnProcessFn | None = None,
        cli_which: WhichFn | None = None,
        cli_platform: str | None = None,
        warm_agy_idle_ttl_s: float | None = None,
    ) -> None:
        self.store = store
        self._registry = registry
        self._mcp_host = mcp_host
        self._local_provider = local_provider
        self._cloud_provider = cloud_provider
        self.policy_engine = policy_engine or RuntimePolicyEngine(
            default_interaction_mode=InteractionMode.EXECUTE,
            default_permission_mode=RuntimePermissionMode.SUPERVISED,
        )
        self.model_router = model_router or ModelRouter.from_env()
        self.checkpoint_service = checkpoint_service or CheckpointService(store=self.store)
        self._audit = audit_logger
        self._on_event = on_event
        self._on_cancel_inflight = on_cancel_inflight
        self._approval_timeout = max(0.05, float(approval_timeout))
        self._cli_spawn_process = cli_spawn_process
        self._cli_which = cli_which
        self._cli_platform = cli_platform
        self._warm_agy_idle_ttl_s = warm_agy_idle_ttl_s
        self._runs: dict[str, _ActiveRun] = {}
        self._warm_agy_sessions: dict[str, WarmAgySession] = {}
        self._run_settled_events: dict[str, asyncio.Event] = {}
        self._artifacts_by_run: dict[str, dict[str, Any]] = {}
        self.output_hub = CommandOutputHub(on_chunk=self._emit_command_output_event)
        self.delta_coalescer = DeltaCoalescer(
            on_flush=self._emit_delta_event,
            flush_interval_s=delta_flush_interval_s,
        )

    # ------------------------------------------------------------------ events

    async def _emit(self, frame: Any) -> None:
        if self._on_event is None:
            return
        try:
            res = self._on_event(frame)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:
            logger.debug("HarnessEngine event callback error: %s", exc)

    async def _emit_command_output_event(self, payload: dict[str, Any]) -> None:
        await self._emit(
            HarnessCommandOutputEvent(
                data=HarnessCommandOutputData(
                    run_id=str(payload["run_id"]),
                    item_id=str(payload["item_id"]),
                    stream=payload["stream"],
                    chunk=str(payload["chunk"]),
                    truncated=bool(payload.get("truncated", False)),
                )
            )
        )

    async def _emit_delta_event(self, run_id: str, item_id: str, field: str, delta: str) -> None:
        run_row = self.store.get_run(run_id)
        seq = int(run_row["latest_seq"]) if run_row is not None else 0
        safe_delta = _sanitize_audit_string(delta)
        await self._emit(
            HarnessItemDeltaEvent(
                data=HarnessItemDeltaData(
                    run_id=run_id,
                    seq=seq,
                    item_id=item_id,
                    field=field,
                    delta=safe_delta,
                )
            )
        )

    def _token_budget_for_run(self, run_dict: dict[str, Any]) -> HarnessTokenBudget:
        return HarnessTokenBudget(
            input_tokens=int(run_dict.get("input_tokens") or 0),
            output_tokens=int(run_dict.get("output_tokens") or 0),
            cloud_tokens=int(run_dict.get("cloud_tokens") or 0),
            last_hop_input_tokens=int(run_dict.get("last_hop_input_tokens") or 0),
            last_hop_output_tokens=int(run_dict.get("last_hop_output_tokens") or 0),
            local_ceiling_tokens=self.model_router.local_prompt_ceiling,
            local_context_window=self.model_router.local_context_window,
        )

    def _build_run_updated_data(
        self, run_dict: dict[str, Any], *, seq: int | None = None
    ) -> HarnessRunUpdatedData:
        return HarnessRunUpdatedData(
            run_id=str(run_dict["run_id"]),
            seq=int(run_dict.get("latest_seq") or 0) if seq is None else int(seq),
            status=run_dict["status"],
            adapter=run_dict.get("adapter") or "clea_local",
            active_model=run_dict.get("active_model"),
            effort=run_dict.get("effort"),
            goal_mode=run_dict.get("goal_mode") or "auto",
            cli_session_id=run_dict.get("cli_session_id"),
            interaction_mode=run_dict["interaction_mode"],
            permission_mode=run_dict["permission_mode"],
            model_route=run_dict["model_route"],
            provider_route=str(run_dict.get("provider_route") or "local"),
            steps_taken=int(run_dict.get("steps_taken") or 0),
            max_steps=(
                int(run_dict["max_steps"])
                if run_dict.get("max_steps") is not None
                else load_harness_max_steps()
            ),
            token_budget=self._token_budget_for_run(run_dict),
            goal_verified=run_dict.get("goal_verified"),
            verification_scope=run_dict.get("verification_scope") or "dispatch_only",
            summary=str(run_dict.get("summary") or ""),
            error=run_dict.get("error"),
            updated_at=str(run_dict.get("updated_at") or _utc_now_iso()),
        )

    async def _emit_run_updated(self, run_dict: dict[str, Any], *, seq: int | None = None) -> None:
        await self._emit(
            HarnessRunUpdatedEvent(data=self._build_run_updated_data(run_dict, seq=seq))
        )

    async def _persist_and_emit_run_updated(
        self,
        run_id: str,
        run_dict: dict[str, Any],
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        payload = self._build_run_updated_data(run_dict).model_dump(mode="json")
        if extra:
            payload.update(extra)
        ev = self.store.append_event(run_id, "run_updated", payload)
        await self._emit_run_updated(run_dict, seq=int(ev["seq"]))

    async def _record_usage(
        self,
        run_id: str,
        provider_route: str,
        usage: TokenUsage,
    ) -> None:
        in_tok = max(0, int(usage.input_tokens or 0))
        out_tok = max(0, int(usage.output_tokens or 0))
        if in_tok == 0 and out_tok == 0:
            return
        run_row = self.store.get_run(run_id)
        if run_row is None:
            return
        is_cloud = provider_route == "cloud"
        cloud_add = (in_tok + out_tok) if is_cloud else 0
        if is_cloud:
            self.model_router.budget.record(
                run_id,
                input_tokens=in_tok,
                output_tokens=out_tok,
            )
        updated = self.store.update_run(
            run_id,
            input_tokens=int(run_row.get("input_tokens") or 0) + in_tok,
            output_tokens=int(run_row.get("output_tokens") or 0) + out_tok,
            cloud_tokens=int(run_row.get("cloud_tokens") or 0) + cloud_add,
            last_hop_input_tokens=in_tok,
            last_hop_output_tokens=out_tok,
        )
        if updated is not None:
            await self._emit_run_updated(updated)

    async def _persist_and_emit_item(
        self,
        run_id: str,
        item: HarnessTimelineItem,
    ) -> HarnessTimelineItem:
        now = _utc_now_iso()
        item_data = item.model_copy(
            update={
                "created_at": item.created_at or now,
                "updated_at": now,
            }
        )
        ev = self.store.append_event(
            run_id,
            "item_updated",
            item_data.model_dump(mode="json"),
            item_id=item_data.item_id,
            occurred_at=now,
        )
        persisted = item_data.model_copy(update={"seq": int(ev["seq"])})
        await self._emit(
            HarnessItemUpdatedEvent(
                data=HarnessItemUpdatedData(
                    run_id=run_id,
                    seq=int(ev["seq"]),
                    item=persisted,
                )
            )
        )
        return persisted

    def push_delta(self, run_id: str, item_id: str, field: str, delta: str) -> None:
        """Buffer a streaming text/reasoning/plan delta through the 50 ms ``DeltaCoalescer``."""
        self.delta_coalescer.push(run_id, item_id, field, delta)

    async def emit_command_output(
        self,
        run_id: str,
        item_id: str,
        stream: OutputStream,
        chunk: str,
    ) -> dict[str, Any]:
        """Append ephemeral stdout/stderr output and broadcast ``harness.command_output``."""
        return await self.output_hub.append(run_id, item_id, stream, chunk)

    async def finish_command_output(
        self,
        run_id: str,
        item_id: str,
        *,
        title: str = "Command output",
        exit_code: int | None = 0,
    ) -> HarnessTimelineItem:
        """Persist bounded (<= 64 KiB) line-aligned tail into ``harness_events`` on finish."""
        tail_text, truncated = self.output_hub.finalize_tail(run_id, item_id, clear=True)
        status = "completed" if (exit_code is None or exit_code == 0) else "failed"
        item = HarnessTimelineItem(
            item_id=item_id,
            kind="command",
            status=status,
            title=title,
            text=tail_text,
            result={"exit_code": exit_code, "truncated": truncated},
        )
        return await self._persist_and_emit_item(run_id, item)

    # ------------------------------------------------------------------ lifecycle & snapshots

    def reconcile_startup(self, reason: str = "Interrupted by daemon shutdown") -> list[str]:
        """Transition orphaned ``running`` / ``awaiting_approval`` runs to ``failed``."""
        return self.store.reconcile_orphaned_running(reason=reason)

    def list_projects(self) -> list[HarnessProject]:
        """Return saved Harness project workspaces ordered by recency."""
        return [HarnessProject.model_validate(p) for p in self.store.list_projects()]

    def add_project(self, path: str, *, name: str | None = None) -> HarnessProject:
        """Validate a local directory or SSH workspace URI and persist it as a Harness project."""
        cleaned = (path or "").strip()
        if not cleaned:
            raise ValueError("Project path must not be empty.")
        if is_ssh_workspace_uri(cleaned):
            host, remote_path = parse_ssh_workspace_uri(cleaned)
            canonical = format_ssh_workspace_uri(host, remote_path or None)
            row = self.store.upsert_project(canonical, name=name)
            return HarnessProject.model_validate(row)
        resolved = Path(cleaned).expanduser().resolve()
        if not resolved.exists():
            raise ValueError(f"Project directory does not exist: {resolved}")
        if not resolved.is_dir():
            raise ValueError(f"Project path is not a directory: {resolved}")
        row = self.store.upsert_project(str(resolved), name=name)
        return HarnessProject.model_validate(row)

    def remove_project(self, project_id: str) -> bool:
        """Delete a saved Harness project by ``project_id``."""
        return self.store.remove_project(project_id)

    def list_adapters(self) -> list[HarnessAdapterInfo]:
        """Discover installed external CLI adapters plus built-in ``clea_local``."""
        raw = discover_cli_adapters(which=self._cli_which, platform=self._cli_platform)
        return [HarnessAdapterInfo.model_validate(item) for item in raw]

    def resolve_default_adapter(self) -> HarnessAdapterId:
        """Select local ``antigravity`` by default when healthy on PATH, else ``clea_local``.

        ``antigravity_ssh`` is strictly opt-in and never selected automatically.
        """
        for info in self.list_adapters():
            if info.adapter == "antigravity" and info.available:
                return "antigravity"
        return "clea_local"

    def _mark_run_active_for_waiters(self, run_id: str) -> None:
        ev = self._run_settled_events.get(run_id)
        if ev is None:
            ev = asyncio.Event()
            self._run_settled_events[run_id] = ev
        else:
            ev.clear()

    def _signal_run_settled(self, run_id: str) -> None:
        ev = self._run_settled_events.get(run_id)
        if ev is None:
            ev = asyncio.Event()
            self._run_settled_events[run_id] = ev
        ev.set()

    def _is_run_settled(self, run_id: str) -> bool:
        row = self.store.get_run(run_id)
        if row is None:
            return True
        status = str(row.get("status") or "")
        if status in _SETTLED_RUN_STATUSES:
            active = self._runs.get(run_id)
            if active is None or active.task is None or active.task.done():
                return True
        return False

    def build_run_wait_outcome(self, run_id: str) -> dict[str, Any]:
        """Build a compact, sanitized structured outcome dict for ``harness_wait_agents``."""
        snap = self.run_snapshot(run_id, limit=25)
        if snap is None:
            return {
                "run_id": run_id,
                "title": "",
                "adapter": None,
                "active_model": None,
                "status": "not_found",
                "goal_verified": False,
                "verification_scope": "dispatch_only",
                "steps_taken": 0,
                "max_steps": 0,
                "pending_approvals": [],
                "token_budget": HarnessTokenBudget().model_dump(mode="json"),
                "final_text": "",
                "error": f"No Harness agent found with run_id '{run_id}'.",
            }
        run = snap.run
        final_text = ""
        is_failed_or_cancelled = run.status in {"failed", "cancelled"}
        for item in reversed(snap.items):
            if item.kind == "summary" and item.text and item.text.strip():
                if is_failed_or_cancelled and item.status == "completed":
                    # Do not return stale earlier-turn success text when a later turn failed
                    # or was cancelled before persisting a new summary item.
                    break
                final_text = item.text.strip()
                break
        if not final_text and run.summary:
            final_text = run.summary.strip()
        safe_final = _sanitize_audit_string(final_text)
        if len(safe_final) > _MAX_WAIT_FINAL_TEXT_CHARS:
            safe_final = safe_final[:_MAX_WAIT_FINAL_TEXT_CHARS] + "... [truncated]"
        safe_err = _sanitize_audit_string(str(run.error)) if run.error is not None else None
        return {
            "run_id": run.run_id,
            "title": _sanitize_audit_string(run.title),
            "adapter": run.adapter,
            "active_model": run.active_model,
            "status": run.status,
            "goal_verified": run.goal_verified,
            "verification_scope": run.verification_scope,
            "steps_taken": run.steps_taken,
            "max_steps": run.max_steps,
            "pending_approvals": list(snap.pending_approvals),
            "token_budget": snap.token_budget.model_dump(mode="json"),
            "final_text": safe_final,
            "error": safe_err,
        }

    async def wait_for_runs(
        self,
        run_ids: Sequence[str],
        *,
        mode: Literal["all", "any"] = "all",
        timeout_s: float = 120.0,
    ) -> dict[str, Any]:
        """Event-driven completion barrier backed by per-run ``asyncio.Event`` (zero polling)."""
        deduped: list[str] = []
        seen: set[str] = set()
        for raw_id in run_ids:
            rid = str(raw_id or "").strip()
            if rid and rid not in seen:
                seen.add(rid)
                deduped.append(rid)

        if not deduped:
            return {
                "ok": False,
                "mode": mode,
                "timed_out": False,
                "completed_count": 0,
                "total_count": 0,
                "results": [],
                "error": "run_ids must contain at least one run_id.",
            }

        eff_mode: Literal["all", "any"] = "any" if mode == "any" else "all"
        eff_timeout = max(0.01, float(timeout_s))

        unsettled: list[str] = []
        already_settled_count = 0
        for rid in deduped:
            if self._is_run_settled(rid):
                already_settled_count += 1
            else:
                unsettled.append(rid)

        timed_out = False
        need_wait = bool(unsettled) and not (eff_mode == "any" and already_settled_count > 0)
        if need_wait:
            waiter_tasks: list[asyncio.Task[bool]] = []
            for rid in unsettled:
                ev = self._run_settled_events.get(rid)
                if ev is None:
                    ev = asyncio.Event()
                    self._run_settled_events[rid] = ev
                if self._is_run_settled(rid):
                    ev.set()
                waiter_tasks.append(asyncio.create_task(ev.wait(), name=f"harness-wait-{rid[:8]}"))
            try:
                return_when = (
                    asyncio.FIRST_COMPLETED if eff_mode == "any" else asyncio.ALL_COMPLETED
                )
                done, pending = await asyncio.wait(
                    waiter_tasks,
                    timeout=eff_timeout,
                    return_when=return_when,
                )
                if eff_mode == "any":
                    timed_out = len(done) == 0
                else:
                    timed_out = len(pending) > 0
            finally:
                for task in waiter_tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*waiter_tasks, return_exceptions=True)

        outcomes = [self.build_run_wait_outcome(rid) for rid in deduped]
        completed_count = sum(1 for item in outcomes if item["status"] in _SETTLED_RUN_STATUSES)
        return {
            "ok": True,
            "mode": eff_mode,
            "timed_out": timed_out,
            "completed_count": completed_count,
            "total_count": len(deduped),
            "results": outcomes,
        }

    async def _close_warm_agy_session(self, run_id: str) -> None:
        session = self._warm_agy_sessions.pop(run_id, None)
        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()

    def _resolve_active_model_label(
        self,
        *,
        adapter: HarnessAdapterId,
        provider: LLMProvider | None,
        explicit_model: str | None = None,
    ) -> str | None:
        if explicit_model and explicit_model.strip():
            return explicit_model.strip()
        if adapter == "clea_local":
            if provider is not None:
                return provider.model_name
            return None
        desc = get_adapter_descriptor(adapter)
        return desc.command if desc is not None else adapter

    def shell_snapshot(self, *, limit: int = 50) -> HarnessShellSnapshotResult:
        """Return lightweight sidebar snapshot of Harness runs, projects, and adapters."""
        raw_runs, global_seq = self.store.list_runs(limit=limit)
        return HarnessShellSnapshotResult(
            ok=True,
            global_seq=global_seq,
            runs=[_dict_to_run_summary(r) for r in raw_runs],
            projects=self.list_projects(),
            adapters=self.list_adapters(),
        )

    def run_snapshot(self, run_id: str, *, limit: int = 80) -> HarnessRunSnapshotResult | None:
        """Return bounded active-run snapshot with latest *limit* timeline items."""
        run_raw = self.store.get_run(run_id)
        if run_raw is None:
            return None
        window = self.store.get_items_window_cursor(run_id, limit=limit)
        if window is None:
            return None
        raw_items, snapshot_seq, has_older, next_before_seq = window
        active = self._runs.get(run_id)
        pending = (
            [
                {
                    "approval_id": p.approval_id,
                    "item_id": p.item_id,
                    "tool": p.tool,
                    "arguments": _sanitize_audit_arguments(p.tool, p.arguments),
                    "risk_level": p.risk_level,
                    "timeout_seconds": p.timeout_seconds,
                    "reason": p.reason,
                    "created_at": p.created_at,
                }
                for p in active.pending_approvals.values()
                if not p.resolving and not p.future.done()
            ]
            if active is not None
            else []
        )
        artifacts = (
            dict(active.artifacts)
            if active is not None
            else dict(self._artifacts_by_run.get(run_id, {}))
        )
        raw_checkpoints = self.store.list_checkpoints(run_id)
        return HarnessRunSnapshotResult(
            ok=True,
            run=_dict_to_run_summary(run_raw),
            items=[_dict_to_timeline_item(i) for i in raw_items],
            snapshot_seq=snapshot_seq,
            has_older=has_older,
            next_before_seq=next_before_seq,
            token_budget=self._token_budget_for_run(run_raw),
            artifacts=artifacts,
            pending_approvals=pending,
            checkpoints=[HarnessCheckpointItem.model_validate(c) for c in raw_checkpoints],
        )

    def run_history_page(
        self,
        run_id: str,
        *,
        before_seq: int,
        limit: int = 50,
    ) -> HarnessRunHistoryPageResult | None:
        """Return cursor-paged older timeline items with creation seq ``< before_seq``."""
        page = self.store.get_items_before_cursor(run_id, before_seq=before_seq, limit=limit)
        if page is None:
            return None
        raw_items, has_older, next_before_seq = page
        return HarnessRunHistoryPageResult(
            ok=True,
            run_id=run_id,
            items=[_dict_to_timeline_item(i) for i in raw_items],
            has_older=has_older,
            next_before_seq=next_before_seq,
        )

    def replay_events(
        self,
        run_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Replay raw append-only events strictly after *after_sequence*."""
        return self.store.get_events_after(run_id, after_sequence=after_sequence, limit=limit)

    def active_run_ids(self) -> list[str]:
        """Return IDs of runs currently managed in memory."""
        return list(self._runs.keys())

    # ------------------------------------------------------------------ routing & planner assembly

    def _select_provider_for_route(
        self,
        run_id: str,
        model_route: HarnessModelRoute,
    ) -> tuple[LLMProvider | None, str]:
        force_cloud = model_route == "cloud"
        if model_route == "local_only":
            router = ModelRouter(
                routing_mode="local_only",
                local_prompt_ceiling=self.model_router.local_prompt_ceiling,
                local_context_window=self.model_router.local_context_window,
                budget_tracker=self.model_router.budget,
            )
        elif model_route == "cloud":
            router = ModelRouter(
                routing_mode="cloud",
                local_prompt_ceiling=self.model_router.local_prompt_ceiling,
                local_context_window=self.model_router.local_context_window,
                budget_tracker=self.model_router.budget,
            )
        else:
            router = self.model_router

        local_offline = False
        if self._local_provider is not None:
            offline_fn = getattr(self._local_provider, "is_endpoint_offline", None)
            if callable(offline_fn):
                with contextlib.suppress(Exception):
                    local_offline = bool(offline_fn())

        decision = router.decide(
            run_id=run_id,
            force_cloud=force_cloud,
            local_available=(self._local_provider is not None and not local_offline),
            local_unavailable=local_offline,
        )
        if decision.route == "cloud" and decision.cloud_budget_allowed:
            if self._cloud_provider is not None:
                return (self._cloud_provider, "cloud")
            if self._local_provider is not None and not local_offline:
                return (self._local_provider, "local")
            return (None, "cloud")
        if model_route == "local_only" and local_offline:
            return (None, "local")
        if self._local_provider is not None and not local_offline:
            return (self._local_provider, "local")
        if model_route != "local_only" and self._cloud_provider is not None:
            return (self._cloud_provider, "cloud")
        if self._local_provider is not None:
            return (self._local_provider, "local")
        return (None, "local")

    async def _maybe_fallback_to_cloud(self, active: _ActiveRun, reason: str) -> bool:
        """Switch an ``auto`` run from unreachable local Ollama to Cloud when budget allows.

        ``local_only`` runs strictly fail closed and never escalate to Cloud.
        """
        if (
            active.model_route != "auto"
            or active.provider_route != "local"
            or active.planner is None
            or self._cloud_provider is None
            or active.cancel_requested
            or active.steps_taken > 0
        ):
            return False
        allowed, _soft_warn, block_reason = self.model_router.budget.check(active.run_id)
        if not allowed:
            logger.warning(
                "Local planner unreachable for Harness run %s, but cloud budget denied (%s).",
                active.run_id,
                block_reason,
            )
            return False

        logger.warning(
            "Local planner unreachable for Harness run %s in auto route; falling back to cloud.",
            active.run_id,
        )
        active.provider_route = "cloud"
        active.active_model = self._cloud_provider.model_name
        active.planner._provider = self._wrap_metered_provider(
            active.run_id,
            self._cloud_provider,
            "cloud",
            model_route=active.model_route,
        )
        safe_reason = _sanitize_audit_string(reason or "Local endpoint unreachable")
        await self._persist_and_emit_item(
            active.run_id,
            HarnessTimelineItem(
                item_id=f"fallback-{new_id()[:8]}",
                kind="reasoning",
                status="completed",
                title="Switched to Cloud fallback",
                text=f"Local planner unreachable ({safe_reason}). Retrying with Cloud provider.",
            ),
        )
        updated = self.store.update_run(
            active.run_id,
            provider_route="cloud",
            active_model=active.active_model,
            summary="Local planner unreachable; switched to Cloud fallback.",
        )
        if updated is not None:
            await self._persist_and_emit_run_updated(
                active.run_id,
                updated,
                extra={"fallback_from": "local", "provider_route": "cloud"},
            )
        return True

    async def _capture_workspace_checkpoint(
        self,
        active: _ActiveRun,
    ) -> HarnessCheckpointItem | None:
        """Capture an opt-in git checkpoint for a mutating workspace turn."""
        if (
            active.workspace_root is None
            or active.interaction_mode is InteractionMode.PLAN
            or active.checkpoint_captured_this_turn
        ):
            return None
        from_ref = active.baseline_ref if active.turn_index == 0 else None
        raw = await asyncio.to_thread(
            self.checkpoint_service.capture_turn_checkpoint,
            active.run_id,
            active.workspace_root,
            turn_index=active.turn_index + 1,
            from_ref=from_ref,
        )
        active.checkpoint_captured_this_turn = True
        if raw is None:
            return None
        active.turn_index = max(active.turn_index + 1, int(raw["turn_index"]))
        ckpt = HarnessCheckpointItem.model_validate(raw)
        active.artifacts["latest_checkpoint"] = ckpt.model_dump(mode="json")
        active.artifacts["latest_diff_stat"] = ckpt.diff_stat
        self._artifacts_by_run[active.run_id] = dict(active.artifacts)
        files_label = ", ".join(ckpt.changed_files[:4])
        if len(ckpt.changed_files) > 4:
            files_label += f" (+{len(ckpt.changed_files) - 4} more)"
        await self._persist_and_emit_item(
            active.run_id,
            HarnessTimelineItem(
                item_id=ckpt.checkpoint_id,
                kind="checkpoint",
                status="completed",
                title=f"Checkpoint t{ckpt.turn_index}",
                text=ckpt.diff_stat or files_label or f"{ckpt.from_ref}..{ckpt.to_ref}",
                result=ckpt.model_dump(mode="json"),
            ),
        )
        ev = self.store.append_event(
            active.run_id,
            "checkpoint_captured",
            {"checkpoint": ckpt.model_dump(mode="json")},
            item_id=ckpt.checkpoint_id,
        )
        await self._emit(
            HarnessCheckpointCapturedEvent(
                data=HarnessCheckpointCapturedData(
                    run_id=active.run_id,
                    seq=int(ev["seq"]),
                    checkpoint=ckpt,
                )
            )
        )
        return ckpt

    async def get_checkpoint_diff(
        self,
        run_id: str,
        *,
        checkpoint_id: str | None = None,
        max_lines: int = 4000,
    ) -> HarnessCheckpointDiffResult:
        """Compute a bounded unified diff for a run checkpoint."""
        payload = await asyncio.to_thread(
            self.checkpoint_service.get_diff,
            run_id,
            checkpoint_id,
            max_lines=max_lines,
        )
        return HarnessCheckpointDiffResult.model_validate(payload.to_dict())

    async def rollback_checkpoint(
        self,
        run_id: str,
        checkpoint_id: str,
        *,
        confirm: bool = False,
        expected_current_ref: str | None = None,
    ) -> HarnessCheckpointRollbackResult:
        """Perform validated destructive checkpoint rollback when ``confirm=True``."""
        payload = await asyncio.to_thread(
            self.checkpoint_service.rollback,
            run_id,
            checkpoint_id,
            confirm=confirm,
            expected_current_ref=expected_current_ref,
        )
        result = HarnessCheckpointRollbackResult.model_validate(payload.to_dict())
        if result.ok and result.rolled_back:
            await self._persist_and_emit_item(
                run_id,
                HarnessTimelineItem(
                    item_id=f"rollback-{new_id()[:8]}",
                    kind="checkpoint",
                    status="completed",
                    title=f"Rolled back to {result.from_ref}",
                    text=result.message,
                    result=result.model_dump(mode="json"),
                ),
            )
            artifacts = dict(self._artifacts_by_run.get(run_id, {}))
            artifacts["last_rollback"] = result.model_dump(mode="json")
            self._artifacts_by_run[run_id] = artifacts
        return result

    def _build_run_hook_pipeline(self, active: _ActiveRun) -> HookPipeline:
        pipe = HookPipeline()
        pipe.add("before_tool_call", ArgValidationHook())
        pipe.add("before_tool_call", GroundingEnforcementHook(enforce_grounded_refs=True))
        policy_hook = RuntimePolicyApprovalHook(self.policy_engine)

        async def _policy_plan_and_approval(ctx: HookContext) -> None:
            policy_hook(ctx)
            decision = ctx.policy_decision
            if decision is None:
                return
            if decision.blocked_by_plan_mode:
                entry = decision.proposed_plan_entry or {
                    "kind": "proposed_plan",
                    "tool": ctx.tool_name,
                    "effect": decision.effective_effect,
                    "arguments": dict(ctx.arguments),
                }
                active.proposed_plan.append(entry)
                plan_id = active.plan_item_id or f"plan-{active.run_id[:8]}"
                active.plan_item_id = plan_id
                lines = [
                    f"{idx + 1}. {step.get('tool')} ({step.get('effect')})"
                    for idx, step in enumerate(active.proposed_plan)
                ]
                item = HarnessTimelineItem(
                    item_id=plan_id,
                    kind="plan",
                    status="proposed",
                    title="Proposed execution plan",
                    text="\n".join(lines),
                    result={"steps": list(active.proposed_plan)},
                )
                await self._persist_and_emit_item(active.run_id, item)
                return
            if not decision.allowed or not decision.requires_approval:
                return
            if (
                decision.effective_effect == "workspace_write"
                and decision.inside_workspace is True
                and ctx.tool_name in active.approved_workspace_tools
            ):
                return
            risk = _effect_to_risk_tier(decision.effective_effect)
            verdict = await self.request_approval(
                active.run_id,
                tool=ctx.tool_name,
                arguments=ctx.arguments,
                risk_level=risk,
                timeout_seconds=self._approval_timeout,
                reason=decision.reason,
                effective_effect=decision.effective_effect,
                inside_workspace=decision.inside_workspace,
            )
            if verdict != "allow":
                ctx.block(
                    {
                        "ok": False,
                        "status": "approval_denied",
                        "error": f"Approval denied for tool '{ctx.tool_name}'.",
                        "goal_verified": False,
                        "verification_scope": "dispatch_only",
                    },
                    reason="approval_denied",
                )
            else:
                if not (
                    decision.effective_effect == "workspace_write"
                    and decision.inside_workspace is True
                    and ctx.tool_name in active.approved_workspace_tools
                ):
                    grant_key = _canonical_call_key(ctx.tool_name, ctx.arguments)
                    active.approved_once_grants[grant_key] = (
                        active.approved_once_grants.get(grant_key, 0) + 1
                    )

        async def _trajectory_emit(ctx: HookContext) -> None:
            # Clear any unconsumed once-grant for this exact call so a blocked/failed
            # dispatch can never leave a stale approval behind for a later call.
            grant_key = _canonical_call_key(ctx.tool_name, ctx.arguments)
            active.approved_once_grants.pop(grant_key, None)

            active.steps_taken += 1
            raw = ctx.raw_result if isinstance(ctx.raw_result, dict) else {"value": ctx.raw_result}
            gv = (
                ctx.goal_verified
                if isinstance(ctx.goal_verified, bool)
                else raw.get("goal_verified")
            )
            vscope_raw = raw.get("verification_scope")
            if isinstance(vscope_raw, str) and vscope_raw in _VALID_VERIFICATION_SCOPES:
                item_verification_scope: VerificationScope = vscope_raw  # type: ignore[assignment]
                active.last_verification_scope = item_verification_scope
            elif ctx.is_error or raw.get("ok") is False:
                item_verification_scope = "dispatch_only"
            elif ctx.tool_definition is not None:
                item_verification_scope = (
                    ctx.tool_definition.effective_policy().expected_verification_scope
                )
            else:
                item_verification_scope = "dispatch_only"
            kind = _classify_item_kind(ctx.tool_name, ctx.arguments)
            status = "error" if (ctx.is_error or raw.get("ok") is False) else "completed"
            item_id = f"tool-{new_id()[:12]}"
            sanitized_args = _sanitize_audit_arguments(ctx.tool_name, ctx.arguments)
            sanitized_res = _sanitize_audit_value(raw)
            duration_ms = int(ctx.metadata.get("duration_ms") or 0) or None
            if ctx.tool_name == "ui_snapshot" and status == "completed":
                elems = raw.get("elements") if isinstance(raw.get("elements"), list) else []
                active.artifacts["latest_ui_snapshot"] = {
                    "window_title": raw.get("window_title"),
                    "transport": raw.get("transport"),
                    "element_count": len(elems),
                    "captured_at": _utc_now_iso(),
                }
                self._artifacts_by_run[active.run_id] = dict(active.artifacts)
            item = HarnessTimelineItem(
                item_id=item_id,
                kind=kind,
                status=status,
                title=ctx.tool_name,
                text=str(raw.get("summary") or raw.get("error") or ""),
                tool=ctx.tool_name,
                arguments=sanitized_args,
                result=sanitized_res
                if isinstance(sanitized_res, dict)
                else {"value": sanitized_res},
                goal_verified=gv if isinstance(gv, bool) else None,
                verification_scope=item_verification_scope,
                duration_ms=duration_ms,
            )
            await self._persist_and_emit_item(active.run_id, item)
            updated = self.store.update_run(
                active.run_id,
                steps_taken=active.steps_taken,
                verification_scope=active.last_verification_scope,
            )
            if updated is not None:
                await self._emit_run_updated(updated)

        async def _checkpoint_capture_hook(ctx: HookContext) -> None:
            del ctx
            await self._capture_workspace_checkpoint(active)

        pipe.add("before_tool_call", _policy_plan_and_approval, name="HarnessPolicyApprovalHook")
        pipe.add("after_tool_call", VerificationHonestyHook())
        pipe.add("after_tool_call", EscalationHintHook())
        pipe.add("after_tool_call", InterruptStopHook())
        pipe.add("after_tool_call", _trajectory_emit, name="HarnessTrajectoryEmitHook")
        pipe.add("on_compaction", SnapshotSupersedeHook())
        pipe.add("on_run_complete", HonestOutcomeGateHook())
        pipe.add("on_run_complete", _checkpoint_capture_hook, name="HarnessCheckpointCaptureHook")
        return pipe

    def _wrap_metered_provider(
        self,
        run_id: str,
        provider: LLMProvider | None,
        provider_route: str,
        *,
        model_route: HarnessModelRoute = "auto",
    ) -> LLMProvider:
        if provider is None:
            if model_route == "local_only":
                return _FailClosedProvider(
                    "Local-only mode requested, but no local provider is available."
                )
            return _FailClosedProvider(
                f"No LLM provider is available for route '{provider_route}'."
            )

        is_cloud = provider_route == "cloud" or getattr(provider, "provider_name", "") == "gemini"
        effective_route = "cloud" if is_cloud else provider_route

        async def _on_usage(usage: TokenUsage) -> None:
            await self._record_usage(run_id, effective_route, usage)

        return _MeteredProvider(
            provider,
            _on_usage,
            budget_tracker=self.model_router.budget,
            run_id=run_id,
            is_cloud=is_cloud,
        )

    def _make_planner_for_run(
        self,
        *,
        run_id: str,
        provider: LLMProvider | None,
        provider_route: str,
        model_route: HarnessModelRoute = "auto",
        interaction_mode: InteractionMode,
        permission_mode: RuntimePermissionMode,
        workspace_root: Path | None,
        max_steps: int,
        hook_pipeline: HookPipeline,
        goal_mode: HarnessGoalMode = "auto",
        forbid_unscoped_writes: bool = True,
        active_ref: list[_ActiveRun | None] | None = None,
    ) -> TaskPlanner:
        async def _on_progress(progress: TaskProgressData) -> None:
            active_for_prog = active_ref[0] if active_ref else self._runs.get(run_id)
            offset = active_for_prog.step_offset if active_for_prog is not None else 0
            total_step = offset + int(progress.step or 0)
            if active_for_prog is not None:
                total_step = max(active_for_prog.steps_taken, total_step)
            updated = self.store.update_run(
                run_id,
                steps_taken=total_step,
                summary=progress.summary,
            )
            if updated is not None:
                await self._emit_run_updated(updated)
            active = active_for_prog
            ext_cb = active.external_on_progress if active is not None else None
            if ext_cb is not None:
                with contextlib.suppress(Exception):
                    res = ext_cb(progress)
                    if inspect.isawaitable(res):
                        await res

        def _confirm_for_run(defn: Any, args: dict[str, Any]) -> bool:
            active = active_ref[0] if active_ref else self._runs.get(run_id)
            imode = active.interaction_mode if active is not None else interaction_mode
            pmode = active.permission_mode if active is not None else permission_mode
            ws_root = active.workspace_root if active is not None else workspace_root
            decision = self.policy_engine.evaluate(
                defn,
                args,
                interaction_mode=imode,
                permission_mode=pmode,
                workspace_root=ws_root,
            )
            if not decision.allowed:
                return False
            if not decision.requires_approval:
                return True
            if active is None:
                return False
            if (
                decision.effective_effect == "workspace_write"
                and decision.inside_workspace is True
                and defn.name in active.approved_workspace_tools
            ):
                return True
            grant_key = _canonical_call_key(defn.name, args)
            remaining = active.approved_once_grants.get(grant_key, 0)
            if remaining > 0:
                if remaining == 1:
                    active.approved_once_grants.pop(grant_key, None)
                else:
                    active.approved_once_grants[grant_key] = remaining - 1
                return True
            return False

        metered_provider = self._wrap_metered_provider(
            run_id,
            provider,
            provider_route,
            model_route=model_route,
        )
        return TaskPlanner(
            registry=self._registry,
            mcp_host=self._mcp_host,
            provider=metered_provider,
            on_progress=_on_progress,
            on_cancel_inflight=self._on_cancel_inflight,
            audit_logger=self._audit,
            max_steps=max_steps,
            policy_engine=self.policy_engine,
            hook_pipeline=hook_pipeline,
            interaction_mode=interaction_mode,
            permission_mode=permission_mode,
            workspace_root=workspace_root,
            goal_mode=goal_mode,
            forbid_unscoped_writes=forbid_unscoped_writes,
            confirm_callback=_confirm_for_run,
        )

    # ------------------------------------------------------------------ run lifecycle operations

    async def create_run(
        self,
        params: HarnessRunCreateParams,
        *,
        start_immediately: bool = True,
    ) -> HarnessRunSummary:
        """Create a persisted Harness run, emit initial goal item, and spawn execution."""
        rid = (params.run_id or "").strip() or new_id()
        adapter: HarnessAdapterId = (
            params.adapter if params.adapter is not None else self.resolve_default_adapter()
        )
        is_external = is_external_cli_adapter(adapter)
        attachments_dicts = _normalize_attachments_list(params.attachments)
        ssh_host_val: str | None = None
        remote_path_val: str | None = None
        workspace_path_str: str | None = None
        ws_root: Path | None = None
        if params.ssh_host and params.ssh_host.strip():
            ssh_uri = format_ssh_workspace_uri(params.ssh_host.strip(), params.remote_path)
            parsed_host, parsed_remote = parse_ssh_workspace_uri(ssh_uri)
            ssh_host_val = parsed_host
            remote_path_val = parsed_remote or None
            workspace_path_str = ssh_uri
        elif params.workspace_path and is_ssh_workspace_uri(params.workspace_path):
            parsed_host, parsed_remote = parse_ssh_workspace_uri(params.workspace_path)
            ssh_host_val = parsed_host
            remote_path_val = parsed_remote or None
            workspace_path_str = format_ssh_workspace_uri(parsed_host, parsed_remote or None)
        elif params.workspace_path:
            ws_root = Path(params.workspace_path).expanduser().resolve()
            workspace_path_str = str(ws_root)

        if is_external:
            # External CLI adapters run with no Clea tool-step limit (0 = unlimited).
            effective_max_steps = 0
        else:
            effective_max_steps = (
                params.max_steps
                if (params.max_steps is not None and params.max_steps > 0)
                else load_harness_max_steps()
            )

        imode = InteractionMode(params.interaction_mode)
        pmode = RuntimePermissionMode(params.permission_mode)
        if is_external:
            provider: LLMProvider | None = None
            provider_route = f"cli:{adapter}"
        else:
            provider, provider_route = self._select_provider_for_route(rid, params.model_route)

        active_model = self._resolve_active_model_label(
            adapter=adapter,
            provider=provider,
            explicit_model=params.model,
        )

        branch_name: str | None = None
        baseline_ref: str | None = None
        if ws_root is not None:
            branch_name = await asyncio.to_thread(
                self.checkpoint_service.get_current_branch,
                ws_root,
            )
            if imode is InteractionMode.EXECUTE:
                baseline_ref = await asyncio.to_thread(
                    self.checkpoint_service.capture_baseline,
                    rid,
                    ws_root,
                )

        run_raw = self.store.create_run(
            run_id=rid,
            goal=params.goal,
            title=params.title,
            status="running" if start_immediately else "queued",
            adapter=adapter,
            active_model=active_model,
            effort=params.effort,
            goal_mode=params.goal_mode,
            attachments=attachments_dicts,
            interaction_mode=imode.value,
            permission_mode=pmode.value,
            model_route=params.model_route,
            provider_route=provider_route,
            workspace_path=workspace_path_str,
            branch_name=branch_name,
            source_chat_session_id=params.source_chat_session_id,
            max_steps=effective_max_steps,
        )

        if is_external:
            active = _ActiveRun(
                run_id=rid,
                goal=params.goal.strip(),
                max_steps=effective_max_steps,
                interaction_mode=imode,
                permission_mode=pmode,
                model_route=params.model_route,
                workspace_root=ws_root,
                workspace_path_str=workspace_path_str,
                ssh_host=ssh_host_val,
                remote_path=remote_path_val,
                planner=None,
                adapter=adapter,
                active_model=active_model,
                effort=params.effort,
                json_schema=params.json_schema,
                goal_mode=params.goal_mode,
                attachments=attachments_dicts,
                provider_route=provider_route,
                cancel_event=asyncio.Event(),
                baseline_ref=baseline_ref,
            )
        else:
            # Dummy placeholder replaced immediately with active pipeline
            dummy_pipe = HookPipeline()
            planner = self._make_planner_for_run(
                run_id=rid,
                provider=provider,
                provider_route=provider_route,
                model_route=params.model_route,
                interaction_mode=imode,
                permission_mode=pmode,
                workspace_root=ws_root,
                max_steps=effective_max_steps,
                hook_pipeline=dummy_pipe,
                goal_mode=params.goal_mode,
                forbid_unscoped_writes=(ws_root is None),
            )
            active = _ActiveRun(
                run_id=rid,
                goal=params.goal.strip(),
                max_steps=effective_max_steps,
                interaction_mode=imode,
                permission_mode=pmode,
                model_route=params.model_route,
                workspace_root=ws_root,
                workspace_path_str=workspace_path_str,
                ssh_host=ssh_host_val,
                remote_path=remote_path_val,
                planner=planner,
                adapter="clea_local",
                active_model=active_model,
                effort=params.effort,
                json_schema=params.json_schema,
                goal_mode=params.goal_mode,
                attachments=attachments_dicts,
                provider_route=provider_route,
                baseline_ref=baseline_ref,
                turn_step_budget=effective_max_steps,
            )
            assert active.planner is not None
            active.planner.hook_pipeline = self._build_run_hook_pipeline(active)

        self._runs[rid] = active
        self._mark_run_active_for_waiters(rid)

        goal_result = (
            {"attachments": [a.get("name") for a in attachments_dicts]}
            if attachments_dicts
            else None
        )
        await self._persist_and_emit_item(
            rid,
            HarnessTimelineItem(
                item_id=f"goal-{rid[:8]}",
                kind="user_goal",
                status="completed",
                title="Goal",
                text=params.goal.strip(),
                result=goal_result,
            ),
        )
        await self._persist_and_emit_run_updated(rid, self.store.get_run(rid) or run_raw)

        if start_immediately:
            if is_external:
                active.task = asyncio.create_task(
                    self._execute_cli_run(
                        active,
                        prompt=active.goal,
                        attachments=list(active.attachments),
                    ),
                    name=f"harness-cli-{rid[:8]}",
                )
            else:
                active.task = asyncio.create_task(
                    self._execute_run(active),
                    name=f"harness-run-{rid[:8]}",
                )

        latest = self.store.get_run(rid)
        return _dict_to_run_summary(latest or run_raw)

    async def run_task_as_harness(
        self,
        *,
        goal: str,
        task_id: str | None = None,
        max_steps: int = 35,
        title: str | None = None,
        permission_mode: RuntimePermissionMode = RuntimePermissionMode.AUTO_SAFE,
        model_route: HarnessModelRoute = "auto",
        workspace_path: str | Path | None = None,
        provider_override: LLMProvider | None = None,
        on_progress: Callable[[TaskProgressData], Awaitable[None] | None] | None = None,
    ) -> TaskRunResult:
        """Execute a voice-originated ``task.run`` as a live durable ``HarnessRun``.

        Streams timeline items, steering, cancellations, and destructive approvals
        into ``HarnessView`` while returning the standard ``TaskRunResult``.
        """
        rid = (task_id or "").strip() or new_id()
        safe_goal = goal.strip()
        if provider_override is not None:
            provider = provider_override
            provider_route = (
                "cloud" if getattr(provider_override, "provider_name", "") == "gemini" else "local"
            )
        else:
            provider, provider_route = self._select_provider_for_route(rid, model_route)

        ws_root = Path(workspace_path).expanduser().resolve() if workspace_path else None
        branch_name: str | None = None
        baseline_ref: str | None = None
        if ws_root is not None:
            branch_name = await asyncio.to_thread(
                self.checkpoint_service.get_current_branch,
                ws_root,
            )
            baseline_ref = await asyncio.to_thread(
                self.checkpoint_service.capture_baseline,
                rid,
                ws_root,
            )

        run_title = (title or f"Voice: {safe_goal[:64]}").strip()
        run_raw = self.store.create_run(
            run_id=rid,
            goal=safe_goal,
            title=run_title,
            status="running",
            active_model=provider.model_name if provider is not None else None,
            interaction_mode=InteractionMode.EXECUTE.value,
            permission_mode=permission_mode.value,
            model_route=model_route,
            provider_route=provider_route,
            workspace_path=str(ws_root) if ws_root is not None else None,
            branch_name=branch_name,
            max_steps=max_steps,
        )
        dummy_pipe = HookPipeline()
        planner = self._make_planner_for_run(
            run_id=rid,
            provider=provider,
            provider_route=provider_route,
            model_route=model_route,
            interaction_mode=InteractionMode.EXECUTE,
            permission_mode=permission_mode,
            workspace_root=ws_root,
            max_steps=max_steps,
            hook_pipeline=dummy_pipe,
            forbid_unscoped_writes=False,
        )
        active = _ActiveRun(
            run_id=rid,
            goal=safe_goal,
            max_steps=max_steps,
            interaction_mode=InteractionMode.EXECUTE,
            permission_mode=permission_mode,
            model_route=model_route,
            workspace_root=ws_root,
            planner=planner,
            active_model=provider.model_name if provider is not None else None,
            provider_route=provider_route,
            baseline_ref=baseline_ref,
            external_on_progress=on_progress,
            task=None,
        )
        active.planner.hook_pipeline = self._build_run_hook_pipeline(active)
        self._runs[rid] = active
        self._mark_run_active_for_waiters(rid)

        await self._persist_and_emit_item(
            rid,
            HarnessTimelineItem(
                item_id=f"goal-{rid[:8]}",
                kind="user_goal",
                status="completed",
                title="Voice Goal",
                text=safe_goal,
            ),
        )
        await self._persist_and_emit_run_updated(rid, self.store.get_run(rid) or run_raw)

        if active.cancel_requested:
            await self.delta_coalescer.flush_run(rid)
            await self._finalize_cancelled(active, active.cancel_reason)
            return TaskRunResult(
                ok=False,
                task_id=rid,
                status="cancelled",
                goal_verified=False,
                verification_scope=active.last_verification_scope,
                summary=f"Task cancelled ({active.cancel_reason}).",
                steps_taken=active.steps_taken,
                abort_reason=active.cancel_reason,
            )

        started = time.perf_counter()
        cancel_finalized = False

        async def _run_scoped_planner() -> TaskRunResult:
            with scoped_model_route(active.model_route):
                return await active.planner.run_task(
                    active.goal,
                    task_id=rid,
                    max_steps=active.max_steps,
                )

        inner_task = asyncio.create_task(
            _run_scoped_planner(),
            name=f"harness-voice-run-{rid[:8]}",
        )
        active.task = inner_task
        try:
            try:
                result = await inner_task
            except asyncio.CancelledError:
                await self.delta_coalescer.flush_run(rid)
                if not cancel_finalized:
                    cancel_finalized = True
                    await self._finalize_cancelled(active, active.cancel_reason)
                if active.cancel_requested:
                    return TaskRunResult(
                        ok=False,
                        task_id=rid,
                        status="cancelled",
                        goal_verified=False,
                        verification_scope=active.last_verification_scope,
                        summary=f"Task cancelled ({active.cancel_reason}).",
                        steps_taken=active.steps_taken,
                        abort_reason=active.cancel_reason,
                    )
                raise

            if (
                provider_override is None
                and _is_local_provider_unreachable(result=result)
                and await self._maybe_fallback_to_cloud(
                    active,
                    result.error or result.summary or "Local planner endpoint unreachable",
                )
            ):
                inner_task = asyncio.create_task(
                    _run_scoped_planner(),
                    name=f"harness-voice-run-cloud-{rid[:8]}",
                )
                active.task = inner_task
                result = await inner_task

            await self.delta_coalescer.flush_run(rid)

            if active.cancel_requested or result.status == "cancelled":
                if not cancel_finalized:
                    cancel_finalized = True
                    await self._finalize_cancelled(active, active.cancel_reason)
                return result

            await self._capture_workspace_checkpoint(active)

            now = _utc_now_iso()
            final_status: HarnessRunStatus = (
                "succeeded" if result.status == "succeeded" else "failed"
            )
            summary_text = result.summary or (
                "Completed task." if result.goal_verified else "Could not verify task completion."
            )
            duration_ms = int((time.perf_counter() - started) * 1000.0)
            await self._persist_and_emit_item(
                rid,
                HarnessTimelineItem(
                    item_id=f"summary-{new_id()[:8]}",
                    kind="summary",
                    status="completed" if result.goal_verified else "failed",
                    title="Verification summary",
                    text=summary_text,
                    goal_verified=result.goal_verified,
                    verification_scope=result.verification_scope,
                    duration_ms=duration_ms,
                ),
            )
            updated = self.store.update_run(
                rid,
                status=final_status,
                steps_taken=max(active.steps_taken, result.steps_taken),
                goal_verified=result.goal_verified,
                verification_scope=result.verification_scope,
                summary=summary_text,
                error=result.error,
                finished_at=now,
            )
            if updated is not None:
                await self._persist_and_emit_run_updated(rid, updated)
            self._runs.pop(rid, None)
            self._signal_run_settled(rid)
            return result
        except asyncio.CancelledError:
            if not inner_task.done():
                inner_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await inner_task
            await self.delta_coalescer.flush_run(rid)
            if not cancel_finalized:
                cancel_finalized = True
                await self._finalize_cancelled(active, active.cancel_reason)
            raise
        except Exception as exc:
            await self.delta_coalescer.flush_run(rid)
            await self._close_warm_agy_session(rid)
            err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            logger.exception("Voice Harness run %s failed: %s", rid, err_msg)
            now = _utc_now_iso()
            updated = self.store.update_run(
                rid,
                status="failed",
                goal_verified=False,
                summary=f"Run failed: {err_msg}",
                error=err_msg,
                finished_at=now,
            )
            if updated is not None:
                await self._persist_and_emit_run_updated(rid, updated)
            self._runs.pop(rid, None)
            self._signal_run_settled(rid)
            raise

    async def _run_single_cli_turn(
        self,
        active: _ActiveRun,
        *,
        adapter: ExternalCliAdapterId,
        adapter_label: str,
        prompt: str,
        attachments: list[dict[str, Any]],
    ) -> tuple[bool, bool, str, str | None]:
        """Execute one external CLI subprocess turn.

        Returns ``(ok, cancelled, final_text, error)``.
        """
        rid = active.run_id
        started = time.perf_counter()
        active.checkpoint_captured_this_turn = False
        if active.cancel_event is None or active.cancel_event.is_set():
            active.cancel_event = asyncio.Event()

        resp_item_id = f"resp-{new_id()[:8]}"
        cmd_item_id = f"cmd-{new_id()[:8]}"
        cmd_item_announced = False
        streamed_text_parts: list[str] = []
        tool_item_ids: dict[str, str] = {}
        current_turn_finalized = False

        await self._persist_and_emit_item(
            rid,
            HarnessTimelineItem(
                item_id=resp_item_id,
                kind="summary",
                status="streaming",
                title=adapter_label,
                text="",
            ),
        )

        async def _on_turn_start(turn_num: int) -> None:
            nonlocal resp_item_id, current_turn_finalized
            if turn_num <= 1:
                return
            await self.delta_coalescer.flush_run(rid)
            resp_item_id = f"resp-{new_id()[:8]}"
            streamed_text_parts.clear()
            current_turn_finalized = False
            active.checkpoint_captured_this_turn = False
            await self._persist_and_emit_item(
                rid,
                HarnessTimelineItem(
                    item_id=resp_item_id,
                    kind="summary",
                    status="streaming",
                    title=adapter_label,
                    text="",
                ),
            )

        async def _on_turn_complete(turn_num: int, turn_status: str) -> None:
            nonlocal current_turn_finalized
            del turn_num
            await self.delta_coalescer.flush_run(rid)
            turn_ok = str(turn_status or "").strip().upper() not in {
                "ERROR",
                "FAILED",
                "CANCELLED",
                "CANCELED",
            }
            resolved_text = "".join(streamed_text_parts).strip() or (
                "Turn completed." if turn_ok else "Turn failed."
            )
            await self._persist_and_emit_item(
                rid,
                HarnessTimelineItem(
                    item_id=resp_item_id,
                    kind="summary",
                    status="completed" if turn_ok else "failed",
                    title=adapter_label,
                    text=resolved_text,
                    goal_verified=True if turn_ok else False,
                ),
            )
            current_turn_finalized = True
            if turn_ok:
                await self._capture_workspace_checkpoint(active)

        async def _on_session_id(sid: str) -> None:
            active.cli_session_id = sid
            updated = self.store.update_run(rid, cli_session_id=sid)
            if updated is not None:
                await self._emit_run_updated(updated)

        def _on_text_delta(delta: str) -> None:
            streamed_text_parts.append(delta)
            self.push_delta(rid, resp_item_id, "text", delta)

        async def _on_tool_event(ev: CliToolEvent) -> None:
            key = ev.call_id or f"anon-{new_id()[:8]}"
            is_new = key not in tool_item_ids
            item_id = tool_item_ids.setdefault(key, f"tool-{new_id()[:8]}")
            if is_new:
                active.steps_taken += 1
            item_kind: HarnessItemKind = (
                "command"
                if ev.tool_name == "command_execution"
                else _classify_item_kind(ev.tool_name, ev.arguments)
            )
            if ev.phase == "error" or ev.is_error:
                item_status = "error"
            elif ev.phase == "completed":
                item_status = "completed"
            else:
                item_status = "running"
            item_result: dict[str, Any] | None = None
            if ev.output or ev.is_error:
                item_result = {"output": ev.output, "is_error": ev.is_error}
            await self._persist_and_emit_item(
                rid,
                HarnessTimelineItem(
                    item_id=item_id,
                    kind=item_kind,
                    status=item_status,
                    title=ev.title or ev.tool_name,
                    text=ev.output[:4000] if ev.output else "",
                    tool=ev.tool_name,
                    arguments=ev.arguments,
                    result=item_result,
                ),
            )
            if is_new:
                updated = self.store.update_run(rid, steps_taken=active.steps_taken)
                if updated is not None:
                    await self._emit_run_updated(updated)

        async def _on_command_output(stream: OutputStream, chunk: str) -> None:
            nonlocal cmd_item_announced
            if not cmd_item_announced:
                cmd_item_announced = True
                await self._persist_and_emit_item(
                    rid,
                    HarnessTimelineItem(
                        item_id=cmd_item_id,
                        kind="command",
                        status="running",
                        title=f"{adapter_label} output",
                        text="",
                    ),
                )
            await self.emit_command_output(rid, cmd_item_id, stream, chunk)

        async def _on_usage(usage: CliUsage) -> None:
            await self._record_usage(
                rid,
                active.provider_route,
                TokenUsage(
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                ),
            )

        run_callbacks = CliRunCallbacks(
            on_session_id=_on_session_id,
            on_text_delta=_on_text_delta,
            on_tool_event=_on_tool_event,
            on_command_output=_on_command_output,
            on_usage=_on_usage,
            on_turn_start=_on_turn_start,
            on_turn_complete=_on_turn_complete,
        )

        # Keep local Antigravity (`agy`) processes warm and reusable across follow-up
        # turns so steer_run / harness_message_agent don't pay cold-boot startup again.
        if adapter == "antigravity":
            explicit_model = (
                active.active_model
                if active.active_model and active.active_model != "agy"
                else None
            )
            effective_imode = (
                "plan" if active.goal_mode == "text_only" else active.interaction_mode.value
            )
            warm = self._warm_agy_sessions.get(rid)
            if warm is not None and (
                not warm.is_alive
                or not warm.matches_config(
                    permission_mode=active.permission_mode.value,
                    interaction_mode=effective_imode,
                    effort=active.effort,
                    model=explicit_model,
                    json_schema=active.json_schema,
                )
            ):
                await self._close_warm_agy_session(rid)
                warm = None
            if warm is None:

                def _evict_closed(closed_sess: WarmAgySession, _rid: str = rid) -> None:
                    if self._warm_agy_sessions.get(_rid) is closed_sess:
                        self._warm_agy_sessions.pop(_rid, None)

                warm = WarmAgySession(
                    workspace_dir=active.workspace_root,
                    permission_mode=active.permission_mode.value,
                    interaction_mode=effective_imode,
                    resume_session_id=active.cli_session_id,
                    effort=active.effort,
                    model=explicit_model,
                    json_schema=active.json_schema,
                    idle_ttl_s=self._warm_agy_idle_ttl_s,
                    spawn_process=self._cli_spawn_process,
                    which=self._cli_which,
                    platform=self._cli_platform,
                    on_close=_evict_closed,
                )
                self._warm_agy_sessions[rid] = warm

            cli_result = await warm.run_turn(
                prompt=prompt,
                attachments=attachments,
                callbacks=run_callbacks,
                cancel_event=active.cancel_event,
            )
            if not warm.is_alive:
                if self._warm_agy_sessions.get(rid) is warm:
                    self._warm_agy_sessions.pop(rid, None)
        else:
            next_turn_provider: Callable[[], tuple[str, list[dict[str, Any]]] | None] | None = None
            if adapter == "antigravity_ssh":

                def _next_turn_provider() -> tuple[str, list[dict[str, Any]]] | None:
                    if active.cancel_requested or not active.queued_cli_turns:
                        return None
                    return active.queued_cli_turns.pop(0)

                next_turn_provider = _next_turn_provider

            cli_kwargs: dict[str, Any] = {
                "adapter": adapter,
                "prompt": prompt,
                "workspace_dir": active.workspace_root,
                "permission_mode": active.permission_mode.value,
                "interaction_mode": active.interaction_mode.value,
                "resume_session_id": active.cli_session_id,
                "attachments": attachments,
                "callbacks": run_callbacks,
                "cancel_event": active.cancel_event,
                "spawn_process": self._cli_spawn_process,
                "which": self._cli_which,
                "platform": self._cli_platform,
            }
            sig_params = inspect.signature(run_cli_adapter).parameters
            if "ssh_host" in sig_params:
                cli_kwargs["ssh_host"] = active.ssh_host
            if "remote_path" in sig_params:
                cli_kwargs["remote_path"] = active.remote_path
            if "effort" in sig_params and active.effort is not None:
                cli_kwargs["effort"] = active.effort
            if (
                "model" in sig_params
                and active.active_model
                and active.active_model
                not in {"agy", "ssh", "claude", "codex", "gemini", "opencode"}
            ):
                cli_kwargs["model"] = active.active_model
            if "json_schema" in sig_params and active.json_schema is not None:
                cli_kwargs["json_schema"] = active.json_schema
            if next_turn_provider is not None and "next_turn_provider" in sig_params:
                cli_kwargs["next_turn_provider"] = next_turn_provider

            cli_result = await run_cli_adapter(**cli_kwargs)

        await self.delta_coalescer.flush_run(rid)
        if cmd_item_announced:
            await self.finish_command_output(
                rid,
                cmd_item_id,
                title=f"{adapter_label} output",
                exit_code=cli_result.exit_code,
            )
        if cli_result.session_id and cli_result.session_id != active.cli_session_id:
            active.cli_session_id = cli_result.session_id
            self.store.update_run(rid, cli_session_id=cli_result.session_id)

        duration_ms = int((time.perf_counter() - started) * 1000.0)
        if active.cancel_requested or cli_result.cancelled:
            partial = cli_result.final_text or "".join(streamed_text_parts).strip()
            await self._persist_and_emit_item(
                rid,
                HarnessTimelineItem(
                    item_id=resp_item_id,
                    kind="summary",
                    status="failed",
                    title=adapter_label,
                    text=partial or f"Cancelled ({active.cancel_reason}).",
                    goal_verified=False,
                    duration_ms=duration_ms,
                ),
            )
            return (False, True, partial, cli_result.error)

        await self._capture_workspace_checkpoint(active)

        final_text = (
            cli_result.final_text
            or "".join(streamed_text_parts).strip()
            or cli_result.error
            or "Turn completed."
        )
        if not current_turn_finalized:
            await self._persist_and_emit_item(
                rid,
                HarnessTimelineItem(
                    item_id=resp_item_id,
                    kind="summary",
                    status="completed" if cli_result.ok else "failed",
                    title=adapter_label,
                    text=final_text,
                    goal_verified=True if cli_result.ok else False,
                    duration_ms=duration_ms,
                ),
            )

        effective_error = cli_result.error
        if not cli_result.ok:
            drained_queued = len(active.queued_cli_turns)
            if drained_queued > 0:
                active.queued_cli_turns.clear()
            total_aborted = int(getattr(cli_result, "aborted_followups", 0) or 0) + drained_queued
            if total_aborted > 0:
                followup_msg = (
                    f"Turn failed ({effective_error or final_text}); "
                    f"{total_aborted} queued follow-up turn(s) were not executed."
                )
                await self._persist_and_emit_item(
                    rid,
                    HarnessTimelineItem(
                        item_id=f"followup-err-{new_id()[:8]}",
                        kind="summary",
                        status="failed",
                        title="Queued follow-up aborted",
                        text=followup_msg,
                        goal_verified=False,
                    ),
                )
                if not effective_error or "follow-up" not in effective_error.lower():
                    effective_error = followup_msg
                final_text = followup_msg

        return (cli_result.ok, False, final_text, effective_error)

    async def _execute_cli_run(
        self,
        active: _ActiveRun,
        *,
        prompt: str,
        attachments: list[dict[str, Any]] | None = None,
    ) -> None:
        rid = active.run_id
        adapter: ExternalCliAdapterId = active.adapter  # type: ignore[assignment]
        desc = get_adapter_descriptor(adapter)
        adapter_label = desc.label if desc is not None else adapter
        current_prompt = prompt
        current_attachments = list(attachments or [])

        try:
            while True:
                if active.cancel_requested:
                    await self._finalize_cancelled(active, active.cancel_reason)
                    return

                ok, cancelled, final_text, error = await self._run_single_cli_turn(
                    active,
                    adapter=adapter,
                    adapter_label=adapter_label,
                    prompt=current_prompt,
                    attachments=current_attachments,
                )
                if cancelled or active.cancel_requested:
                    await self._finalize_cancelled(active, active.cancel_reason)
                    return

                if ok and active.queued_cli_turns and not active.cancel_requested:
                    current_prompt, current_attachments = active.queued_cli_turns.pop(0)
                    continue

                now = _utc_now_iso()
                final_status: HarnessRunStatus = "succeeded" if ok else "failed"
                updated = self.store.update_run(
                    rid,
                    status=final_status,
                    cli_session_id=active.cli_session_id,
                    steps_taken=active.steps_taken,
                    goal_verified=True if ok else False,
                    summary=final_text[:500],
                    error=error,
                    finished_at=now,
                )
                if updated is not None:
                    await self._persist_and_emit_run_updated(rid, updated)
                self._runs.pop(rid, None)
                self._signal_run_settled(rid)
                return
        except asyncio.CancelledError:
            await self.delta_coalescer.flush_run(rid)
            await self._finalize_cancelled(active, active.cancel_reason)
        except Exception as exc:
            await self.delta_coalescer.flush_run(rid)
            await self._close_warm_agy_session(rid)
            err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            logger.exception("External CLI Harness run %s failed: %s", rid, err_msg)
            now = _utc_now_iso()
            updated = self.store.update_run(
                rid,
                status="failed",
                goal_verified=False,
                summary=f"Run failed: {err_msg}",
                error=err_msg,
                finished_at=now,
            )
            if updated is not None:
                await self._persist_and_emit_run_updated(rid, updated)
            self._runs.pop(rid, None)
            self._signal_run_settled(rid)

    async def _execute_run(self, active: _ActiveRun) -> None:
        rid = active.run_id
        started = time.perf_counter()
        active.checkpoint_captured_this_turn = False
        assert active.planner is not None
        effective_goal = (
            format_prompt_with_attachments(active.goal, active.attachments)
            if active.attachments
            else active.goal
        )
        run_step_budget = (
            active.turn_step_budget if active.turn_step_budget is not None else active.max_steps
        )
        try:
            with scoped_model_route(active.model_route):
                try:
                    result = await active.planner.run_task(
                        effective_goal,
                        task_id=rid,
                        max_steps=run_step_budget,
                    )
                except Exception as first_exc:
                    if _is_local_provider_unreachable(
                        exc=first_exc
                    ) and await self._maybe_fallback_to_cloud(active, str(first_exc)):
                        result = await active.planner.run_task(
                            effective_goal,
                            task_id=rid,
                            max_steps=run_step_budget,
                        )
                    else:
                        raise

                if _is_local_provider_unreachable(
                    result=result
                ) and await self._maybe_fallback_to_cloud(
                    active,
                    result.error or result.summary or "Local planner endpoint unreachable",
                ):
                    result = await active.planner.run_task(
                        effective_goal,
                        task_id=rid,
                        max_steps=run_step_budget,
                    )
            await self.delta_coalescer.flush_run(rid)

            if active.cancel_requested or result.status == "cancelled":
                await self._finalize_cancelled(active, active.cancel_reason)
                return

            now = _utc_now_iso()
            if active.interaction_mode is InteractionMode.PLAN and result.status != "cancelled":
                # In plan mode, pause in awaiting_plan so user can promote plan -> execute.
                final_status: HarnessRunStatus = "awaiting_plan"
                final_verified: bool | None = None
                summary_text = result.summary or (
                    f"Plan ready with {len(active.proposed_plan)} proposed step(s)."
                    if active.proposed_plan
                    else "Plan mode completed; ready to execute."
                )
                updated = self.store.update_run(
                    rid,
                    status=final_status,
                    steps_taken=max(active.steps_taken, active.step_offset + result.steps_taken),
                    goal_verified=final_verified,
                    verification_scope=result.verification_scope,
                    summary=summary_text,
                )
                if updated is not None:
                    await self._persist_and_emit_run_updated(
                        rid,
                        updated,
                        extra={"proposed_step_count": len(active.proposed_plan)},
                    )
                self._signal_run_settled(rid)
                return

            # Ensure checkpoint capture runs even when TaskPlanner exits via max_steps/error.
            await self._capture_workspace_checkpoint(active)

            total_steps = max(active.steps_taken, active.step_offset + result.steps_taken)
            active.steps_taken = total_steps
            duration_ms = int((time.perf_counter() - started) * 1000.0)

            # Clean resumable paused state when Clea Local reaches its step budget.
            if result.abort_reason == "step_budget_exceeded":
                paused_summary = (
                    f"Paused after {total_steps} step(s) because the step limit was reached. "
                    "Progress has been saved — send a steering/continuation message to keep going."
                )
                await self._persist_and_emit_item(
                    rid,
                    HarnessTimelineItem(
                        item_id=f"paused-{new_id()[:8]}",
                        kind="summary",
                        status="paused",
                        title="Step limit reached",
                        text=paused_summary,
                        goal_verified=False,
                        verification_scope=result.verification_scope,
                        duration_ms=duration_ms,
                    ),
                )
                updated = self.store.update_run(
                    rid,
                    status="paused",
                    steps_taken=total_steps,
                    goal_verified=False,
                    verification_scope=result.verification_scope,
                    summary=paused_summary,
                    error="step_limit_reached",
                    finished_at=None,
                )
                if updated is not None:
                    await self._persist_and_emit_run_updated(
                        rid,
                        updated,
                        extra={"step_limit_reached": True},
                    )
                self._signal_run_settled(rid)
                return

            final_status = "succeeded" if result.status == "succeeded" else "failed"
            summary_text = result.summary or (
                "Completed run." if result.goal_verified else "Could not verify goal completion."
            )
            await self._persist_and_emit_item(
                rid,
                HarnessTimelineItem(
                    item_id=f"summary-{new_id()[:8]}",
                    kind="summary",
                    status="completed" if result.goal_verified else "failed",
                    title="Verification summary",
                    text=summary_text,
                    goal_verified=result.goal_verified,
                    verification_scope=result.verification_scope,
                    duration_ms=duration_ms,
                ),
            )
            updated = self.store.update_run(
                rid,
                status=final_status,
                steps_taken=total_steps,
                goal_verified=result.goal_verified,
                verification_scope=result.verification_scope,
                summary=summary_text,
                error=result.error,
                finished_at=now,
            )
            if updated is not None:
                await self._persist_and_emit_run_updated(rid, updated)
            self._runs.pop(rid, None)
            self._signal_run_settled(rid)
        except asyncio.CancelledError:
            await self.delta_coalescer.flush_run(rid)
            await self._finalize_cancelled(active, active.cancel_reason)
        except Exception as exc:
            await self.delta_coalescer.flush_run(rid)
            await self._close_warm_agy_session(rid)
            err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            logger.exception("Harness run %s failed: %s", rid, err_msg)
            now = _utc_now_iso()
            updated = self.store.update_run(
                rid,
                status="failed",
                goal_verified=False,
                summary=f"Run failed: {err_msg}",
                error=err_msg,
                finished_at=now,
            )
            if updated is not None:
                await self._persist_and_emit_run_updated(rid, updated)
            self._runs.pop(rid, None)
            self._signal_run_settled(rid)

    async def _finalize_cancelled(self, active: _ActiveRun, reason: str) -> None:
        rid = active.run_id
        await self._close_warm_agy_session(rid)
        await self._resolve_all_pending_approvals(active, "deny", reason="user")
        now = _utc_now_iso()
        summary_text = f"Run cancelled ({reason})."
        updated = self.store.update_run(
            rid,
            status="cancelled",
            goal_verified=False,
            summary=summary_text,
            error=reason,
            finished_at=now,
        )
        if updated is not None:
            await self._persist_and_emit_run_updated(rid, updated, extra={"reason": reason})
        self._runs.pop(rid, None)
        self._signal_run_settled(rid)

    async def steer_run(
        self,
        run_id: str,
        instruction: str,
        *,
        attachments: list[HarnessAttachment] | None = None,
    ) -> dict[str, Any]:
        """Queue mid-flight steering or launch a resumed follow-up turn for external CLI runs."""
        cleaned = instruction.strip()
        if not cleaned:
            return {
                "ok": False,
                "run_id": run_id,
                "accepted": False,
                "message": "Steering instruction must not be empty.",
            }

        turn_attachments = _normalize_attachments_list(attachments)
        active = self._runs.get(run_id)
        run_raw = self.store.get_run(run_id)
        adapter_str = (
            active.adapter
            if active is not None
            else str((run_raw or {}).get("adapter") or "clea_local")
        )

        if is_external_cli_adapter(adapter_str):
            if run_raw is None and active is None:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "accepted": False,
                    "message": f"No Harness run found with run_id '{run_id}'.",
                }

            if turn_attachments:
                existing_atts = list(
                    active.attachments
                    if active is not None
                    else (run_raw.get("attachments") if run_raw is not None else [])
                )
                merged_atts = [*existing_atts, *turn_attachments]
                self.store.update_run(run_id, attachments=merged_atts)
                if active is not None:
                    active.attachments = merged_atts

            steer_result = (
                {"attachments": [a.get("name") for a in turn_attachments]}
                if turn_attachments
                else None
            )
            await self._persist_and_emit_item(
                run_id,
                HarnessTimelineItem(
                    item_id=f"steer-{new_id()[:8]}",
                    kind="steering",
                    status="completed",
                    title="Follow-up prompt",
                    text=cleaned,
                    result=steer_result,
                ),
            )

            if active is not None and active.task is not None and not active.task.done():
                active.queued_steering.append(cleaned)
                active.queued_cli_turns.append((cleaned, turn_attachments))
                return {
                    "ok": True,
                    "run_id": run_id,
                    "accepted": True,
                    "message": "Follow-up prompt queued for next turn.",
                }

            assert run_raw is not None
            if active is None:
                ws_raw = run_raw.get("workspace_path")
                ssh_host_val: str | None = None
                remote_path_val: str | None = None
                workspace_path_str: str | None = None
                ws_root: Path | None = None
                if ws_raw and is_ssh_workspace_uri(str(ws_raw)):
                    ssh_host_val, parsed_remote = parse_ssh_workspace_uri(str(ws_raw))
                    remote_path_val = parsed_remote or None
                    workspace_path_str = format_ssh_workspace_uri(ssh_host_val, remote_path_val)
                elif ws_raw:
                    ws_root = Path(str(ws_raw)).expanduser().resolve()
                    workspace_path_str = str(ws_root)
                imode = InteractionMode(str(run_raw.get("interaction_mode") or "execute"))
                pmode = RuntimePermissionMode(str(run_raw.get("permission_mode") or "supervised"))
                mroute: HarnessModelRoute = run_raw.get("model_route") or "auto"
                existing_warm = self._warm_agy_sessions.get(run_id)
                active = _ActiveRun(
                    run_id=run_id,
                    goal=str(run_raw.get("goal") or ""),
                    max_steps=int(run_raw["max_steps"])
                    if run_raw.get("max_steps") is not None
                    else 0,
                    interaction_mode=imode,
                    permission_mode=pmode,
                    model_route=mroute,
                    workspace_root=ws_root,
                    workspace_path_str=workspace_path_str,
                    ssh_host=ssh_host_val,
                    remote_path=remote_path_val,
                    planner=None,
                    adapter=adapter_str,  # type: ignore[arg-type]
                    active_model=run_raw.get("active_model")
                    or (existing_warm.model if existing_warm is not None else None),
                    effort=run_raw.get("effort")
                    or (existing_warm.effort if existing_warm is not None else None),
                    json_schema=(existing_warm.json_schema if existing_warm is not None else None),
                    goal_mode=run_raw.get("goal_mode") or "auto",
                    cli_session_id=run_raw.get("cli_session_id"),
                    attachments=list(run_raw.get("attachments") or []),
                    provider_route=str(run_raw.get("provider_route") or f"cli:{adapter_str}"),
                    cancel_event=asyncio.Event(),
                    steps_taken=int(run_raw.get("steps_taken") or 0),
                    turn_index=len(self.store.list_checkpoints(run_id)),
                )
                self._runs[run_id] = active
            else:
                if run_raw.get("cli_session_id") and not active.cli_session_id:
                    active.cli_session_id = str(run_raw["cli_session_id"])
                active.cancel_requested = False
                active.cancel_event = asyncio.Event()

            self._mark_run_active_for_waiters(run_id)
            updated = self.store.update_run(
                run_id,
                status="running",
                error=None,
                finished_at=None,
                summary="Running follow-up turn...",
            )
            if updated is not None:
                await self._persist_and_emit_run_updated(run_id, updated)

            active.task = asyncio.create_task(
                self._execute_cli_run(
                    active,
                    prompt=cleaned,
                    attachments=turn_attachments,
                ),
                name=f"harness-cli-resume-{run_id[:8]}",
            )
            return {
                "ok": True,
                "run_id": run_id,
                "accepted": True,
                "message": "Follow-up turn started.",
            }

        # Resume paused clea_local runs (either in-memory or reconstructed after restart).
        is_paused = (
            run_raw is not None
            and str(run_raw.get("status") or "") == "paused"
            and (active is None or active.task is None or active.task.done())
        )
        if is_paused and run_raw is not None:
            if active is None:
                ws_raw = run_raw.get("workspace_path")
                ws_root = (
                    Path(str(ws_raw)).expanduser().resolve()
                    if (ws_raw and not is_ssh_workspace_uri(str(ws_raw)))
                    else None
                )
                imode = InteractionMode(str(run_raw.get("interaction_mode") or "execute"))
                pmode = RuntimePermissionMode(str(run_raw.get("permission_mode") or "supervised"))
                mroute = run_raw.get("model_route") or "auto"
                provider, provider_route = self._select_provider_for_route(run_id, mroute)
                active = _ActiveRun(
                    run_id=run_id,
                    goal=str(run_raw.get("goal") or ""),
                    max_steps=int(
                        run_raw["max_steps"]
                        if run_raw.get("max_steps") is not None
                        else load_harness_max_steps()
                    ),
                    interaction_mode=imode,
                    permission_mode=pmode,
                    model_route=mroute,
                    workspace_root=ws_root,
                    workspace_path_str=str(ws_raw) if ws_raw else None,
                    planner=None,
                    adapter="clea_local",
                    attachments=list(run_raw.get("attachments") or []),
                    provider_route=provider_route,
                    steps_taken=int(run_raw.get("steps_taken") or 0),
                    turn_index=len(self.store.list_checkpoints(run_id)),
                )
                self._runs[run_id] = active

            if turn_attachments:
                active.attachments = [*active.attachments, *turn_attachments]
                self.store.update_run(run_id, attachments=active.attachments)
            effective_instruction = (
                format_prompt_with_attachments(cleaned, turn_attachments)
                if turn_attachments
                else cleaned
            )
            await self._persist_and_emit_item(
                run_id,
                HarnessTimelineItem(
                    item_id=f"steer-{new_id()[:8]}",
                    kind="steering",
                    status="completed",
                    title="Continuation instruction",
                    text=cleaned,
                    result=(
                        {"attachments": [a.get("name") for a in turn_attachments]}
                        if turn_attachments
                        else None
                    ),
                ),
            )

            fresh_budget = load_harness_max_steps()
            prior_steps = max(active.steps_taken, int(run_raw.get("steps_taken") or 0))
            prev_goal = str(run_raw.get("goal") or active.goal or "").strip()
            prev_summary = str(run_raw.get("summary") or "").strip()
            active.goal = (
                f"Previous goal: {prev_goal}\n"
                f"Progress so far: {prev_summary or 'Paused at step limit.'}\n"
                f"Continuation instruction: {effective_instruction}"
            )
            active.step_offset = prior_steps
            active.steps_taken = prior_steps
            active.turn_step_budget = fresh_budget
            active.max_steps = prior_steps + fresh_budget
            active.cancel_requested = False
            active.checkpoint_captured_this_turn = False
            active.queued_steering.append(cleaned)

            # Give resumed/steered turns a fresh per-turn cloud input cap (while keeping
            # cumulative daily spend intact on the shared CloudBudgetTracker).
            self.model_router.budget.reset_run(run_id)
            provider, provider_route = self._select_provider_for_route(run_id, active.model_route)
            active.provider_route = provider_route
            active.active_model = self._resolve_active_model_label(
                adapter="clea_local",
                provider=provider,
            )
            active.planner = self._make_planner_for_run(
                run_id=run_id,
                provider=provider,
                provider_route=provider_route,
                model_route=active.model_route,
                interaction_mode=active.interaction_mode,
                permission_mode=active.permission_mode,
                workspace_root=active.workspace_root,
                max_steps=fresh_budget,
                hook_pipeline=self._build_run_hook_pipeline(active),
                goal_mode=active.goal_mode,
                forbid_unscoped_writes=(active.workspace_root is None),
            )
            self._mark_run_active_for_waiters(run_id)
            updated = self.store.update_run(
                run_id,
                status="running",
                error=None,
                finished_at=None,
                max_steps=active.max_steps,
                provider_route=provider_route,
                active_model=active.active_model,
                summary="Resumed paused run with steering instruction.",
            )
            if updated is not None:
                await self._persist_and_emit_run_updated(
                    run_id,
                    updated,
                    extra={"resumed_from_paused": True},
                )
            active.task = asyncio.create_task(
                self._execute_run(active),
                name=f"harness-run-resume-{run_id[:8]}",
            )
            return {
                "ok": True,
                "run_id": run_id,
                "accepted": True,
                "message": "Resumed paused run with steering instruction.",
            }

        if active is None:
            return {
                "ok": False,
                "run_id": run_id,
                "accepted": False,
                "message": f"No active Harness run found with run_id '{run_id}'.",
            }
        if turn_attachments:
            active.attachments = [*active.attachments, *turn_attachments]
            self.store.update_run(run_id, attachments=active.attachments)
        effective_instruction = (
            format_prompt_with_attachments(cleaned, turn_attachments)
            if turn_attachments
            else cleaned
        )
        active.queued_steering.append(cleaned)
        if active.task is not None and not active.task.done() and active.planner is not None:
            await active.planner.steer(run_id, effective_instruction)
        else:
            active.goal = f"{active.goal}\n[Steering]: {effective_instruction}"
        await self._persist_and_emit_item(
            run_id,
            HarnessTimelineItem(
                item_id=f"steer-{new_id()[:8]}",
                kind="steering",
                status="completed",
                title="Steering instruction",
                text=cleaned,
                result=(
                    {"attachments": [a.get("name") for a in turn_attachments]}
                    if turn_attachments
                    else None
                ),
            ),
        )
        return {
            "ok": True,
            "run_id": run_id,
            "accepted": True,
            "message": "Steering instruction queued.",
        }

    async def cancel_run(self, run_id: str, reason: str = "user_cancelled") -> dict[str, Any]:
        """Cancel an active or awaiting-plan Harness run immediately."""
        active = self._runs.get(run_id)
        if active is None:
            await self._close_warm_agy_session(run_id)
            run_raw = self.store.get_run(run_id)
            if run_raw is None:
                return {
                    "ok": False,
                    "run_id": run_id,
                    "cancelled": False,
                    "status": "not_found",
                    "message": f"No Harness run found with run_id '{run_id}'.",
                }
            return {
                "ok": False,
                "run_id": run_id,
                "cancelled": False,
                "status": str(run_raw["status"]),
                "message": f"Harness run '{run_id}' is not active (status={run_raw['status']}).",
            }

        active.cancel_requested = True
        active.cancel_reason = reason or "user_cancelled"
        await self._resolve_all_pending_approvals(active, "deny", reason="user")
        if active.cancel_event is not None:
            active.cancel_event.set()
        if active.planner is not None:
            await active.planner.cancel(run_id, reason=active.cancel_reason)
        if active.task is not None and not active.task.done():
            if is_external_cli_adapter(active.adapter):
                try:
                    await asyncio.wait_for(asyncio.shield(active.task), timeout=2.0)
                except TimeoutError:
                    active.task.cancel()
                    try:
                        await asyncio.wait_for(asyncio.shield(active.task), timeout=1.5)
                    except TimeoutError:
                        return {
                            "ok": False,
                            "run_id": run_id,
                            "cancelled": False,
                            "status": "cancelling",
                            "message": (
                                f"Cancellation requested for run '{run_id}', "
                                "but task did not stop within timeout."
                            ),
                        }
                    except (asyncio.CancelledError, Exception):
                        pass
                except (asyncio.CancelledError, Exception):
                    pass
            else:
                active.task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(active.task), timeout=2.0)
                except TimeoutError:
                    return {
                        "ok": False,
                        "run_id": run_id,
                        "cancelled": False,
                        "status": "cancelling",
                        "message": (
                            f"Cancellation requested for run '{run_id}', "
                            "but task did not stop within timeout."
                        ),
                    }
                except (asyncio.CancelledError, Exception):
                    pass
        else:
            await self._finalize_cancelled(active, active.cancel_reason)
        return {
            "ok": True,
            "run_id": run_id,
            "cancelled": True,
            "status": "cancelled",
            "message": f"Run '{run_id}' cancelled ({active.cancel_reason}).",
        }

    async def delete_run(self, run_id: str) -> dict[str, Any]:
        """Cancel *run_id* if active, remove cached state and DB rows, and emit deletion event."""
        if run_id in self._runs:
            await self.cancel_run(run_id, reason="user_deleted")
        await self._close_warm_agy_session(run_id)
        self._runs.pop(run_id, None)
        self._signal_run_settled(run_id)
        self._run_settled_events.pop(run_id, None)
        self._artifacts_by_run.pop(run_id, None)
        self.output_hub.clear_run(run_id)
        self.model_router.budget.reset_run(run_id)
        deleted = self.store.delete_run(run_id)
        if deleted:
            await self._emit(HarnessRunDeletedEvent(data=HarnessRunDeletedData(run_id=run_id)))
        return {"ok": True, "run_id": run_id, "deleted": deleted}

    async def clear_runs(self, *, include_active: bool = False) -> dict[str, Any]:
        """Delete terminal runs (or all runs when ``include_active=True``) and broadcast removal."""
        if include_active:
            for rid in list(self._runs.keys()):
                await self.cancel_run(rid, reason="user_cleared")
        deleted_ids = self.store.clear_runs(include_active=include_active)
        for rid in deleted_ids:
            await self._close_warm_agy_session(rid)
            self._runs.pop(rid, None)
            self._signal_run_settled(rid)
            self._run_settled_events.pop(rid, None)
            self._artifacts_by_run.pop(rid, None)
            self.output_hub.clear_run(rid)
            self.model_router.budget.reset_run(rid)
            await self._emit(HarnessRunDeletedEvent(data=HarnessRunDeletedData(run_id=rid)))
        return {"ok": True, "deleted_ids": deleted_ids, "deleted_count": len(deleted_ids)}

    async def set_mode(
        self,
        run_id: str,
        *,
        interaction_mode: HarnessInteractionMode | None = None,
        permission_mode: HarnessPermissionMode | None = None,
        model_route: HarnessModelRoute | None = None,
    ) -> HarnessRunSummary | None:
        """Update interaction/permission/route modes, promoting ``plan -> execute`` when paused."""
        run_raw = self.store.get_run(run_id)
        if run_raw is None:
            return None

        updates: dict[str, Any] = {}
        active = self._runs.get(run_id)
        promote_to_execute = False

        if interaction_mode is not None:
            imode = InteractionMode(interaction_mode)
            updates["interaction_mode"] = imode.value
            if active is not None:
                prev_imode = active.interaction_mode
                active.interaction_mode = imode
                if active.planner is not None:
                    active.planner.interaction_mode = imode
                if (
                    prev_imode is InteractionMode.PLAN
                    and imode is InteractionMode.EXECUTE
                    and run_raw["status"] == "awaiting_plan"
                ):
                    promote_to_execute = True
            elif (
                str(run_raw.get("interaction_mode") or "") == InteractionMode.PLAN.value
                and imode is InteractionMode.EXECUTE
                and run_raw["status"] == "awaiting_plan"
                and not is_external_cli_adapter(str(run_raw.get("adapter") or "clea_local"))
            ):
                # Reconstruct an in-memory run after restart so awaiting_plan promotes cleanly.
                eff_pmode = RuntimePermissionMode(
                    permission_mode or str(run_raw.get("permission_mode") or "supervised")
                )
                eff_route: HarnessModelRoute = model_route or run_raw.get("model_route") or "auto"
                ws_raw = run_raw.get("workspace_path")
                ws_root = Path(ws_raw).expanduser().resolve() if ws_raw else None
                provider, provider_route = self._select_provider_for_route(run_id, eff_route)
                dummy_pipe = HookPipeline()
                planner = self._make_planner_for_run(
                    run_id=run_id,
                    provider=provider,
                    provider_route=provider_route,
                    model_route=eff_route,
                    interaction_mode=imode,
                    permission_mode=eff_pmode,
                    workspace_root=ws_root,
                    max_steps=int(run_raw.get("max_steps") or load_harness_max_steps()),
                    hook_pipeline=dummy_pipe,
                )
                active = _ActiveRun(
                    run_id=run_id,
                    goal=str(run_raw.get("goal") or ""),
                    max_steps=int(run_raw.get("max_steps") or load_harness_max_steps()),
                    interaction_mode=imode,
                    permission_mode=eff_pmode,
                    model_route=eff_route,
                    workspace_root=ws_root,
                    planner=planner,
                    provider_route=provider_route,
                )
                assert active.planner is not None
                active.planner.hook_pipeline = self._build_run_hook_pipeline(active)
                self._runs[run_id] = active
                updates["provider_route"] = provider_route
                promote_to_execute = True

        if permission_mode is not None:
            pmode = RuntimePermissionMode(permission_mode)
            updates["permission_mode"] = pmode.value
            if active is not None:
                active.permission_mode = pmode
                if active.planner is not None:
                    active.planner.permission_mode = pmode

        if model_route is not None:
            updates["model_route"] = model_route
            if not is_external_cli_adapter(str(run_raw.get("adapter") or "clea_local")):
                provider, provider_route = self._select_provider_for_route(run_id, model_route)
                updates["provider_route"] = provider_route
                updates["active_model"] = self._resolve_active_model_label(
                    adapter="clea_local",
                    provider=provider,
                )
                if active is not None:
                    active.model_route = model_route
                    active.provider_route = provider_route
                    active.active_model = updates["active_model"]
                    if active.planner is not None:
                        active.planner._provider = self._wrap_metered_provider(
                            run_id,
                            provider,
                            provider_route,
                            model_route=model_route,
                        )
            elif active is not None:
                active.model_route = model_route

        if interaction_mode is not None or permission_mode is not None:
            if run_id in self._warm_agy_sessions:
                await self._close_warm_agy_session(run_id)

        if promote_to_execute and active is not None:
            updates["status"] = "running"
            updates["summary"] = "Promoted from plan to execute."
            self._mark_run_active_for_waiters(run_id)

        updated = self.store.update_run(run_id, **updates)
        if updated is None:
            return None
        await self._persist_and_emit_run_updated(
            run_id,
            updated,
            extra={
                "mode_changed": True,
                "promoted_to_execute": promote_to_execute,
            },
        )
        latest = self.store.get_run(run_id) or updated

        if promote_to_execute and active is not None and not active.cancel_requested:
            if active.workspace_root is not None and active.baseline_ref is None:
                active.baseline_ref = await asyncio.to_thread(
                    self.checkpoint_service.capture_baseline,
                    active.run_id,
                    active.workspace_root,
                )
            # Give resumed/steered turns a fresh per-turn cloud input cap (while keeping
            # cumulative daily spend intact on the shared CloudBudgetTracker).
            self.model_router.budget.reset_run(run_id)
            provider, provider_route = self._select_provider_for_route(run_id, active.model_route)
            active.provider_route = provider_route
            active.planner = self._make_planner_for_run(
                run_id=run_id,
                provider=provider,
                provider_route=provider_route,
                model_route=active.model_route,
                interaction_mode=active.interaction_mode,
                permission_mode=active.permission_mode,
                workspace_root=active.workspace_root,
                max_steps=active.max_steps,
                hook_pipeline=self._build_run_hook_pipeline(active),
            )
            active.steps_taken = max(active.steps_taken, int(run_raw.get("steps_taken") or 0))
            active.cancel_requested = False
            active.task = asyncio.create_task(
                self._execute_run(active),
                name=f"harness-run-exec-{run_id[:8]}",
            )

        return _dict_to_run_summary(latest)

    # ------------------------------------------------------------------ approvals

    async def request_approval(
        self,
        run_id: str,
        *,
        tool: str,
        arguments: dict[str, Any],
        risk_level: RiskTier,
        timeout_seconds: float | None = None,
        reason: str = "",
        effective_effect: ToolEffect = "os_mutate",
        inside_workspace: bool | None = None,
    ) -> ApprovalDecision:
        """Pause *run_id* on a run-scoped approval future until resolved or timed out."""
        active = self._runs.get(run_id)
        if active is None:
            return "deny"
        loop = asyncio.get_running_loop()
        approval_id = new_id()
        item_id = f"approval-{approval_id[:8]}"
        timeout = self._approval_timeout if timeout_seconds is None else max(0.05, timeout_seconds)
        args_dict = _sanitize_audit_arguments(tool, arguments)
        fut: asyncio.Future[ApprovalDecision] = loop.create_future()
        pending = _PendingApproval(
            approval_id=approval_id,
            item_id=item_id,
            tool=tool,
            arguments=args_dict,
            risk_level=risk_level,
            timeout_seconds=timeout,
            reason=reason,
            future=fut,
            effective_effect=effective_effect,
            inside_workspace=inside_workspace,
        )
        active.pending_approvals[approval_id] = pending

        item = HarnessTimelineItem(
            item_id=item_id,
            kind="approval",
            status="pending",
            title=f"Approval required: {tool}",
            text=reason,
            tool=tool,
            arguments=args_dict,
            approval_id=approval_id,
            risk_level=risk_level,
        )
        await self._persist_and_emit_item(run_id, item)
        updated_run = self.store.update_run(run_id, status="awaiting_approval")
        if updated_run is not None:
            await self._persist_and_emit_run_updated(run_id, updated_run)
        app_req_data = HarnessApprovalRequestedData(
            run_id=run_id,
            seq=0,
            approval_id=approval_id,
            item_id=item_id,
            tool=tool,
            arguments=args_dict,
            risk_level=risk_level,
            timeout_seconds=timeout,
            reason=reason,
        )
        req_ev = self.store.append_event(
            run_id,
            "approval_requested",
            app_req_data.model_dump(mode="json"),
            item_id=item_id,
        )
        await self._emit(
            HarnessApprovalRequestedEvent(
                data=app_req_data.model_copy(update={"seq": int(req_ev["seq"])})
            )
        )

        decision: ApprovalDecision = "deny"
        try:
            decision = await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
        except TimeoutError:
            if pending.resolving or fut.done():
                decision = fut.result() if fut.done() else "deny"
            else:
                pending.resolving = True
                decision = "deny"
                await self._emit_approval_resolved(
                    active,
                    pending,
                    decision="deny",
                    scope="once",
                    reason="timeout",
                )
                if not fut.done():
                    fut.set_result("deny")
        finally:
            active.pending_approvals.pop(approval_id, None)
            if not active.cancel_requested and not active.pending_approvals:
                restored = self.store.update_run(run_id, status="running")
                if restored is not None:
                    await self._persist_and_emit_run_updated(run_id, restored)
        return decision

    async def _emit_approval_resolved(
        self,
        active: _ActiveRun,
        pending: _PendingApproval,
        *,
        decision: ApprovalDecision,
        scope: HarnessApprovalScope,
        reason: ApprovalReason,
    ) -> None:
        item = HarnessTimelineItem(
            item_id=pending.item_id,
            kind="approval",
            status="approved" if decision == "allow" else "denied",
            title=f"Approval {decision}: {pending.tool}",
            text=f"Resolved ({reason}, scope={scope}).",
            tool=pending.tool,
            arguments=pending.arguments,
            approval_id=pending.approval_id,
            risk_level=pending.risk_level,
            decision=decision,
            scope=scope,
        )
        await self._persist_and_emit_item(active.run_id, item)
        res_data = HarnessApprovalResolvedData(
            run_id=active.run_id,
            seq=0,
            approval_id=pending.approval_id,
            item_id=pending.item_id,
            decision=decision,
            scope=scope,
            reason=reason,
        )
        res_ev = self.store.append_event(
            active.run_id,
            "approval_resolved",
            res_data.model_dump(mode="json"),
            item_id=pending.item_id,
        )
        await self._emit(
            HarnessApprovalResolvedEvent(
                data=res_data.model_copy(update={"seq": int(res_ev["seq"])})
            )
        )

    async def _resolve_all_pending_approvals(
        self,
        active: _ActiveRun,
        decision: ApprovalDecision,
        *,
        reason: ApprovalReason,
    ) -> None:
        pendings = list(active.pending_approvals.values())
        active.pending_approvals.clear()
        for pending in pendings:
            if pending.resolving or pending.future.done():
                continue
            pending.resolving = True
            await self._emit_approval_resolved(
                active,
                pending,
                decision=decision,
                scope="once",
                reason=reason,
            )
            if not pending.future.done():
                pending.future.set_result(decision)

    async def resolve_approval(
        self,
        run_id: str,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        scope: HarnessApprovalScope = "once",
    ) -> dict[str, Any]:
        """Resolve a pending per-run approval future with strict causal event ordering."""
        active = self._runs.get(run_id)
        if active is None:
            return {
                "ok": False,
                "run_id": run_id,
                "approval_id": approval_id,
                "decision": decision,
                "scope": scope,
                "resolved": False,
                "error": f"No active Harness run found with run_id '{run_id}'.",
            }
        pending = active.pending_approvals.get(approval_id)
        if pending is None or pending.resolving or pending.future.done():
            return {
                "ok": False,
                "run_id": run_id,
                "approval_id": approval_id,
                "decision": decision,
                "scope": scope,
                "resolved": False,
                "error": f"Unknown or already resolved approval '{approval_id}'.",
            }
        pending.resolving = True
        effective_scope: HarnessApprovalScope = "once"
        if (
            decision == "allow"
            and scope == "session_workspace"
            and pending.effective_effect == "workspace_write"
            and pending.inside_workspace is True
        ):
            active.approved_workspace_tools.add(pending.tool)
            effective_scope = "session_workspace"
        # Emit approval_resolved BEFORE waking the waiting task so downstream tool
        # items and terminal run_updated events never overtake approval_resolved.
        await self._emit_approval_resolved(
            active,
            pending,
            decision=decision,
            scope=effective_scope,
            reason="user",
        )
        if not pending.future.done():
            pending.future.set_result(decision)
        return {
            "ok": True,
            "run_id": run_id,
            "approval_id": approval_id,
            "decision": decision,
            "scope": effective_scope,
            "resolved": True,
        }

    # ------------------------------------------------------------------ shutdown

    async def close(self) -> None:
        """Cancel active runs, preserve paused ``awaiting_plan`` runs, flush, and checkpoint."""
        for rid, active in list(self._runs.items()):
            run_row = self.store.get_run(rid)
            is_paused_plan = (
                run_row is not None
                and str(run_row.get("status") or "") in {"awaiting_plan", "paused"}
                and (active.task is None or active.task.done())
            )
            if is_paused_plan:
                self._runs.pop(rid, None)
                self._signal_run_settled(rid)
                continue
            with contextlib.suppress(Exception):
                await self.cancel_run(rid, reason="daemon_shutdown")
        for rid in list(self._warm_agy_sessions.keys()):
            await self._close_warm_agy_session(rid)
        for rid in list(self._run_settled_events.keys()):
            self._signal_run_settled(rid)
        with contextlib.suppress(Exception):
            await self.delta_coalescer.close()
        self.output_hub.clear_all()
        await asyncio.to_thread(self.store.close)
