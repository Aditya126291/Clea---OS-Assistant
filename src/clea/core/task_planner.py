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
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from clea.config import build_planner_provider, load_planner_config
from clea.core.protocol import (
    TaskProgressData,
    TaskRunResult,
    VerificationScope,
    new_id,
)
from clea.mcp.host import McpClientHost
from clea.mcp.router import DEFAULT_MAX_MCP_TOOLS
from clea.providers.base import LLMProvider, Message, ToolCall
from clea.providers.openai_compat import is_localhost_url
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
_PLANNER_CORE_DESKTOP_TOOLS: frozenset[str] = frozenset(
    {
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
    }
)

# Generic local capability tool groups dynamically attached for small-context local models
# when the goal mentions them (keeps default 4096-token Ollama windows well within budget).
_CLIPBOARD_TOOL_GROUP: frozenset[str] = frozenset(
    {
        "read_clipboard",
        "write_clipboard",
        "transform_clipboard",
        "save_clipboard_to_file",
    }
)
_FILE_TOOL_GROUP: frozenset[str] = frozenset(
    {
        "open_path_or_url",
        "search_files",
        "manage_file",
        "inspect_git_workspace",
    }
)
_TIMER_TOOL_GROUP: frozenset[str] = frozenset({"set_timer", "set_reminder"})

_PLANNER_OPTIONAL_TOOL_GROUPS: tuple[tuple[frozenset[str], frozenset[str]], ...] = (
    (
        _CLIPBOARD_TOOL_GROUP,
        frozenset(
            {
                "clipboard",
                "copy",
                "copied",
                "paste",
                "pasted",
                "clip",
                "snippet",
                "buffer",
            }
        ),
    ),
    (
        _FILE_TOOL_GROUP,
        frozenset(
            {
                "file",
                "files",
                "folder",
                "folders",
                "directory",
                "dir",
                "path",
                "find",
                "locate",
                "git",
                "repo",
                "repository",
                "branch",
                "commit",
                "diff",
                "workspace",
                "rename",
                "move",
                "delete",
                "pdf",
                "docx",
                "xlsx",
                "txt",
                "csv",
                "json",
                "document",
                "documents",
                "downloads",
                "desktop",
                "notes",
                "report",
                "resume",
                "save",
            }
        ),
    ),
    (
        _TIMER_TOOL_GROUP,
        frozenset(
            {
                "timer",
                "timers",
                "alarm",
                "alarms",
                "wake",
                "alert",
                "schedule",
                "remind",
                "reminder",
                "reminders",
                "countdown",
                "clock",
                "stopwatch",
                "min",
                "mins",
                "minute",
                "minutes",
                "sec",
                "secs",
                "second",
                "seconds",
                "hr",
                "hrs",
                "hour",
                "hours",
            }
        ),
    ),
)

_GOAL_TOKEN_RE = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_FILE_EXT_OR_PATH_RE = re.compile(
    r"(?:[a-z]:\\|/[a-z0-9_.-]+/|\.[a-z0-9]{2,5}\b)",
    re.IGNORECASE,
)
_TIME_EXPR_RE = re.compile(
    r"(?:\b\d+\s*(?:m|min|mins|s|sec|secs|h|hr|hrs)\b|\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(?:am|pm)\b)",
    re.IGNORECASE,
)
_CLIPBOARD_SHORTCUT_RE = re.compile(r"\bctrl\+[cv]\b", re.IGNORECASE)

_PLANNER_REGISTRY_ALLOWLIST_SET: frozenset[str] = frozenset(_PLANNER_REGISTRY_ALLOWLIST)


def _select_registry_allowlist_for_goal(
    goal: str,
    registry_by_name: dict[str, ToolDefinition],
    *,
    compact_routing: bool = False,
) -> set[str]:
    """Select allowlisted local tools; narrow optional groups only for small-context models."""
    available_allowlisted = [n for n in _PLANNER_REGISTRY_ALLOWLIST if n in registry_by_name]
    if not compact_routing or len(available_allowlisted) <= 10:
        return set(available_allowlisted)

    selected = set(_PLANNER_CORE_DESKTOP_TOOLS)
    lowered = goal.lower()
    tokens = set(_GOAL_TOKEN_RE.findall(lowered))
    for tool_group, keywords in _PLANNER_OPTIONAL_TOOL_GROUPS:
        if tokens & keywords:
            selected.update(tool_group)
    if _FILE_EXT_OR_PATH_RE.search(goal):
        selected.update(_FILE_TOOL_GROUP)
    if _TIME_EXPR_RE.search(goal):
        selected.update(_TIMER_TOOL_GROUP)
    if _CLIPBOARD_SHORTCUT_RE.search(goal):
        selected.update(_CLIPBOARD_TOOL_GROUP)
    return selected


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
    "in your tool list, ALWAYS prefer calling it directly first (~200 ms deterministic execution "
    "with zero fragile GUI clicks).\n"
    "2. **Tier 1 — Browser DOM (`b#`):** For websites or web services, call `open_url` directly "
    "first (do not try `open_or_focus_app` for websites), then `ui_snapshot` -> `ui_act` / "
    "`ui_batch` on `b#` refs.\n"
    "3. **Tier 2 — COM UIA (`e#`):** For native Windows desktop apps, use `open_or_focus_app` / "
    "`manage_window` / `control_system` / `ui_snapshot` -> `ui_act` / `ui_batch` on `e#` refs.\n"
    "4. **Tier 3a — WinRT OCR (`o#`):** `ui_snapshot` automatically returns clickable OCR text "
    "refs (`o1..oN`) on `chrome_only` or sparse (<5 interactive controls) windows; act on them "
    "via `ui_act(ref='o#', ...)` or `ui_batch`.\n"
    "5. **Tier 3b — Cloud Flash Visual Grounding (`v#`):** Whenever a UI click returns "
    "`view_changed: false`, OR your target (such as an icon-only / unlabeled button) is missing "
    "from `ui_snapshot` elements, IMMEDIATELY call "
    "`locate_visual_target(target_description, app_name?, action='click' | 'locate')` (`v#`).\n"
    "## Hard Safety & Grounding Rules\n"
    "- NEVER guess raw pixel coordinates. `click_at` / `double_click` / `right_click` are "
    "forbidden; every click MUST target a grounded ref (`b#`, `e#`, `o#`, or `v#`).\n"
    "- NEVER call `ui_snapshot` twice in a row without an intervening action; if the target is "
    "not listed in the snapshot elements, escalate immediately to `locate_visual_target`.\n"
    "- Batch short deterministic micro-sequences (<= 6 steps) with `ui_batch` when appropriate.\n"
    "- NEVER repeat the same failing or `view_changed: false` action twice in a row—escalate "
    "to `locate_visual_target` (`v#`), try a different grounded strategy, or stop and explain "
    "what blocked progress.\n"
    "- NEVER claim success unless the tool output proves `goal_verified: true`. Return ONE "
    "concise, plain-English summary sentence suitable for spoken confirmation."
)


def resolve_planner_model(model: str | None = None) -> str:
    """Resolve the TaskPlanner model from explicit arg, CLEA_PLANNER_MODEL, or provider default."""
    return load_planner_config(model=model).model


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
                    for coord_key in (
                        "x",
                        "y",
                        "coord_space",
                        "image_width",
                        "image_height",
                        "clicks",
                        "button",
                    ):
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
        self._explicit_model = model
        self._model = resolve_planner_model(model)
        self._on_progress = on_progress
        self._on_cancel_inflight = on_cancel_inflight
        self._audit = audit_logger
        self._default_max_steps = max(1, min(20, int(max_steps)))
        self._max_mcp_tools = max(1, min(DEFAULT_MAX_MCP_TOOLS, int(max_mcp_tools)))
        self._max_consecutive_noops = max(1, int(max_consecutive_noops))
        self._active_tasks: dict[str, _RunningTask] = {}

    @property
    def model_name(self) -> str:
        if self._provider is not None:
            return self._provider.model_name
        return self._model

    def _resolve_provider(self) -> LLMProvider:
        if self._provider is not None:
            return self._provider
        self._provider = build_planner_provider(model=self._explicit_model)
        return self._provider

    def _uses_compact_tool_routing(self) -> bool:
        if self._provider is not None:
            return bool(getattr(self._provider, "compact_tool_schemas", False))
        cfg = load_planner_config(model=self._explicit_model)
        return cfg.provider == "openai_compat" and is_localhost_url(cfg.base_url or "")

    def build_tool_definitions(self, goal: str) -> list[ToolDefinition]:
        """Build the grounded tool list for ``goal``: <= 12 MCP tools + grounded OS tools."""
        tools: list[ToolDefinition] = []
        seen: set[str] = set()

        # Tier 0: Dynamically routed MCP tools (<= max_mcp_tools)
        if self._mcp_host is not None:
            selected_mcp = self._mcp_host.select_tools_for_goal(goal, max_tools=self._max_mcp_tools)
            for info in selected_mcp:
                td = info.to_tool_definition()
                if td.name not in seen:
                    tools.append(td)
                    seen.add(td.name)

        # Tier 1..3b: Grounded desktop/browser/local tools from ToolRegistry
        registry_by_name = {d.name: d for d in self._registry.list_definitions()}
        selected_local = _select_registry_allowlist_for_goal(
            goal,
            registry_by_name,
            compact_routing=self._uses_compact_tool_routing(),
        )
        for allowed_name in _PLANNER_REGISTRY_ALLOWLIST:
            if allowed_name not in selected_local:
                continue
            defn = registry_by_name.get(allowed_name)
            if defn is not None and defn.name not in seen:
                tools.append(_sanitize_tool_definition_for_planner(defn))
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
        consecutive_snapshots = 0
        last_snapshot_key: str | None = None
        noop_target_counts: dict[tuple[str, str], int] = {}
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

            for call in tool_calls:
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

                running.steps_taken += 1
                any_tool_called = True
                call_args = dict(call.arguments or {})
                target_key = _target_fingerprint(call.name, call_args)
                is_mcp = self._mcp_host is not None and self._mcp_host.is_mcp_tool(call.name)

                # Guard 0: Reject malformed tool-call JSON arguments before invoking handler
                rejection: dict[str, Any] | None = None
                if "_argument_parse_error" in call_args:
                    rejection = {
                        "ok": False,
                        "error": "malformed_tool_call_arguments",
                        "details": str(
                            call_args.get("_argument_parse_error") or "Invalid JSON arguments"
                        ),
                        "goal_verified": False,
                        "verification_scope": "dispatch_only",
                        "hint": (
                            f"Tool call '{call.name}' contained invalid JSON arguments. "
                            "Retry with strictly valid JSON matching the tool's parameter schema."
                        ),
                    }
                else:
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
                is_mutating = (
                    is_mcp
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
                    last_readonly_ok = (
                        not is_error
                        and result_dict.get("ok") is not False
                        and result_dict.get("found") is not False
                    )

                # Track back-to-back identical ui_snapshot calls with no intervening action:
                # if the target is missing from UIA/OCR elements, guide immediate
                # escalation to locate_visual_target instead of spinning on snapshots.
                repeated_snapshot_noop = False
                if call.name == "ui_snapshot" and not is_error:
                    if last_snapshot_key == target_key:
                        consecutive_snapshots += 1
                    else:
                        consecutive_snapshots = 1
                        last_snapshot_key = target_key
                    if consecutive_snapshots >= 2:
                        repeated_snapshot_noop = True
                        result_dict = dict(result_dict)
                        result_dict["escalation_required"] = "locate_visual_target"
                        result_dict["hint"] = (
                            "Repeated ui_snapshot with no intervening UI action returned the "
                            "same window. Do NOT call ui_snapshot again—if your target is an "
                            "icon-only or unlabeled control missing from elements, call "
                            "locate_visual_target(target_description, action='click') now, "
                            "or act on an existing grounded ref."
                        )
                else:
                    consecutive_snapshots = 0
                    last_snapshot_key = None

                step_is_noop = (
                    rejection is not None
                    or repeated_snapshot_noop
                    or (is_mutating and _is_noop_result(call.name, call_args, result_dict))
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
                    # Guide immediate escalation to locate_visual_target on view_changed=False
                    if (
                        call.name in {"ui_act", "ui_batch"}
                        and result_dict.get("view_changed") is False
                        and "escalation_required" not in result_dict
                    ):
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

                # Supersede earlier ui_snapshot payloads once a fresh snapshot succeeds
                # so stale element trees do not bloat small local contexts or cause stale refs.
                if call.name == "ui_snapshot" and not is_error and result_dict.get("ok") is True:
                    superseded_content = (
                        '{"ok": true, "superseded": true, '
                        '"note": "Replaced by newer ui_snapshot; '
                        'use refs from the latest snapshot only."}'
                    )
                    for idx, prev_msg in enumerate(messages):
                        if prev_msg.role == "tool" and prev_msg.tool_name == "ui_snapshot":
                            messages[idx] = prev_msg.model_copy(
                                update={"content": superseded_content}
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
