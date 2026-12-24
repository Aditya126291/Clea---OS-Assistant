"""Stateless grounded TaskPlanner running inside CleaDaemon.

Separates multi-step desktop, browser, and MCP workflow execution from the thin
Gemini Live voice front-end. Uses ``gemini-3.8-flash`` (overridable via
``CLEA_PLANNER_MODEL``) through Clea's ``LLMProvider`` abstraction, dynamically
routes up to 12 relevant MCP tools per goal, strictly forbids ungrounded raw
coordinate clicking, enforces Clea's grounded escalation ladder
(``Tier 0 MCP -> Tier 1 MV3/CDP b# -> Tier 2 COM UIA e# -> Tier 3a WinRT OCR o#``
``-> Tier 3b Cloud Flash v#``),
and guarantees deterministic loop-break, mid-flight steering, and cancellation.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from clea.core.circuit_breaker import (
    should_escalate_view_unchanged,
    snapshot_progress_signature,
)
from clea.core.protocol import (
    TaskProgressData,
    TaskRunResult,
    VerificationScope,
    new_id,
)
from clea.mcp.host import McpClientHost
from clea.mcp.router import DEFAULT_MAX_MCP_TOOLS
from clea.memory.working import compact_superseded_ui_artifacts
from clea.providers.base import LLMProvider, Message, ToolCall
from clea.tools.registry import AuditLogger, ToolDefinition, ToolRegistry

logger = logging.getLogger(__name__)

DEFAULT_PLANNER_MODEL = "gemini-3.8-flash"
DEFAULT_MAX_PLANNER_STEPS = 12
DEFAULT_MAX_CONSECUTIVE_NOOPS = 2

_UNGROUNDED_GUI_ACTIONS: frozenset[str] = frozenset(
    {"click_at", "double_click", "double_click_at", "right_click", "right_click_at", "move"}
)
_GROUNDED_REF_RE = re.compile(r"^[beov]\d+$", re.IGNORECASE)

# Registry tools intentionally exposed to TaskPlanner (excludes raw screenshot/vision dump
# tools like inspect_screen/look_at_screen so raw PNGs never leak back into Voice).
_PLANNER_REGISTRY_ALLOWLIST: tuple[str, ...] = (
    "open_url",
    "open_or_focus_app",
    "control_media_volume",
    "manage_window",
    "control_system",
    "ui_snapshot",
    "ui_act",
    "ui_batch",
    "gui_action",
    "locate_visual_target",
    "read_clipboard",
    "write_clipboard",
    "transform_clipboard",
    "save_clipboard_to_file",
    "open_path_or_url",
    "search_files",
    "manage_file",
    "inspect_git_workspace",
    "set_timer",
    "set_reminder",
)
_PLANNER_REGISTRY_ALLOWLIST_SET: frozenset[str] = frozenset(_PLANNER_REGISTRY_ALLOWLIST)

_DETERMINISTIC_LOCAL_MUTATING_TOOLS: frozenset[str] = frozenset(
    {
        "write_clipboard",
        "transform_clipboard",
        "save_clipboard_to_file",
        "open_path_or_url",
        "manage_file",
        "set_timer",
        "set_reminder",
    }
)

_MUTATING_DESKTOP_TOOLS: frozenset[str] = frozenset(
    {
        "ui_act",
        "ui_batch",
        "gui_action",
        "open_url",
        "open_or_focus_app",
        "control_media_volume",
        "manage_window",
        "control_system",
        "write_clipboard",
        "transform_clipboard",
        "save_clipboard_to_file",
        "open_path_or_url",
        "manage_file",
        "set_timer",
        "set_reminder",
    }
)

_PLANNER_SYSTEM_PROMPT = (
    "You are Clea's stateless grounded Desktop & MCP TaskPlanner executing a user goal inside "
    "CleaDaemon.\n"
    "## Grounded Escalation Ladder (STRICT ORDER)\n"
    "1. **Tier 0 — MCP Tools (`<server>__<tool>`):** Whenever a matching MCP tool is available "
    "in your tool list, ALWAYS call it directly first (~200 ms deterministic execution, zero "
    "fragile GUI clicks).\n"
    "2. **Tier 1 — Browser DOM (`b#`):** For web apps, browsers, or installed PWAs, use "
    "`open_url` or `ui_snapshot` -> `ui_act` / `ui_batch` on `b#` refs.\n"
    "3. **Tier 2 — COM UIA (`e#`):** For native Windows apps, use `open_or_focus_app` / "
    "`manage_window` / `control_system` / `ui_snapshot` -> `ui_act` / `ui_batch` on `e#` refs.\n"
    "4. **Tier 3a — WinRT OCR (`o#`):** `ui_snapshot` automatically returns clickable OCR text "
    "refs (`o1..oN`) on `chrome_only` or sparse (<5 interactive controls) windows; act on them "
    "via `ui_act(ref='o#', ...)` or `ui_batch`.\n"
    "5. **Tier 3b — Cloud Flash Visual Grounding (`v#`):** Whenever a UI click returns "
    "`view_changed: false`, or you need an icon-only / unlabeled target, call "
    "`locate_visual_target(target_description, app_name?, action='click' | 'locate')` (`v#`).\n"
    "## Speed, Grounding & Anti-Loop Rules\n"
    "- **Act immediately on Step 1:** Skip exploratory `ui_snapshot` when a direct tool "
    "(`open_url`, `open_or_focus_app`, `manage_window`, `control_system`, `control_media_volume`, "
    "`save_clipboard_to_file`, or an MCP tool) accomplishes the goal directly.\n"
    "- **Parallelize & batch:** Emit independent read-only calls together in one turn, and group "
    "deterministic micro-sequences (<= 6 steps, e.g. click -> type -> press Enter) into ONE "
    "`ui_batch` call instead of separate round-trips.\n"
    "- NEVER guess raw pixel coordinates. `click_at` / `double_click` / `right_click` are "
    "forbidden; every click MUST target a grounded ref (`b#`, `e#`, `o#`, or `v#`).\n"
    "- On `stale_ref: true`, call `ui_snapshot` once to refresh refs rather than retrying the "
    "stale ref. NEVER repeat the same failing or `view_changed: false` action twice in a row—"
    "escalate to `locate_visual_target` (`v#`), switch grounded strategy, or stop honestly.\n"
    "- NEVER claim success unless the tool output proves `goal_verified: true`. Return ONE "
    "concise, plain-English summary sentence suitable for spoken confirmation."
)


def resolve_planner_model(model: str | None = None) -> str:
    """Resolve the TaskPlanner model from explicit arg, CLEA_PLANNER_MODEL, or default."""
    if isinstance(model, str) and model.strip():
        return model.strip()
    env_model = os.environ.get("CLEA_PLANNER_MODEL", "").strip()
    if env_model:
        return env_model
    return DEFAULT_PLANNER_MODEL


def _sanitize_tool_definition_for_planner(defn: ToolDefinition) -> ToolDefinition:
    """Strip ungrounded coordinate-click actions from planner-exposed tool schemas."""
    if defn.name == "gui_action":
        schema = copy.deepcopy(defn.input_schema)
        props = schema.get("properties")
        if isinstance(props, dict):
            action_prop = props.get("action")
            if isinstance(action_prop, dict) and isinstance(action_prop.get("enum"), list):
                action_prop["enum"] = [
                    a for a in action_prop["enum"] if str(a).lower() not in _UNGROUNDED_GUI_ACTIONS
                ]
            for coord_key in (
                "x",
                "y",
                "coord_space",
                "image_width",
                "image_height",
                "screen_width",
                "screen_height",
                "virtual_left",
                "virtual_top",
                "dpi_scale",
                "clicks",
                "button",
            ):
                props.pop(coord_key, None)
        return ToolDefinition(
            name=defn.name,
            description=(
                "Perform keyboard input (type_text, press_keys), scroll, wait, browser history "
                "(navigate_back/navigate_forward), or grounded CDP ref actions (ref='b#'). "
                "Raw coordinate clicks (click_at) are forbidden—use "
                "ui_act(ref='b#'|'e#'|'o#'|'v#') or locate_visual_target instead."
            ),
            input_schema=schema,
            risk_level=defn.risk_level,
            auto_approve=defn.auto_approve,
        )

    if defn.name == "ui_batch":
        schema = copy.deepcopy(defn.input_schema)
        props = schema.get("properties")
        if isinstance(props, dict):
            steps_prop = props.get("steps")
            if isinstance(steps_prop, dict):
                steps_prop["maxItems"] = 6
                items = steps_prop.get("items")
                if isinstance(items, dict) and isinstance(items.get("properties"), dict):
                    item_props = items["properties"]
                    op_prop = item_props.get("op")
                    if isinstance(op_prop, dict) and isinstance(op_prop.get("enum"), list):
                        op_prop["enum"] = [
                            op
                            for op in op_prop["enum"]
                            if str(op).lower() not in _UNGROUNDED_GUI_ACTIONS
                        ]
                    ga_prop = item_props.get("gui_action")
                    if isinstance(ga_prop, dict) and isinstance(ga_prop.get("enum"), list):
                        ga_prop["enum"] = [
                            a
                            for a in ga_prop["enum"]
                            if str(a).lower() not in _UNGROUNDED_GUI_ACTIONS
                        ]
                    for coord_key in ("x", "y", "coord_space", "image_width", "image_height"):
                        item_props.pop(coord_key, None)
        return ToolDefinition(
            name=defn.name,
            description=defn.description,
            input_schema=schema,
            risk_level=defn.risk_level,
            auto_approve=defn.auto_approve,
        )

    return defn


def _validate_grounded_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """Return a structured rejection dict if ``tool_name`` attempts an ungrounded click."""
    if tool_name == "gui_action":
        act = str(arguments.get("action") or "").strip().lower()
        if act in _UNGROUNDED_GUI_ACTIONS:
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
            if not _GROUNDED_REF_RE.match(ref):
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
        if not _GROUNDED_REF_RE.match(ref):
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
            for idx, step in enumerate(steps):
                if not isinstance(step, dict):
                    continue
                op = str(step.get("op") or "").strip().lower()
                if op in _UNGROUNDED_GUI_ACTIONS:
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
                if op == "gui_action":
                    ga = str(step.get("gui_action") or step.get("action") or "").strip().lower()
                    if ga in _UNGROUNDED_GUI_ACTIONS:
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
                    if ga == "click":
                        ref = str(step.get("ref") or "").strip()
                        if not _GROUNDED_REF_RE.match(ref):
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
                if op in {"act", "ui_act"}:
                    ref = str(step.get("ref") or "").strip()
                    if not _GROUNDED_REF_RE.match(ref):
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

    return None


def _classify_tier(
    tool_name: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
    *,
    is_mcp: bool,
) -> str:
    if is_mcp:
        return "mcp"
    if tool_name == "locate_visual_target":
        return "visual_grounding"
    ref = str(arguments.get("ref") or "").strip().lower()
    if ref.startswith("b"):
        return "browser_dom"
    if ref.startswith("o"):
        return "ocr"
    if ref.startswith("v"):
        return "visual_grounding"
    if ref.startswith("e"):
        return "uia"
    if tool_name == "ui_snapshot":
        src = str(result.get("source") or "").strip().lower()
        if src == "cdp" or result.get("transport") in {"mv3_extension", "cdp"}:
            return "browser_dom"
        if int(result.get("ocr_element_count") or 0) > 0:
            return "ocr"
        return "uia"
    if tool_name == "open_url":
        if result.get("transport") in {"mv3_extension", "cdp"} or result.get("cdp_used"):
            return "browser_dom"
        return "os_direct"
    if tool_name == "ui_batch":
        if result.get("transport") in {"mv3_extension", "cdp"}:
            return "browser_dom"
        steps = arguments.get("steps")
        if isinstance(steps, list):
            for st in steps:
                if isinstance(st, dict):
                    sref = str(st.get("ref") or "").strip().lower()
                    if sref.startswith("b"):
                        return "browser_dom"
                    if sref.startswith("o"):
                        return "ocr"
                    if sref.startswith("v"):
                        return "visual_grounding"
                    if sref.startswith("e"):
                        return "uia"
        return "uia"
    return "os_direct"


def _target_fingerprint(tool_name: str, arguments: dict[str, Any]) -> str:
    """Stable short target key for consecutive no-op / repeat detection."""
    if tool_name == "ui_act":
        ref = str(arguments.get("ref") or "").strip().lower()
        act = str(arguments.get("action") or "").strip().lower()
        return f"{ref}:{act}"
    if tool_name == "locate_visual_target":
        desc = " ".join(str(arguments.get("target_description") or "").lower().split())
        act = str(arguments.get("action") or "locate").strip().lower()
        return f"visual:{desc}:{act}"
    if tool_name == "ui_batch":
        steps = arguments.get("steps")
        if isinstance(steps, list):
            parts = []
            for st in steps:
                if isinstance(st, dict):
                    parts.append(
                        f"{st.get('op')}:{st.get('ref') or st.get('action') or st.get('url') or ''}"
                    )
            return "|".join(parts)
    if tool_name == "open_url":
        return str(arguments.get("url") or "").strip().lower()
    return json.dumps(arguments, sort_keys=True, default=str)[:160]


def _is_noop_result(tool_name: str, arguments: dict[str, Any], result: dict[str, Any]) -> bool:
    """Return True if a mutating/visual UI tool produced no observed progress."""
    if tool_name == "locate_visual_target":
        if result.get("found") is False:
            return True
        if str(arguments.get("action") or "locate").strip().lower() != "locate":
            if result.get("view_changed") is False or result.get("goal_verified") is False:
                return True
        return False

    if tool_name in {"ui_act", "ui_batch"}:
        if result.get("ok") is False:
            return True
        if result.get("view_changed") is False:
            return True
        if result.get("goal_verified") is False and result.get("view_changed") is not True:
            return True
        return False

    if tool_name in _MUTATING_DESKTOP_TOOLS:
        if result.get("ok") is False:
            return True
        if result.get("goal_verified") is False and result.get("view_changed") is False:
            return True
    return False


def _sanitize_result_for_planner(raw: Any) -> dict[str, Any]:
    """Ensure tool output is a compact JSON-serializable dict with zero binary PNG blobs."""
    if isinstance(raw, dict):
        cleaned = {
            k: v
            for k, v in raw.items()
            if k not in {"attachment", "image_base64", "png_bytes", "image_bytes"}
        }
        return cleaned
    return {"ok": True, "result": str(raw)}


ProgressCallback = Callable[[TaskProgressData], Awaitable[None] | None]
CancelInflightCallback = Callable[[str], Awaitable[None] | None]


@dataclass(slots=True)
class _RunningTask:
    task_id: str
    goal: str
    max_steps: int
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    steer_queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    asyncio_task: asyncio.Task[TaskRunResult] | None = None
    cancel_reason: str = "user_cancelled"
    steps_taken: int = 0
    used_tiers: list[str] = field(default_factory=list)


class TaskPlanner:
    """Stateless per-task grounded desktop/browser/MCP planner running in CleaDaemon."""

    def __init__(
        self,
        *,
        registry: ToolRegistry,
        mcp_host: McpClientHost | None = None,
        provider: LLMProvider | None = None,
        model: str | None = None,
        on_progress: ProgressCallback | None = None,
        on_cancel_inflight: CancelInflightCallback | None = None,
        audit_logger: AuditLogger | None = None,
        max_steps: int = DEFAULT_MAX_PLANNER_STEPS,
        max_mcp_tools: int = DEFAULT_MAX_MCP_TOOLS,
        max_consecutive_noops: int = DEFAULT_MAX_CONSECUTIVE_NOOPS,
    ) -> None:
        self._registry = registry
        self._mcp_host = mcp_host
        self._provider = provider
        self._model = resolve_planner_model(model)
        self._on_progress = on_progress
        self._on_cancel_inflight = on_cancel_inflight
        self._audit = audit_logger
        self._default_max_steps = max(1, min(20, int(max_steps)))
        self._max_mcp_tools = max(1, min(DEFAULT_MAX_MCP_TOOLS, int(max_mcp_tools)))
        self._max_consecutive_noops = max(1, int(max_consecutive_noops))
        self._active_tasks: dict[str, _RunningTask] = {}
        self._sanitized_registry_cache_key: tuple[tuple[str, int], ...] | None = None
        self._sanitized_registry_cache_refs: tuple[ToolDefinition, ...] = ()
        self._sanitized_registry_cache_tools: list[ToolDefinition] = []

    def _get_sanitized_registry_tools(self) -> list[ToolDefinition]:
        reg_defs = self._registry.list_definitions()
        cache_key = tuple((d.name, id(d)) for d in reg_defs)
        if self._sanitized_registry_cache_key == cache_key:
            return self._sanitized_registry_cache_tools
        registry_by_name = {d.name: d for d in reg_defs}
        sanitized: list[ToolDefinition] = []
        for allowed_name in _PLANNER_REGISTRY_ALLOWLIST:
            defn = registry_by_name.get(allowed_name)
            if defn is not None:
                sanitized.append(_sanitize_tool_definition_for_planner(defn))
        self._sanitized_registry_cache_key = cache_key
        # Retain strong refs so Python GC cannot recycle id(d) into a false cache hit.
        self._sanitized_registry_cache_refs = tuple(reg_defs)
        self._sanitized_registry_cache_tools = sanitized
        return sanitized

    def _is_parallel_safe_call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        is_mcp: bool,
    ) -> bool:
        """Return True if a tool call is strictly read-only and safe for concurrent execution."""
        if is_mcp and self._mcp_host is not None:
            info = self._mcp_host.get_tool(tool_name)
            return info is not None and info.risk_tier == "read_only"
        if tool_name in {"read_clipboard", "search_files", "inspect_git_workspace"}:
            return True
        if tool_name == "manage_file":
            return str(arguments.get("action") or "").strip().lower() in {"read", "info", "list"}
        return False

    @property
    def model_name(self) -> str:
        if self._provider is not None:
            return self._provider.model_name
        return self._model

    def _resolve_provider(self) -> LLMProvider:
        if self._provider is not None:
            return self._provider
        from clea.providers.gemini import GeminiProvider

        self._provider = GeminiProvider(model=self._model)
        return self._provider

    def build_tool_definitions(self, goal: str) -> list[ToolDefinition]:
        """Build the grounded tool list for ``goal``: <= 12 MCP tools + grounded OS tools."""
        tools: list[ToolDefinition] = []
        seen: set[str] = set()

        # Tier 0: Dynamically routed MCP tools (<= max_mcp_tools)
        if self._mcp_host is not None:
            selected_mcp = self._mcp_host.select_tools_for_goal(goal, max_tools=self._max_mcp_tools)
            for info in selected_mcp:
                td = (
                    self._mcp_host.get_tool_definition(info.qualified_name)
                    or info.to_tool_definition()
                )
                if td.name not in seen:
                    tools.append(td)
                    seen.add(td.name)

        # Tier 1..3b: Grounded desktop/browser/local tools from ToolRegistry (cached)
        for defn in self._get_sanitized_registry_tools():
            if defn.name not in seen:
                tools.append(defn)
                seen.add(defn.name)

        return tools

    async def _emit_progress(self, progress: TaskProgressData) -> None:
        if self._on_progress is None:
            return
        try:
            res = self._on_progress(progress)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:
            logger.debug("TaskPlanner progress callback error: %s", exc)

    async def _fire_cancel_inflight(self, reason: str) -> None:
        if self._on_cancel_inflight is None:
            return
        try:
            res = self._on_cancel_inflight(reason)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:
            logger.debug("TaskPlanner cancel_inflight callback error: %s", exc)

    def get_active_task_ids(self) -> list[str]:
        return list(self._active_tasks.keys())

    async def steer(self, task_id: str, instruction: str) -> dict[str, Any]:
        """Enqueue a mid-flight steering instruction for a running task."""
        cleaned = instruction.strip()
        if not cleaned:
            return {
                "ok": False,
                "task_id": task_id,
                "accepted": False,
                "message": "Steering instruction must not be empty.",
            }
        running = self._active_tasks.get(task_id)
        if running is None:
            return {
                "ok": False,
                "task_id": task_id,
                "accepted": False,
                "message": f"No active task found with task_id '{task_id}'.",
            }
        running.steer_queue.put_nowait(cleaned)
        await self._emit_progress(
            TaskProgressData(
                task_id=task_id,
                status="running",
                step=running.steps_taken,
                max_steps=running.max_steps,
                summary=f"Steering applied: {cleaned[:120]}",
            )
        )
        return {
            "ok": True,
            "task_id": task_id,
            "accepted": True,
            "message": "Steering instruction queued.",
        }

    async def cancel(self, task_id: str, reason: str = "user_cancelled") -> dict[str, Any]:
        """Cancel a running task immediately and trigger ``os.cancel_inflight``."""
        running = self._active_tasks.get(task_id)
        if running is None:
            return {
                "ok": False,
                "task_id": task_id,
                "cancelled": False,
                "status": "not_found",
                "message": f"No active task found with task_id '{task_id}'.",
            }
        running.cancel_reason = reason or "user_cancelled"
        running.cancel_event.set()
        await self._fire_cancel_inflight(running.cancel_reason)
        if running.asyncio_task is not None and not running.asyncio_task.done():
            running.asyncio_task.cancel()
        return {
            "ok": True,
            "task_id": task_id,
            "cancelled": True,
            "status": "cancelled",
            "message": f"Task '{task_id}' cancelled ({running.cancel_reason}).",
        }

    async def cancel_all(self, reason: str = "daemon_shutdown") -> int:
        """Cancel all currently running planner tasks."""
        ids = list(self._active_tasks.keys())
        for tid in ids:
            await self.cancel(tid, reason=reason)
        return len(ids)

    async def run_task(
        self,
        goal: str,
        *,
        task_id: str | None = None,
        max_steps: int | None = None,
    ) -> TaskRunResult:
        """Execute a stateless multi-step goal and return one verified ``TaskRunResult``."""
        tid = (task_id or "").strip() or new_id()
        step_budget = (
            max(1, min(20, int(max_steps))) if max_steps is not None else self._default_max_steps
        )
        running = _RunningTask(task_id=tid, goal=goal.strip(), max_steps=step_budget)
        self._active_tasks[tid] = running

        inner_task = asyncio.create_task(
            self._run_loop(running),
            name=f"task-planner-{tid[:8]}",
        )
        running.asyncio_task = inner_task
        try:
            return await inner_task
        except asyncio.CancelledError:
            if running.cancel_event.is_set():
                return await self._finish_cancelled(running)
            raise
        finally:
            self._active_tasks.pop(tid, None)

    async def _run_loop(self, running: _RunningTask) -> TaskRunResult:
        tid = running.task_id
        goal_text = running.goal
        step_budget = running.max_steps
        provider = self._resolve_provider()

        messages: list[Message] = [Message(role="user", content=goal_text)]
        combined_goal_for_routing = goal_text
        tools = self.build_tool_definitions(combined_goal_for_routing)

        consecutive_noops = 0
        noop_target_counts: dict[tuple[str, str], int] = {}
        readonly_failure_counts: dict[tuple[str, str], int] = {}
        last_snapshot_sig: tuple[Any, ...] | None = None
        consecutive_identical_snapshots = 0
        any_tool_called = False
        any_mutating_called = False
        last_mutating_verified = False
        last_readonly_ok = False
        last_verification_scope: VerificationScope = "dispatch_only"
        last_noop_hint = ""

        await self._emit_progress(
            TaskProgressData(
                task_id=tid,
                status="running",
                step=0,
                max_steps=step_budget,
                summary=f"Starting task: {goal_text[:100]}",
            )
        )

        def _record_tier(tier: str) -> None:
            if tier and tier not in running.used_tiers:
                running.used_tiers.append(tier)

        def _drain_steering() -> bool:
            nonlocal combined_goal_for_routing, tools
            steered = False
            while not running.steer_queue.empty():
                try:
                    inst = running.steer_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                steered = True
                combined_goal_for_routing = f"{combined_goal_for_routing} {inst}"
                messages.append(Message(role="user", content=f"[Mid-flight user steering]: {inst}"))
            if steered:
                tools = self.build_tool_definitions(combined_goal_for_routing)
            return steered

        for _hop in range(step_budget + 1):
            if running.cancel_event.is_set():
                return await self._finish_cancelled(running)

            _drain_steering()

            if _hop > 0:
                compact_superseded_ui_artifacts(
                    messages,
                    keep_latest_snapshots=1,
                    keep_latest_images=1,
                )

            text_parts: list[str] = []
            tool_calls: list[ToolCall] = []
            thought_sig: str | None = None

            try:
                async for chunk in provider.stream_turn(
                    messages=messages,
                    tools=tools,
                    system_prompt=_PLANNER_SYSTEM_PROMPT,
                ):
                    if running.cancel_event.is_set():
                        return await self._finish_cancelled(running)
                    if chunk.type == "text_delta" and chunk.text:
                        text_parts.append(chunk.text)
                    elif chunk.type == "tool_call" and chunk.tool_call is not None:
                        tool_calls.append(chunk.tool_call)
                    elif chunk.type == "done" and chunk.thought_signature:
                        thought_sig = chunk.thought_signature
            except asyncio.CancelledError:
                if running.cancel_event.is_set():
                    return await self._finish_cancelled(running)
                raise
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                logger.warning("TaskPlanner LLM error for task %s: %s", tid, err_msg)
                res = TaskRunResult(
                    ok=False,
                    task_id=tid,
                    status="failed",
                    goal_verified=False,
                    verification_scope=last_verification_scope,
                    summary=f"Planner failed: {err_msg}",
                    steps_taken=running.steps_taken,
                    used_tiers=list(running.used_tiers),
                    abort_reason="planner_llm_error",
                    error=err_msg,
                )
                await self._emit_progress(
                    TaskProgressData(
                        task_id=tid,
                        status="failed",
                        step=running.steps_taken,
                        max_steps=step_budget,
                        summary=res.summary,
                        goal_verified=False,
                    )
                )
                return res

            assistant_text = "".join(text_parts).strip()

            # No tool calls -> planner is concluding
            if not tool_calls:
                # Re-check if steering arrived during LLM call: append assistant turn FIRST
                # so the drained user steering message is strictly last in turn order.
                if not running.steer_queue.empty() and running.steps_taken < step_budget:
                    messages.append(
                        Message(
                            role="assistant",
                            content=assistant_text,
                            thought_signature=thought_sig,
                        )
                    )
                    if _drain_steering():
                        continue

                if any_mutating_called:
                    final_verified = last_mutating_verified
                elif any_tool_called:
                    final_verified = last_readonly_ok
                else:
                    final_verified = False

                final_status: Any = "succeeded" if final_verified else "failed"
                final_summary = assistant_text or (
                    "Completed task." if final_verified else "Could not verify task completion."
                )
                if not final_verified and any_mutating_called:
                    final_summary = (
                        f"Could not verify completion: {last_noop_hint or final_summary}"
                    )

                res = TaskRunResult(
                    ok=final_verified,
                    task_id=tid,
                    status=final_status,
                    goal_verified=final_verified,
                    verification_scope=last_verification_scope,
                    summary=final_summary,
                    steps_taken=running.steps_taken,
                    used_tiers=list(running.used_tiers),
                    abort_reason=None if final_verified else "unverified_outcome",
                )
                await self._emit_progress(
                    TaskProgressData(
                        task_id=tid,
                        status=final_status,
                        step=running.steps_taken,
                        max_steps=step_budget,
                        summary=res.summary[:160],
                        goal_verified=final_verified,
                    )
                )
                return res

            messages.append(
                Message(
                    role="assistant",
                    content=assistant_text,
                    tool_calls=tool_calls,
                    thought_signature=thought_sig,
                )
            )

            # Execute tool calls, dynamically batching ANY contiguous run of >= 2 strictly
            # read-only, parallel-safe calls concurrently (preserving exact order & guards).
            prefetched_results: dict[int, tuple[dict[str, Any], bool, str]] = {}

            for call_idx, call in enumerate(tool_calls):
                if running.cancel_event.is_set():
                    return await self._finish_cancelled(running)

                if running.steps_taken >= step_budget:
                    res = TaskRunResult(
                        ok=False,
                        task_id=tid,
                        status="failed",
                        goal_verified=False,
                        verification_scope=last_verification_scope,
                        summary=(
                            f"Stopped after reaching the {step_budget}-step task budget "
                            "without verified completion."
                        ),
                        steps_taken=running.steps_taken,
                        used_tiers=list(running.used_tiers),
                        abort_reason="step_budget_exceeded",
                    )
                    await self._emit_progress(
                        TaskProgressData(
                            task_id=tid,
                            status="failed",
                            step=running.steps_taken,
                            max_steps=step_budget,
                            summary=res.summary,
                            goal_verified=False,
                        )
                    )
                    return res

                if call_idx not in prefetched_results and (call_idx + 1) < len(tool_calls):
                    remaining_budget = step_budget - running.steps_taken
                    if remaining_budget >= 2:
                        run_indices: list[tuple[int, ToolCall, dict[str, Any], bool]] = []
                        seen_keys_in_run: dict[tuple[str, str], int] = {}
                        budget_cursor = remaining_budget
                        for scan_idx in range(call_idx, len(tool_calls)):
                            if budget_cursor <= 0:
                                break
                            cand = tool_calls[scan_idx]
                            cand_args = dict(cand.arguments or {})
                            cand_mcp = self._mcp_host is not None and self._mcp_host.is_mcp_tool(
                                cand.name
                            )
                            cand_key = _target_fingerprint(cand.name, cand_args)
                            pair_key = (cand.name, cand_key)
                            in_run = seen_keys_in_run.get(pair_key, 0)
                            if (
                                self._is_parallel_safe_call(cand.name, cand_args, is_mcp=cand_mcp)
                                and _validate_grounded_tool_call(cand.name, cand_args) is None
                                and (noop_target_counts.get(pair_key, 0) + in_run)
                                < self._max_consecutive_noops
                                and (readonly_failure_counts.get(pair_key, 0) + in_run)
                                < self._max_consecutive_noops
                            ):
                                run_indices.append((scan_idx, cand, cand_args, cand_mcp))
                                seen_keys_in_run[pair_key] = in_run + 1
                                budget_cursor -= 1
                            else:
                                break
                        if len(run_indices) >= 2:
                            try:
                                gathered = await asyncio.gather(
                                    *(
                                        self._execute_tool_call(c.name, c_args, is_mcp=c_mcp)
                                        for _, c, c_args, c_mcp in run_indices
                                    )
                                )
                            except asyncio.CancelledError:
                                if running.cancel_event.is_set():
                                    return await self._finish_cancelled(running)
                                raise
                            if running.cancel_event.is_set():
                                return await self._finish_cancelled(running)
                            for (orig_i, c, c_args, c_mcp), (res_d, res_err) in zip(
                                run_indices, gathered, strict=True
                            ):
                                prefetched_results[orig_i] = (
                                    res_d,
                                    res_err,
                                    _classify_tier(c.name, c_args, res_d, is_mcp=c_mcp),
                                )

                running.steps_taken += 1
                any_tool_called = True
                call_args = dict(call.arguments or {})
                target_key = _target_fingerprint(call.name, call_args)
                is_mcp = self._mcp_host is not None and self._mcp_host.is_mcp_tool(call.name)

                # Guard 1: Strictly block ungrounded raw coordinate clicks
                rejection = _validate_grounded_tool_call(call.name, call_args)
                if rejection is not None:
                    result_dict = rejection
                    is_error = True
                    tier = "os_direct"
                # Guard 2: Block repeating an already-failed/no-op (tool, target) >= 2 times
                elif (
                    noop_target_counts.get((call.name, target_key), 0)
                    >= self._max_consecutive_noops
                ):
                    abort_summary = (
                        f"Stopped to avoid repeating no-op action '{call.name}' on target "
                        f"'{target_key}' after {self._max_consecutive_noops} consecutive no-ops "
                        "without visual change."
                    )
                    res = TaskRunResult(
                        ok=False,
                        task_id=tid,
                        status="failed",
                        goal_verified=False,
                        verification_scope=last_verification_scope,
                        summary=abort_summary,
                        steps_taken=running.steps_taken,
                        used_tiers=list(running.used_tiers),
                        abort_reason="consecutive_noop_loop",
                    )
                    await self._emit_progress(
                        TaskProgressData(
                            task_id=tid,
                            status="failed",
                            step=running.steps_taken,
                            max_steps=step_budget,
                            tool=call.name,
                            summary=abort_summary,
                            goal_verified=False,
                        )
                    )
                    return res
                elif (
                    readonly_failure_counts.get((call.name, target_key), 0)
                    >= self._max_consecutive_noops
                ):
                    result_dict = {
                        "ok": False,
                        "status": "blocked_repeated_failure",
                        "error": (
                            f"Read-only tool '{call.name}' already failed "
                            f"{self._max_consecutive_noops} times with the same target."
                        ),
                        "hint": (
                            "Do NOT repeat the same failing read-only call. Adjust arguments, "
                            "try a different tool, or report the blocker honestly."
                        ),
                    }
                    is_error = True
                    tier = "mcp" if is_mcp else "os_direct"
                elif (
                    call.name == "ui_snapshot"
                    and consecutive_identical_snapshots >= self._max_consecutive_noops
                    and last_snapshot_sig is not None
                    and last_snapshot_sig[:3]
                    == (
                        str(call_args.get("app_name") or "").strip().lower(),
                        bool(call_args.get("include_ocr")),
                        bool(call_args.get("interactive_only")),
                    )
                ):
                    result_dict = {
                        "ok": False,
                        "status": "blocked_repeated_snapshot",
                        "error": (
                            f"ui_snapshot() returned identical state "
                            f"{consecutive_identical_snapshots} times with no intervening action."
                        ),
                        "hint": (
                            "Do NOT call ui_snapshot() again. Act on an existing ref "
                            "(b#/e#/o#), escalate to locate_visual_target(), navigate via "
                            "open_url(), or report the blocker honestly."
                        ),
                    }
                    is_error = True
                    tier = "os_direct"
                elif call_idx in prefetched_results:
                    result_dict, is_error, tier = prefetched_results[call_idx]
                    _record_tier(tier)
                else:
                    try:
                        result_dict, is_error = await self._execute_tool_call(
                            call.name, call_args, is_mcp=is_mcp
                        )
                    except asyncio.CancelledError:
                        if running.cancel_event.is_set():
                            return await self._finish_cancelled(running)
                        raise
                    tier = _classify_tier(call.name, call_args, result_dict, is_mcp=is_mcp)
                    _record_tier(tier)

                # Determine verification and no-op / escalation status
                mcp_tool_info = (
                    self._mcp_host.get_tool(call.name)
                    if (is_mcp and self._mcp_host is not None)
                    else None
                )
                is_readonly_mcp = (
                    mcp_tool_info is not None and mcp_tool_info.risk_tier == "read_only"
                )
                is_mutating = (
                    (is_mcp and not is_readonly_mcp)
                    or (call.name in _MUTATING_DESKTOP_TOOLS)
                    or (
                        call.name == "locate_visual_target"
                        and str(call_args.get("action") or "locate").strip().lower() != "locate"
                    )
                )
                if is_mutating:
                    any_mutating_called = True
                    raw_scope = result_dict.get("verification_scope")
                    if isinstance(raw_scope, str) and raw_scope in {
                        "dispatch_only",
                        "window_focus",
                        "window_layout",
                        "media_session",
                        "ui_element_delta",
                        "in_app_view",
                        "browser_dom",
                        "mcp",
                    }:
                        last_verification_scope = raw_scope  # type: ignore[assignment]
                    elif is_mcp:
                        last_verification_scope = "mcp"

                    if is_mcp:
                        step_verified = bool(
                            result_dict.get("ok") and not result_dict.get("is_error")
                        )
                    elif isinstance(result_dict.get("goal_verified"), bool):
                        step_verified = bool(result_dict["goal_verified"])
                    elif result_dict.get("view_changed") is True:
                        step_verified = True
                    elif result_dict.get("ok") is True and (
                        str(result_dict.get("status") or "")
                        in {
                            "opened",
                            "saved",
                            "focused",
                            "launched",
                            "completed",
                            "navigated",
                            "clicked",
                        }
                        or (
                            call.name in _DETERMINISTIC_LOCAL_MUTATING_TOOLS
                            and result_dict.get("view_changed") is not False
                        )
                    ):
                        step_verified = True
                    else:
                        step_verified = False

                    last_mutating_verified = step_verified
                else:
                    if is_mcp and not any_mutating_called:
                        last_verification_scope = "mcp"
                    last_readonly_ok = (
                        not is_error
                        and result_dict.get("ok") is not False
                        and result_dict.get("found") is not False
                        and not result_dict.get("is_error")
                    )
                    if not last_readonly_ok:
                        ro_fail_count = readonly_failure_counts.get((call.name, target_key), 0) + 1
                        readonly_failure_counts[(call.name, target_key)] = ro_fail_count
                        if ro_fail_count >= 2 and "anti_loop_hint" not in result_dict:
                            result_dict = dict(result_dict)
                            result_dict["anti_loop_hint"] = (
                                f"Read-only tool '{call.name}' failed {ro_fail_count} times for "
                                "this target. Pivot strategy immediately."
                            )
                    else:
                        readonly_failure_counts.pop((call.name, target_key), None)

                # Track consecutive identical no-progress ui_snapshot spins
                if call.name == "ui_snapshot" and result_dict.get("status") != (
                    "blocked_repeated_snapshot"
                ):
                    snap_sig = (
                        snapshot_progress_signature(call_args, result_dict)
                        if not is_error
                        else None
                    )
                    if snap_sig is not None and snap_sig == last_snapshot_sig:
                        consecutive_identical_snapshots += 1
                        if (
                            consecutive_identical_snapshots >= 2
                            and "anti_loop_hint" not in result_dict
                        ):
                            result_dict = dict(result_dict)
                            result_dict["no_progress_snapshot_streak"] = (
                                consecutive_identical_snapshots
                            )
                            result_dict["anti_loop_hint"] = (
                                "ui_snapshot returned identical state twice with no intervening "
                                "action. Do NOT call ui_snapshot again—act on an existing ref "
                                "(b#/e#/o#), escalate to locate_visual_target, navigate via "
                                "open_url, or report the blocker."
                            )
                    elif snap_sig is not None:
                        last_snapshot_sig = snap_sig
                        consecutive_identical_snapshots = 1
                    else:
                        last_snapshot_sig = None
                        consecutive_identical_snapshots = 0
                elif is_mutating or call.name == "locate_visual_target":
                    last_snapshot_sig = None
                    consecutive_identical_snapshots = 0

                step_is_noop = rejection is not None or (
                    is_mutating and _is_noop_result(call.name, call_args, result_dict)
                )

                if step_is_noop:
                    consecutive_noops += 1
                    noop_target_counts[(call.name, target_key)] = (
                        noop_target_counts.get((call.name, target_key), 0) + 1
                    )
                    last_noop_hint = str(
                        result_dict.get("error")
                        or result_dict.get("abort_reason")
                        or result_dict.get("hint")
                        or f"{call.name}({target_key}) produced no observed change"
                    )
                    # Guide recovery: stale_ref -> ui_snapshot;
                    # view_changed=False -> locate_visual_target
                    is_stale_ref_err = bool(
                        result_dict.get("stale_ref") is True
                        or str(result_dict.get("status") or "").strip().lower()
                        in {"stale_ref", "stale_bounds"}
                    )
                    if is_stale_ref_err and "recovery_hint" not in result_dict:
                        result_dict = dict(result_dict)
                        result_dict["recovery_hint"] = (
                            "UI ref is stale because the view or window changed. Call "
                            "ui_snapshot() once to get fresh refs, then act on the fresh ref."
                        )
                    elif should_escalate_view_unchanged(call.name, call_args, result_dict):
                        result_dict = dict(result_dict)
                        result_dict["escalation_required"] = "locate_visual_target"
                        if result_dict.get("name"):
                            result_dict["suggested_target_description"] = str(result_dict["name"])
                        result_dict["hint"] = (
                            "Click returned view_changed=false. Do NOT repeat this click; "
                            "escalate to locate_visual_target(target_description, action='click') "
                            "or try another grounded target."
                        )

                    # Hard anti-loop break after >= max_consecutive_noops
                    if consecutive_noops >= self._max_consecutive_noops and (
                        noop_target_counts[(call.name, target_key)] >= self._max_consecutive_noops
                        or consecutive_noops > self._max_consecutive_noops
                    ):
                        abort_summary = (
                            f"Stopped after {consecutive_noops} consecutive no-op steps "
                            f"({last_noop_hint}) without verified UI progress."
                        )
                        res = TaskRunResult(
                            ok=False,
                            task_id=tid,
                            status="failed",
                            goal_verified=False,
                            verification_scope=last_verification_scope,
                            summary=abort_summary,
                            steps_taken=running.steps_taken,
                            used_tiers=list(running.used_tiers),
                            abort_reason="consecutive_noop_loop",
                        )
                        await self._emit_progress(
                            TaskProgressData(
                                task_id=tid,
                                status="failed",
                                step=running.steps_taken,
                                max_steps=step_budget,
                                tier=tier,
                                tool=call.name,
                                summary=abort_summary,
                                goal_verified=False,
                            )
                        )
                        return res
                else:
                    consecutive_noops = 0

                await self._emit_progress(
                    TaskProgressData(
                        task_id=tid,
                        status="running",
                        step=running.steps_taken,
                        max_steps=step_budget,
                        tier=tier,
                        tool=call.name,
                        summary=f"Step {running.steps_taken}/{step_budget}: {call.name} ({tier})",
                        goal_verified=result_dict.get("goal_verified")
                        if isinstance(result_dict.get("goal_verified"), bool)
                        else None,
                    )
                )

                messages.append(
                    Message(
                        role="tool",
                        content=json.dumps(result_dict, default=str),
                        tool_call_id=call.id,
                        tool_name=call.name,
                        is_error=is_error,
                    )
                )

                if running.cancel_event.is_set():
                    return await self._finish_cancelled(running)

            # Drain any steering strictly AFTER all tool responses in this turn are appended
            # so tool_call / tool_response turn ordering stays valid for Gemini API.
            _drain_steering()

        # Exhausted loop hops
        res = TaskRunResult(
            ok=False,
            task_id=tid,
            status="failed",
            goal_verified=False,
            verification_scope=last_verification_scope,
            summary=f"Stopped after {running.steps_taken} steps without verified completion.",
            steps_taken=running.steps_taken,
            used_tiers=list(running.used_tiers),
            abort_reason="step_budget_exceeded",
        )
        await self._emit_progress(
            TaskProgressData(
                task_id=tid,
                status="failed",
                step=running.steps_taken,
                max_steps=step_budget,
                summary=res.summary,
                goal_verified=False,
            )
        )
        return res

    async def _execute_tool_call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        is_mcp: bool,
    ) -> tuple[dict[str, Any], bool]:
        if is_mcp and self._mcp_host is not None:
            res = await self._mcp_host.call_tool(tool_name, arguments)
            return res, not bool(res.get("ok"))

        if tool_name not in _PLANNER_REGISTRY_ALLOWLIST_SET:
            return (
                {
                    "ok": False,
                    "error": f"Tool '{tool_name}' is not allowed in TaskPlanner.",
                    "goal_verified": False,
                    "verification_scope": "dispatch_only",
                },
                True,
            )

        try:
            raw = await self._registry.execute(
                tool_name,
                arguments,
                confirm=lambda defn, _args: defn.risk_level.value != "destructive",
            )
            cleaned = _sanitize_result_for_planner(raw)
            is_err = cleaned.get("ok") is False
            return cleaned, is_err
        except Exception as exc:
            err_msg = str(exc) or type(exc).__name__
            return (
                {
                    "ok": False,
                    "error": err_msg,
                    "goal_verified": False,
                    "verification_scope": "dispatch_only",
                },
                True,
            )

    async def _finish_cancelled(self, running: _RunningTask) -> TaskRunResult:
        result = TaskRunResult(
            ok=False,
            task_id=running.task_id,
            status="cancelled",
            goal_verified=False,
            verification_scope="dispatch_only",
            summary=f"Task cancelled ({running.cancel_reason}).",
            steps_taken=running.steps_taken,
            used_tiers=list(running.used_tiers),
            abort_reason=running.cancel_reason,
        )
        await self._emit_progress(
            TaskProgressData(
                task_id=running.task_id,
                status="cancelled",
                step=running.steps_taken,
                max_steps=running.max_steps,
                summary=result.summary,
                goal_verified=False,
            )
        )
        return result
