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
import hashlib
import inspect
import json
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from clea.config import build_planner_provider, load_planner_config
from clea.core.circuit_breaker import (
    snapshot_progress_signature,
)
from clea.core.hooks import (
    UNGROUNDED_GUI_ACTIONS as _UNGROUNDED_GUI_ACTIONS,
)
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
from clea.core.hooks import (
    normalize_grounded_tool_args as _normalize_grounded_tool_args,
)
from clea.core.hooks import (
    validate_grounded_tool_call as _validate_grounded_tool_call,
)
from clea.core.policy import (
    InteractionMode,
    RuntimePermissionMode,
    RuntimePolicyEngine,
)
from clea.core.protocol import (
    HarnessGoalMode,
    TaskProgressData,
    TaskRunResult,
    VerificationScope,
    new_id,
)
from clea.mcp.host import McpClientHost
from clea.mcp.router import DEFAULT_MAX_MCP_TOOLS
from clea.providers.base import LLMProvider, Message, TokenUsage, ToolCall
from clea.providers.openai_compat import is_localhost_url
from clea.tools.registry import AuditLogger, ToolDefinition, ToolRegistry

logger = logging.getLogger(__name__)

DEFAULT_PLANNER_MODEL = "gemini-3.8-flash"
DEFAULT_MAX_PLANNER_STEPS = 12
DEFAULT_MAX_CONSECUTIVE_NOOPS = 2

# Registry tools intentionally exposed to TaskPlanner (excludes raw screenshot/vision dump
# tools like inspect_screen/look_at_screen so raw PNGs never leak back into Voice).
_PLANNER_REGISTRY_ALLOWLIST: tuple[str, ...] = (
    "open_url",
    "open_or_focus_app",
    "control_media_volume",
    "manage_window",
    "system_control",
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
    "write_file",
    "read_file",
    "edit_file",
    "list_directory",
    "run_shell_command",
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
        "system_control",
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
        "write_file",
        "read_file",
        "edit_file",
        "list_directory",
        "run_shell_command",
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
                "create",
                "write",
                "html",
                "script",
                "code",
                "command",
                "shell",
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
_URL_OR_DOMAIN_RE = re.compile(
    r"(?:https?://\S+|\bwww\.\S+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\."
    r"(?:com|org|net|io|gov|edu|co|dev|ai|app|tv|gg|me|uk|in|de|fr|jp|ca|au|xyz|info|site)\b)",
    re.IGNORECASE,
)
_FILE_EXT_OR_PATH_RE = re.compile(
    r"(?:[a-z]:\\|/[a-z0-9_.-]+/|\.[a-z0-9]{2,5}\b)",
    re.IGNORECASE,
)
_TIME_EXPR_RE = re.compile(
    r"(?:\b\d+\s*(?:m|min|mins|s|sec|secs|h|hr|hrs)\b|\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(?:am|pm)\b)",
    re.IGNORECASE,
)
_CLIPBOARD_SHORTCUT_RE = re.compile(r"\bctrl\+[cv]\b", re.IGNORECASE)
_MULTI_STEP_BATCH_RE = re.compile(
    r"\b(?:batch|sequence|steps?|multi[- ]?step|in\s+one\s+go|then|afterwards|after\s+that|"
    r"type\b.*\band\s+(?:press|hit|submit)|press\s+(?:enter|tab)\s+after)\b",
    re.IGNORECASE,
)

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
    # Gate ui_batch to explicit multi-step/batch goals on compact local models (~335 tok saved
    # per single-action hop; ui_act handles individual grounded clicks/fills cleanly).
    if "ui_batch" in selected and not _MULTI_STEP_BATCH_RE.search(goal):
        selected.discard("ui_batch")
    lowered = goal.lower()
    tokens = set(_GOAL_TOKEN_RE.findall(lowered))
    for tool_group, keywords in _PLANNER_OPTIONAL_TOOL_GROUPS:
        if tokens & keywords:
            selected.update(tool_group)
    goal_without_urls = _URL_OR_DOMAIN_RE.sub(" ", goal)
    if _FILE_EXT_OR_PATH_RE.search(goal_without_urls):
        selected.update(_FILE_TOOL_GROUP)
    if _TIME_EXPR_RE.search(goal):
        selected.update(_TIMER_TOOL_GROUP)
    if _CLIPBOARD_SHORTCUT_RE.search(goal):
        selected.update(_CLIPBOARD_TOOL_GROUP)
    return selected


_DETERMINISTIC_LOCAL_MUTATING_TOOLS: frozenset[str] = frozenset(
    {
        "system_control",
        "control_media_volume",
        "write_clipboard",
        "transform_clipboard",
        "save_clipboard_to_file",
        "open_path_or_url",
        "manage_file",
        "write_file",
        "edit_file",
        "run_shell_command",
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
        "system_control",
        "control_system",
        "write_clipboard",
        "transform_clipboard",
        "save_clipboard_to_file",
        "open_path_or_url",
        "manage_file",
        "write_file",
        "edit_file",
        "run_shell_command",
        "set_timer",
        "set_reminder",
    }
)

_UI_STATE_MUTATING_TOOLS: frozenset[str] = frozenset({"ui_act", "ui_batch", "gui_action"})

_FILE_WRITE_TOOLS: frozenset[str] = frozenset(
    {
        "write_file",
        "edit_file",
        "save_clipboard_to_file",
    }
)
_MUTATING_MANAGE_FILE_ACTIONS: frozenset[str] = frozenset(
    {
        "write",
        "edit",
        "create",
        "append",
        "replace",
        "move",
        "rename",
        "delete",
        "delete_permanent",
        "mkdir",
    }
)
_CONCEPTUAL_QA_PREFIX_RE = re.compile(
    r"^\s*(?:what(?:'s|\s+is|\s+are|\s+does|\s+do|\s+was|\s+were)|"
    r"who(?:'s|\s+is|\s+are|\s+was|\s+wrote)|"
    r"when(?:'s|\s+was|\s+did)|"
    r"where(?:'s|\s+is|\s+are)|"
    r"why(?:\s+is|\s+are|\s+do|\s+does|\s+did)|"
    r"how(?:\s+do\s+i|\s+does|\s+to|\s+can\s+i|\s+many|\s+much)|"
    r"explain|describe|define|compare|summarize|summarise|list|compute|calculate|"
    r"solve|translate|convert|brainstorm|outline|tell\s+me\s+about)\b",
    re.IGNORECASE,
)
_EXPLICIT_DISK_OUTPUT_CLAUSE_RE = re.compile(
    r"(?:"
    r"\b(?:save|write|output|export|append|dump)\s+"
    r"(?:it|this|them|that|results?|output|answer|the\s+\w+(?:\s+\w+)?)\s+"
    r"(?:to|into|in|on)\s+"
    r"(?:a\s+file|the\s+file|disk|desktop|documents|(?:my|the)\s+(?:desktop|documents)|"
    r"[a-z]:\\|~/|\S+\.[a-z0-9]{1,5}\b)"
    r"|\b(?:create|make|write|save|edit|modify|update|delete|remove|rename|move|patch)\s+"
    r"(?:a\s+|the\s+|new\s+)?(?:file|folder|directory)\b"
    r"|\b(?:on|to)\s+(?:my\s+|the\s+)?(?:desktop|documents)\b"
    r")",
    re.IGNORECASE,
)
_GOAL_FILE_WRITE_RE = re.compile(
    r"(?:"
    r"(?:^|[.;]\s*|\b(?:and|then|please)\s+)"
    r"(?:write|create|save|edit|modify|update|delete|remove|rename|move|append|patch)\b"
    r"[^.!?\n]{0,45}(?:\b(?:file|files|folder|directory|document|notes?|report|csv|"
    r"json|html|md|txt|py|ts|tsx|js|yaml|yml|toml|desktop|documents|disk|repo|workspace)\b"
    r"|\S+\.[a-z0-9]{1,5}\b)"
    r"|\b(?:save|write|output|export)\s+(?:it\s+|this\s+|them\s+|the\s+\w+\s+)?to\s+"
    r"(?:a\s+file|disk|desktop|documents|[a-z]:\\|~/|\S+\.[a-z0-9]{1,5}\b)"
    r"|\b(?:on|to)\s+(?:my\s+|the\s+)?(?:desktop|documents)\b"
    r")",
    re.IGNORECASE,
)
_GOAL_MUTATION_OR_OS_ACTION_RE = re.compile(
    r"(?:"
    r"(?:^|[.;]\s*|\b(?:then|and\s+then|please)\s+)"
    r"(?:open|launch|focus|switch\s+to|close\s+(?!with\b)|click|tap|press|type\s+into|scroll|drag|"
    r"snap|maximize|minimize|restore|mute|unmute|set\s+(?:volume|brightness|timer|alarm|"
    r"reminder)|turn\s+(?:on|off|up|down)|play|pause|resume|skip|navigate\s+to|go\s+to|"
    r"visit|submit\s+the\s+form|send\s+(?:the\s+)?(?:message|email)|run\s+(?:pytest|tests?|"
    r"build|command|shell|script|npm|pnpm|git)|git\s+(?:commit|push|checkout)|install|kill)\b"
    r"|https?://|www\."
    r")",
    re.IGNORECASE,
)
_CONCEPTUAL_FOLLOWUP_OS_ACTION_RE = re.compile(
    r"(?:"
    r"(?:[.;]\s*|\bthen\s+|\band\s+then\s+)"
    r"(?:open|launch|focus|switch\s+to|click|run\s+(?:pytest|tests?|build|command|shell|"
    r"script|npm|pnpm|git)|set\s+(?:volume|brightness|timer|alarm|reminder)|"
    r"mute|unmute|play|pause|navigate\s+to|send\s+(?:the\s+)?(?:message|email))\b"
    r"|https?://|www\."
    r")",
    re.IGNORECASE,
)
_SHELL_FILE_MUTATE_RE = re.compile(
    r"(?:"
    r"(?:^|[;|&]\s*)(?:out-file|set-content|add-content|new-item|remove-item|copy-item|"
    r"move-item|rename-item|touch|tee|rm|mv|cp|mkdir|md|ni|sc)\b"
    r"|\s(?:1|2)?>>?\s*(?:\"|'|[A-Za-z_./\\~])"
    r"|\bopen\s*\([^)]*['\"][wax+]"
    r"|\.write_(?:text|bytes)\s*\("
    r")",
    re.IGNORECASE,
)


def _goal_explicitly_requests_file_write(goal: str) -> bool:
    text = (goal or "").strip()
    if not text:
        return False
    if _EXPLICIT_DISK_OUTPUT_CLAUSE_RE.search(text):
        return True
    if _CONCEPTUAL_QA_PREFIX_RE.match(text):
        return False
    return bool(_GOAL_FILE_WRITE_RE.search(text))


def _goal_requires_mutation(goal: str) -> bool:
    text = (goal or "").strip()
    if not text:
        return True
    if _goal_explicitly_requests_file_write(text):
        return True
    if _CONCEPTUAL_QA_PREFIX_RE.match(text):
        return bool(_CONCEPTUAL_FOLLOWUP_OS_ACTION_RE.search(text))
    return bool(_GOAL_MUTATION_OR_OS_ACTION_RE.search(text))


def _is_substantive_text_response(text: str) -> bool:
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    # Reject bare punctuation / single-character non-alnum noise
    if not any(ch.isalnum() for ch in cleaned):
        return False
    return True


def _is_unsolicited_file_write_call(tool_name: str, arguments: dict[str, Any]) -> bool:
    norm = (tool_name or "").strip().lower()
    if norm in _FILE_WRITE_TOOLS:
        return True
    if norm == "manage_file":
        act = str((arguments or {}).get("action") or "").strip().lower()
        return act in _MUTATING_MANAGE_FILE_ACTIONS
    if norm == "run_shell_command":
        cmd = str((arguments or {}).get("command") or "")
        return bool(_SHELL_FILE_MUTATE_RE.search(cmd))
    return False


_PLANNER_SYSTEM_PROMPT = (
    "You are Clea's stateless grounded Desktop & MCP TaskPlanner executing a user goal inside "
    "CleaDaemon.\n"
    "## Grounded Escalation Ladder (STRICT ORDER)\n"
    "1. **Tier 0 — MCP Tools (`<server>__<tool>`):** Whenever a matching MCP tool is available "
    "in your tool list, ALWAYS prefer calling it directly first (~200 ms deterministic execution, "
    "zero fragile GUI clicks).\n"
    "2. **Tier 1 — Browser DOM (`b#`):** For websites or web services, call `open_url` directly "
    "first (do not try `open_or_focus_app` for websites), then `ui_snapshot` -> `ui_act` / "
    "`ui_batch` on `b#` refs.\n"
    "3. **Tier 2 — COM UIA (`e#`):** For native Windows desktop apps, use `open_or_focus_app` / "
    "`manage_window` / `system_control` / `control_system` / `ui_snapshot` -> `ui_act` / "
    "`ui_batch` on `e#` refs.\n"
    "4. **Tier 3a — WinRT OCR (`o#`):** `ui_snapshot` automatically returns clickable OCR text "
    "refs (`o1..oN`) on `chrome_only` or sparse (<5 interactive controls) windows; act on them "
    "via `ui_act(ref='o#', ...)` or `ui_batch`.\n"
    "5. **Tier 3b — Cloud Flash Visual Grounding (`v#`):** Whenever a UI click returns "
    "`view_changed: false`, OR your target (such as an icon-only / unlabeled button) is missing "
    "from `ui_snapshot` elements, IMMEDIATELY call "
    "`locate_visual_target(target_description, app_name?, action='click' | 'locate')` (`v#`).\n"
    "## Speed, Grounding & Anti-Loop Rules\n"
    "- **Act immediately on Step 1:** Skip exploratory `ui_snapshot` when a direct tool "
    "(`open_url`, `open_or_focus_app`, `manage_window`, `system_control`, `control_system`, "
    "`control_media_volume`, `save_clipboard_to_file`, or an MCP tool) accomplishes the goal "
    "directly.\n"
    "- **Background-first for files & shell commands:** For creating, reading, or editing files "
    "or running shell commands, ALWAYS use silent background tools (`write_file`, `edit_file`, "
    "`read_file`, `list_directory`, `run_shell_command`)—NEVER open Notepad or click GUI buttons "
    "to create or save files.\n"
    "- **Parallelize & batch:** Emit independent read-only calls together in one turn, and group "
    "deterministic micro-sequences (<= 6 steps, e.g. click -> type -> press Enter) into ONE "
    "`ui_batch` call instead of separate round-trips.\n"
    "- NEVER guess raw pixel coordinates. `click_at` / `double_click` / `right_click` are "
    "forbidden; every click MUST target a grounded ref (`b#`, `e#`, `o#`, or `v#`).\n"
    "- NEVER call `ui_snapshot` twice in a row without an intervening action; if the target is "
    "not listed in the snapshot elements, escalate immediately to `locate_visual_target`.\n"
    "- On `stale_ref: true`, call `ui_snapshot` once to refresh refs rather than retrying the "
    "stale ref. NEVER repeat the same failing or `view_changed: false` action twice in a row—"
    "escalate to `locate_visual_target` (`v#`), switch grounded strategy, or stop honestly.\n"
    "- NEVER claim success unless the tool output proves `goal_verified: true`. Return ONE "
    "concise, plain-English summary sentence suitable for spoken confirmation."
)

# Lean system prompt for small-context local models (e.g. Ollama 4096-token default window).
# Preserves every grounded escalation, safety, and honesty invariant in ~half the tokens.
_COMPACT_PLANNER_SYSTEM_PROMPT = (
    "You are Clea's grounded Desktop & MCP TaskPlanner.\n"
    "Escalation order:\n"
    "1. Tier 0 MCP (`<server>__<tool>`): ALWAYS prefer matching MCP tools first.\n"
    "2. Tier 1 Browser (`b#`): For websites, call `open_url` first (never `open_or_focus_app`), "
    "then `ui_snapshot` -> `ui_act` on `b#` refs. To fill/search a searchbox or input ref "
    "(e.g. `b1`), call `ui_act(ref='b1', action='set_value', value='...')`, then click submit.\n"
    "3. Tier 2 UIA (`e#`): For native apps, use `open_or_focus_app` -> `ui_snapshot` -> "
    "`ui_act` on `e#` (use `system_control` for volume/brightness/media/theme).\n"
    "4. Tier 3a OCR (`o#`): Act on `o#` refs returned by `ui_snapshot`.\n"
    "5. Tier 3b Visual (`v#`): If `ui_snapshot` does not list your target button/icon, OR a "
    "click returns `view_changed: false`, IMMEDIATELY call "
    "`locate_visual_target(target_description, app_name?, action='click')`.\n"
    "Hard rules:\n"
    "- For creating/editing/reading files or running commands, ALWAYS use silent background "
    "tools (`write_file`, `edit_file`, `read_file`, `list_directory`, `run_shell_command`)—"
    "never open Notepad or click GUI buttons to create/save files.\n"
    "- Never use raw coordinates (`click_at`) or blind `type_text` without targeting a "
    "grounded ref (`b#`/`e#`/`o#`/`v#`).\n"
    "- On `stale_ref: true`, call `ui_snapshot` once to refresh refs instead of retrying the "
    "stale ref.\n"
    "- Never repeat `ui_snapshot` twice in a row, and never repeat a failing/`view_changed: false` "
    "action—escalate to `locate_visual_target` or stop.\n"
    "- If `open_or_focus_app` fails because an app is not installed/unavailable, STOP "
    "immediately without calling `ui_snapshot` or retrying and state that honestly.\n"
    "- Once all requested actions succeed with `goal_verified: true`, stop calling tools and "
    "end with ONE concise spoken-friendly sentence."
)


def _detect_adapter_unavailable_dict(result_dict: dict[str, Any]) -> str | None:
    """Return an error summary if *result_dict* signals ``adapter_unavailable``."""
    for key in ("error", "reason", "status"):
        val = result_dict.get(key)
        if isinstance(val, str) and "adapter_unavailable" in val.lower():
            return str(result_dict.get("message") or result_dict.get("error") or val).strip()
    return None


def resolve_planner_model(model: str | None = None) -> str:
    """Resolve the TaskPlanner model from explicit arg, CLEA_PLANNER_MODEL, or provider default."""
    return load_planner_config(model=model).model


_SLIM_GUI_OVERLAP_ACTIONS: frozenset[str] = frozenset({"click", "type", "press"})
_SLIM_UI_BATCH_OPS: frozenset[str] = frozenset(
    {"focus", "ui_act", "open_url", "press_keys", "scroll", "wait_ms"}
)
_SLIM_UI_BATCH_ITEM_KEYS: frozenset[str] = frozenset(
    {"op", "ref", "action", "value", "keys", "delta", "ms", "app_name", "url"}
)


def _sanitize_tool_definition_for_planner(
    defn: ToolDefinition,
    *,
    compact_schema: bool = True,
) -> ToolDefinition:
    """Strip ungrounded coordinate-click actions and slim overlapping local planner schemas."""
    if defn.name == "gui_action":
        schema = copy.deepcopy(defn.input_schema)
        props = schema.get("properties")
        if isinstance(props, dict):
            action_prop = props.get("action")
            if isinstance(action_prop, dict) and isinstance(action_prop.get("enum"), list):
                excluded = (
                    _UNGROUNDED_GUI_ACTIONS | _SLIM_GUI_OVERLAP_ACTIONS
                    if compact_schema
                    else _UNGROUNDED_GUI_ACTIONS
                )
                action_prop["enum"] = [
                    a for a in action_prop["enum"] if str(a).lower() not in excluded
                ]
            drop_keys = [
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
            ]
            if compact_schema:
                # Overlapping with ui_act (ref/key) or unused by local planner (hwnd/interval_ms)
                drop_keys.extend(["ref", "key", "interval_ms", "expected_hwnd"])
                for k in ("text", "keys", "delta", "seconds", "app_name"):
                    if isinstance(props.get(k), dict):
                        props[k].pop("description", None)
                if isinstance(props.get("action"), dict):
                    props["action"].pop("description", None)
            for coord_key in drop_keys:
                props.pop(coord_key, None)
        return ToolDefinition(
            name=defn.name,
            description=(
                "Keyboard input (type_text, press_keys), scroll, wait, or browser history. "
                "Raw click_at is forbidden; use ui_act for ref clicks/fills."
            )
            if compact_schema
            else (
                "Keyboard input (type_text, press_keys), scroll, wait, browser history, or "
                "grounded ref='b#' actions. Raw click_at is forbidden; use ui_act."
            ),
            input_schema=schema,
            risk_level=defn.risk_level,
            auto_approve=defn.auto_approve,
            policy=defn.policy,
        )

    if defn.name == "locate_visual_target":
        return ToolDefinition(
            name=defn.name,
            description=(
                "Visually locate an icon or unlabeled control and return ref 'v#'; pass "
                "action='click' to click it immediately."
            ),
            input_schema=defn.input_schema,
            risk_level=defn.risk_level,
            auto_approve=defn.auto_approve,
            policy=defn.policy,
        )

    if defn.name == "ui_batch":
        schema = copy.deepcopy(defn.input_schema)
        props = schema.get("properties")
        if isinstance(props, dict):
            if compact_schema:
                props.pop("stop_on_error", None)
                props.pop("stop_on_window_change", None)
            steps_prop = props.get("steps")
            if isinstance(steps_prop, dict):
                steps_prop["maxItems"] = 6
                if compact_schema:
                    steps_prop["description"] = "1-6 UI steps."
                items = steps_prop.get("items")
                if isinstance(items, dict) and isinstance(items.get("properties"), dict):
                    item_props = items["properties"]
                    op_prop = item_props.get("op")
                    if isinstance(op_prop, dict) and isinstance(op_prop.get("enum"), list):
                        if compact_schema:
                            op_prop["enum"] = [
                                op
                                for op in op_prop["enum"]
                                if str(op).lower() in _SLIM_UI_BATCH_OPS
                            ]
                        else:
                            op_prop["enum"] = [
                                op
                                for op in op_prop["enum"]
                                if str(op).lower() not in _UNGROUNDED_GUI_ACTIONS
                            ]
                    if compact_schema:
                        for k in list(item_props.keys()):
                            if k not in _SLIM_UI_BATCH_ITEM_KEYS:
                                item_props.pop(k, None)
                        for k in ("action", "ms"):
                            if isinstance(item_props.get(k), dict):
                                item_props[k].pop("description", None)
                    else:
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
            description=(
                "Run 1-6 UI steps (op='ui_act' with ref/action/value, focus, open_url, "
                "press_keys, scroll, wait_ms)."
            ),
            input_schema=schema,
            risk_level=defn.risk_level,
            auto_approve=defn.auto_approve,
            policy=defn.policy,
        )

    return defn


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
    if tool_name == "ui_snapshot":
        app = str(arguments.get("app_name") or "").strip().lower()
        inc_ocr = bool(arguments.get("include_ocr"))
        return f"snap:{app}:{inc_ocr}"
    if tool_name == "open_or_focus_app":
        app = str(arguments.get("app_name") or "").strip().lower()
        return f"app:{app}"
    return json.dumps(arguments, sort_keys=True, default=str)[:160]


def _snapshot_state_signature(result: dict[str, Any]) -> str:
    """Stable signature of a successful ``ui_snapshot`` window & element state."""
    elements = result.get("elements")
    norm_elements: list[tuple[Any, ...]] = []
    if isinstance(elements, list):
        for el in elements:
            if isinstance(el, dict):
                norm_elements.append(
                    (
                        str(el.get("ref") or "").strip().lower(),
                        str(el.get("role") or "").strip().lower(),
                        str(el.get("name") or "").strip(),
                        el.get("value"),
                        el.get("checked"),
                        el.get("selected"),
                        el.get("expanded"),
                        el.get("enabled"),
                    )
                )
    sig_obj = {
        "source": str(result.get("source") or "").strip().lower(),
        "app": str(result.get("app") or result.get("process_name") or "").strip().lower(),
        "window_title": str(result.get("window_title") or result.get("page_title") or "").strip(),
        "url": str(result.get("url") or "").strip(),
        "coverage": str(result.get("accessibility_coverage") or "").strip().lower(),
        "elements": norm_elements,
    }
    return json.dumps(sig_obj, sort_keys=True, separators=(",", ":"), default=str)


_COMPACT_STRIP_TELEMETRY_KEYS: frozenset[str] = frozenset(
    {
        "elements_by_ref",
        "capture_bounds",
        "image_size",
        "screenshot_path",
        "before_fingerprint",
        "after_fingerprint",
        "view_fingerprint",
        "state_diff",
        "box_2d",
        "bbox",
        "physical_x",
        "physical_y",
        "cx",
        "cy",
        "x",
        "y",
        "visual_delta",
        "latency_ms",
    }
)


def _compact_snapshot_result_for_context(
    result: dict[str, Any],
    *,
    max_elements: int = 35,
) -> dict[str, Any]:
    """Strip coordinate/geometry/URL bloat from a ``ui_snapshot`` payload for small contexts."""
    compact: dict[str, Any] = {}
    for key, val in result.items():
        if key in {
            "elements_by_ref",
            "capture_bounds",
            "image_size",
            "screenshot_path",
            "before_fingerprint",
            "after_fingerprint",
            "state_diff",
        }:
            continue
        if key == "elements" and isinstance(val, list):
            slim_elems: list[Any] = []
            for el in val[:max_elements]:
                if not isinstance(el, dict):
                    slim_elems.append(el)
                    continue
                slim: dict[str, Any] = {}
                for ek, max_len in (
                    ("ref", 16),
                    ("role", 32),
                    ("name", 72),
                    ("value", 80),
                    ("placeholder", 64),
                ):
                    ev = el.get(ek)
                    if ev is not None and ev != "":
                        if ek == "placeholder" and ev == el.get("name"):
                            continue
                        slim[ek] = ev[:max_len] if isinstance(ev, str) and len(ev) > max_len else ev
                for bk in ("checked", "selected", "expanded"):
                    if isinstance(el.get(bk), bool):
                        slim[bk] = el[bk]
                if el.get("enabled") is False:
                    slim["enabled"] = False
                slim_elems.append(slim)
            compact[key] = slim_elems
            if len(val) > max_elements:
                compact["elements_truncated"] = len(val) - max_elements
        else:
            compact[key] = val
    return compact


def _compact_tool_result_for_context(
    result: dict[str, Any],
    *,
    tool_name: str,
    is_error: bool,
) -> dict[str, Any]:
    """Trim verbose telemetry and oversized text payloads for small-context models."""
    if tool_name == "ui_snapshot" and not is_error and result.get("ok") is True:
        return _compact_snapshot_result_for_context(result)

    compact: dict[str, Any] = {}
    for key, val in result.items():
        if key in _COMPACT_STRIP_TELEMETRY_KEYS:
            continue
        if key == "details" and isinstance(val, str):
            compact[key] = val[:117] + "..." if len(val) > 120 else val
        elif tool_name == "ui_batch" and key == "snapshot" and isinstance(val, dict):
            compact[key] = _compact_snapshot_result_for_context(val)
        elif (
            key in {"text", "content", "output", "stdout", "stderr", "summary", "result"}
            and isinstance(val, str)
            and len(val) > 1200
        ):
            compact[key] = val[:1197] + "..."
        else:
            compact[key] = val
    return compact


_COMPACT_PRESERVE_EXACT_KEYS: tuple[str, ...] = (
    "ok",
    "status",
    "goal_verified",
    "view_changed",
    "found",
    "ref",
    "matched_label",
    "muted",
    "volume",
    "level",
    "completed_steps",
    "count",
    "escalation_required",
    "ui_state_unchanged_after_action",
    "superseded",
)
_COMPACT_TRUNCATED_STR_KEYS: tuple[str, ...] = (
    "error",
    "abort_reason",
    "url",
    "app",
    "window_title",
    "path",
    "file_path",
    "saved_path",
    "timer_id",
    "reminder_id",
)
_COMPACT_DATA_STR_KEYS: tuple[str, ...] = ("text", "content", "result", "output", "summary")
_COMPACT_DATA_LIST_KEYS: tuple[str, ...] = ("files", "matches", "results", "items")

_PRIOR_STEPS_MARKER = "\n\n[Completed earlier steps]\n"


def _compact_older_tool_result_content(raw_content: str) -> str:
    """Compact an older completed tool response while preserving essential outcome fields."""
    if len(raw_content) <= 100:
        return raw_content
    try:
        data = json.loads(raw_content)
    except Exception:
        return raw_content[:160] + "..." if len(raw_content) > 163 else raw_content
    if not isinstance(data, dict):
        return raw_content[:160] + "..." if len(raw_content) > 163 else raw_content
    if data.get("superseded") is True or data.get("status") == "superseded_snapshot":
        return raw_content

    compact: dict[str, Any] = {}
    for key in _COMPACT_PRESERVE_EXACT_KEYS:
        if key in data and data[key] is not None:
            compact[key] = data[key]
    for key in _COMPACT_TRUNCATED_STR_KEYS:
        val = data.get(key)
        if val is not None and val != "":
            sval = str(val)
            compact[key] = sval[:64] + "..." if len(sval) > 67 else sval
    for key in _COMPACT_DATA_STR_KEYS:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            compact[key] = val[:120] + "..." if len(val) > 123 else val
    for key in _COMPACT_DATA_LIST_KEYS:
        val = data.get(key)
        if isinstance(val, list) and val:
            trimmed: list[Any] = []
            for item in val[:3]:
                sitem = (
                    json.dumps(item, separators=(",", ":"), default=str)
                    if isinstance(item, (dict, list))
                    else str(item)
                )
                trimmed.append(sitem[:55] + "..." if len(sitem) > 58 else sitem)
            compact[key] = trimmed
            if len(val) > 3:
                compact[f"total_{key}"] = len(val)
    serialized = json.dumps(compact, separators=(",", ":"), default=str)
    return serialized if len(serialized) < len(raw_content) else raw_content


def _summarize_folded_turn_group(
    assistant_msg: Message,
    tool_msgs: list[Message],
) -> str:
    """Format one completed (assistant tool_calls + tool responses) turn as a compact bullet."""
    tool_by_id = {m.tool_call_id: m for m in tool_msgs if m.tool_call_id}
    parts: list[str] = []
    for idx, call in enumerate(assistant_msg.tool_calls or []):
        tmsg = tool_by_id.get(call.id) or (tool_msgs[idx] if idx < len(tool_msgs) else None)
        args = call.arguments or {}
        brief_args: list[str] = []
        for ak in (
            "url",
            "app_name",
            "ref",
            "control",
            "action",
            "value",
            "level",
            "path",
            "target_description",
        ):
            av = args.get(ak)
            if av is not None and av != "":
                sav = str(av)
                brief_args.append(f"{ak}={sav[:32]}")
        arg_str = ", ".join(brief_args[:3])

        outcome = "ok"
        if tmsg is not None:
            try:
                tdata = json.loads(tmsg.content)
            except Exception:
                tdata = None
            if isinstance(tdata, dict):
                if tdata.get("ok") is False or tmsg.is_error:
                    err = str(tdata.get("error") or "failed")[:50]
                    outcome = f"err:{err}"
                else:
                    bits = ["ok"]
                    if tdata.get("goal_verified") is True:
                        bits.append("verified")
                    elif tdata.get("view_changed") is False:
                        bits.append("view_changed=false")
                    for dk in ("text", "result", "path", "saved_path"):
                        dv = tdata.get(dk)
                        if isinstance(dv, str) and dv.strip():
                            bits.append(f"{dk}={dv[:45]!r}")
                            break
                    for lk in ("matches", "files"):
                        lv = tdata.get(lk)
                        if isinstance(lv, list) and lv:
                            bits.append(f"{lk}={lv[:2]}")
                            break
                    outcome = ",".join(bits)
        parts.append(f"{call.name}({arg_str})->{outcome}")
    return "- " + "; ".join(parts) if parts else "- step completed"


def _compact_history_for_small_context(
    messages: list[Message],
    *,
    keep_recent_tools: int = 2,
    keep_recent_turns: int = 4,
    max_history_chars: int = 3400,
) -> None:
    """Trim older tool outputs and fold oldest completed turns for small-context models.

    Preserves the initial user goal, any mid-flight steering messages, all tool outputs
    from the latest assistant turn, the latest live ``ui_snapshot`` (so grounded refs
    stay usable), and strict ``assistant`` -> ``tool`` turn pairing with matching
    ``tool_call_id``s.
    """
    tool_indices = [i for i, m in enumerate(messages) if m.role == "tool"]
    if not tool_indices:
        return

    latest_live_snapshot_idx: int | None = None
    for idx in reversed(tool_indices):
        msg = messages[idx]
        if (
            msg.tool_name == "ui_snapshot"
            and not msg.is_error
            and not msg.artifact_expired
            and '"superseded":true' not in msg.content
            and '"superseded": true' not in msg.content
            and '"superseded_snapshot"' not in msg.content
        ):
            latest_live_snapshot_idx = idx
            break

    turn_spans: list[tuple[int, int]] = []
    pos = 1
    while pos < len(messages):
        m = messages[pos]
        if m.role == "assistant" and m.tool_calls:
            end = pos + 1
            while end < len(messages) and messages[end].role == "tool":
                end += 1
            if end > pos + 1:
                turn_spans.append((pos, end))
            pos = end
        else:
            pos += 1

    # 1. Compact individual older tool results outside the most recent tool window,
    #    always protecting every tool output from the latest assistant turn so parallel
    #    tool-call results are never truncated before the model sees them.
    protected: set[int] = set(tool_indices[-keep_recent_tools:])
    if turn_spans:
        last_start, last_end = turn_spans[-1]
        for idx in range(last_start + 1, last_end):
            protected.add(idx)
    if latest_live_snapshot_idx is not None:
        protected.add(latest_live_snapshot_idx)

    if len(tool_indices) > len(protected):
        for idx in tool_indices:
            if idx in protected:
                continue
            msg = messages[idx]
            compacted = _compact_older_tool_result_content(msg.content)
            if compacted != msg.content:
                messages[idx] = msg.model_copy(update={"content": compacted})

        cutoff = min(protected)
        for idx in range(cutoff):
            msg = messages[idx]
            if msg.role == "assistant" and msg.tool_calls and msg.content:
                messages[idx] = msg.model_copy(update={"content": ""})

    # 2. Fold oldest completed (assistant tool_calls + tool...) turn groups once the
    #    conversation exceeds target_keep turns, skipping over steering user messages
    #    and the latest live snapshot turn without halting subsequent folding.
    if not messages or messages[0].role != "user":
        return

    total_chars = sum(len(m.content or "") for m in messages)
    target_keep = keep_recent_turns
    if total_chars > max_history_chars and len(turn_spans) > 2:
        target_keep = min(target_keep, 2)

    if len(turn_spans) <= target_keep:
        return

    candidate_spans = turn_spans[:-target_keep]
    folded_lines: list[str] = []
    spans_to_delete: list[tuple[int, int]] = []
    for start, end in candidate_spans:
        if latest_live_snapshot_idx is not None and start <= latest_live_snapshot_idx < end:
            continue
        folded_lines.append(
            _summarize_folded_turn_group(messages[start], messages[start + 1 : end])
        )
        spans_to_delete.append((start, end))

    if folded_lines:
        base_user = messages[0].content
        if _PRIOR_STEPS_MARKER in base_user:
            new_user_content = base_user + "\n" + "\n".join(folded_lines)
        else:
            new_user_content = base_user + _PRIOR_STEPS_MARKER + "\n".join(folded_lines)
        messages[0] = messages[0].model_copy(update={"content": new_user_content})
        for start, end in reversed(spans_to_delete):
            del messages[start:end]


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
        policy_engine: RuntimePolicyEngine | None = None,
        hook_pipeline: HookPipeline | None = None,
        interaction_mode: InteractionMode = InteractionMode.EXECUTE,
        permission_mode: RuntimePermissionMode = RuntimePermissionMode.AUTO_SAFE,
        workspace_root: Path | None = None,
        goal_mode: HarnessGoalMode = "auto",
        forbid_unscoped_writes: bool = False,
        confirm_callback: Callable[[ToolDefinition, dict[str, Any]], bool] | None = None,
    ) -> None:
        self._registry = registry
        self._mcp_host = mcp_host
        self._provider = provider
        self._explicit_model = model
        self._model = resolve_planner_model(model)
        self._on_progress = on_progress
        self._on_cancel_inflight = on_cancel_inflight
        self._audit = audit_logger
        self._confirm_callback = confirm_callback
        self._default_max_steps = max(1, min(200, int(max_steps)))
        self._max_mcp_tools = max(1, min(DEFAULT_MAX_MCP_TOOLS, int(max_mcp_tools)))
        self._max_consecutive_noops = max(1, int(max_consecutive_noops))
        self.policy_engine = policy_engine or RuntimePolicyEngine(
            default_interaction_mode=interaction_mode,
            default_permission_mode=permission_mode,
        )
        self.interaction_mode = interaction_mode
        self.permission_mode = permission_mode
        self.workspace_root = workspace_root
        self.goal_mode: HarnessGoalMode = goal_mode
        self.forbid_unscoped_writes = bool(forbid_unscoped_writes)
        if hook_pipeline is not None:
            self.hook_pipeline = hook_pipeline
        else:
            pipe = HookPipeline()
            pipe.add("before_tool_call", ArgValidationHook())
            pipe.add("before_tool_call", GroundingEnforcementHook(enforce_grounded_refs=True))
            pipe.add("before_tool_call", RuntimePolicyApprovalHook(self.policy_engine))
            pipe.add("after_tool_call", VerificationHonestyHook())
            pipe.add("after_tool_call", EscalationHintHook())
            pipe.add("after_tool_call", InterruptStopHook())
            pipe.add("on_compaction", SnapshotSupersedeHook())
            pipe.add("on_run_complete", HonestOutcomeGateHook())
            self.hook_pipeline = pipe
        self._active_tasks: dict[str, _RunningTask] = {}
        self._sanitized_registry_cache_key: tuple[bool, tuple[tuple[str, int], ...]] | None = None
        self._sanitized_registry_cache_refs: tuple[ToolDefinition, ...] = ()
        self._sanitized_registry_cache_tools: list[ToolDefinition] = []

    def _get_sanitized_registry_tools(self) -> list[ToolDefinition]:
        reg_defs = self._registry.list_definitions()
        compact_schema = self._uses_compact_tool_routing()
        cache_key = (compact_schema, tuple((d.name, id(d)) for d in reg_defs))
        if self._sanitized_registry_cache_key == cache_key:
            return self._sanitized_registry_cache_tools
        registry_by_name = {d.name: d for d in reg_defs}
        sanitized: list[ToolDefinition] = []
        for allowed_name in _PLANNER_REGISTRY_ALLOWLIST:
            defn = registry_by_name.get(allowed_name)
            if defn is not None:
                sanitized.append(
                    _sanitize_tool_definition_for_planner(defn, compact_schema=compact_schema)
                )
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
        try:
            defn = self._registry.get(tool_name)
            if defn.policy is not None:
                if defn.policy.parallel_safe:
                    return True
                if defn.policy.dynamic_effect_fn is not None:
                    return self.policy_engine.effective_effect(defn, arguments) == "read_only" and (
                        tool_name == "manage_file"
                    )
                return False
        except KeyError:
            pass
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
        self._provider = build_planner_provider(model=self._explicit_model)
        return self._provider

    def _uses_compact_tool_routing(self) -> bool:
        if self._provider is not None:
            return bool(getattr(self._provider, "compact_tool_schemas", False))
        cfg = load_planner_config(model=self._explicit_model)
        return cfg.provider == "openai_compat" and is_localhost_url(cfg.base_url or "")

    def _should_forbid_unscoped_writes(
        self,
        goal: str,
        *,
        goal_mode: HarnessGoalMode,
    ) -> bool:
        if goal_mode == "text_only":
            return True
        if self.workspace_root is not None:
            return False
        if not self.forbid_unscoped_writes:
            return False
        if goal_mode == "workspace_mutation":
            return False
        return not _goal_explicitly_requests_file_write(goal)

    def build_tool_definitions(
        self,
        goal: str,
        *,
        goal_mode: HarnessGoalMode | None = None,
    ) -> list[ToolDefinition]:
        """Build the grounded tool list for ``goal``: <= 12 MCP tools + grounded OS tools."""
        eff_mode = goal_mode or self.goal_mode
        if eff_mode == "text_only":
            return []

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
        sanitized_tools = self._get_sanitized_registry_tools()
        sanitized_by_name = {d.name: d for d in sanitized_tools}
        selected_local = _select_registry_allowlist_for_goal(
            goal,
            sanitized_by_name,
            compact_routing=self._uses_compact_tool_routing(),
        )
        block_unscoped_writes = self._should_forbid_unscoped_writes(goal, goal_mode=eff_mode)
        for defn in sanitized_tools:
            if block_unscoped_writes and defn.name in _FILE_WRITE_TOOLS:
                continue
            if defn.name in selected_local and defn.name not in seen:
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
        goal_mode: HarnessGoalMode | None = None,
    ) -> TaskRunResult:
        """Execute a stateless multi-step goal and return one verified ``TaskRunResult``."""
        tid = (task_id or "").strip() or new_id()
        step_budget = (
            max(1, min(200, int(max_steps))) if max_steps is not None else self._default_max_steps
        )
        running = _RunningTask(task_id=tid, goal=goal.strip(), max_steps=step_budget)
        self._active_tasks[tid] = running

        inner_task = asyncio.create_task(
            self._run_loop(running, goal_mode=goal_mode or self.goal_mode),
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

    async def _run_loop(
        self,
        running: _RunningTask,
        *,
        goal_mode: HarnessGoalMode = "auto",
    ) -> TaskRunResult:
        tid = running.task_id
        goal_text = running.goal
        step_budget = running.max_steps
        provider = self._resolve_provider()
        compact_context = self._uses_compact_tool_routing()
        base_prompt = _COMPACT_PLANNER_SYSTEM_PROMPT if compact_context else _PLANNER_SYSTEM_PROMPT
        block_unscoped_writes = self._should_forbid_unscoped_writes(goal_text, goal_mode=goal_mode)
        if goal_mode == "text_only":
            system_prompt = (
                f"{base_prompt}\n\n"
                "## Text-Only Mode (No Workspace)\n"
                "This run is text-only with no workspace directory assigned. Answer directly in "
                "clear text without creating or writing any files on Desktop, Documents, or disk."
            )
        elif block_unscoped_writes:
            system_prompt = (
                f"{base_prompt}\n\n"
                "## No Workspace Assigned\n"
                "No workspace directory is assigned to this run. Do NOT create or write "
                "unsolicited files to Desktop, Documents, or the repository; return your answer "
                "directly as text unless the user explicitly requested a specific file path."
            )
        else:
            system_prompt = base_prompt

        messages: list[Message] = [Message(role="user", content=goal_text)]
        combined_goal_for_routing = goal_text
        tools = self.build_tool_definitions(combined_goal_for_routing, goal_mode=goal_mode)

        consecutive_noops = 0
        consecutive_snapshots = 0
        last_snapshot_key: str | None = None
        last_snapshot_app: str | None = None
        last_snapshot_include_ocr: bool | None = None
        last_snapshot_state_sig: str | None = None
        pending_ui_action: tuple[str, str, str, bool] | None = None
        unchanged_action_cycle_counts: dict[tuple[str, str, str], int] = {}
        consecutive_unchanged_cycles = 0
        noop_target_counts: dict[tuple[str, str], int] = {}
        readonly_failure_counts: dict[tuple[str, str], int] = {}
        identical_transport_failures: dict[tuple[str, str], int] = {}
        rolling_transport_failures: deque[bool] = deque(maxlen=6)
        unavailable_adapter_attempts: dict[str, int] = {}
        last_snapshot_progress_sig: tuple[Any, ...] | None = None
        consecutive_identical_snapshots = 0
        soft_blocked_snapshot_warned = False
        any_mutating_called = False
        any_non_blocked_tool_called = False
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
                tools = self.build_tool_definitions(combined_goal_for_routing, goal_mode=goal_mode)
            return steered

        for _hop in range(step_budget + 1):
            if running.cancel_event.is_set():
                return await self._finish_cancelled(running)

            _drain_steering()

            text_parts: list[str] = []
            tool_calls: list[ToolCall] = []
            thought_sig: str | None = None
            hop_usage: TokenUsage | None = None
            hop_start = time.perf_counter()

            try:
                async for chunk in provider.stream_turn(
                    messages=messages,
                    tools=tools,
                    system_prompt=system_prompt,
                ):
                    if running.cancel_event.is_set():
                        return await self._finish_cancelled(running)
                    if chunk.type == "text_delta" and chunk.text:
                        text_parts.append(chunk.text)
                    elif chunk.type == "tool_call" and chunk.tool_call is not None:
                        tool_calls.append(chunk.tool_call)
                    elif chunk.type == "done":
                        if chunk.thought_signature:
                            thought_sig = chunk.thought_signature
                        if chunk.usage is not None:
                            hop_usage = chunk.usage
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
            finally:
                hop_ms = (time.perf_counter() - hop_start) * 1000.0
                logger.info(
                    "task_planner_call task_id=%s provider=%s model=%s hop=%d tools=%d "
                    "tool_calls=%d duration_ms=%.1f input_tokens=%s output_tokens=%s "
                    "thought_tokens=%s cached_tokens=%s",
                    tid,
                    getattr(provider, "provider_name", "unknown"),
                    provider.model_name,
                    _hop + 1,
                    len(tools),
                    len(tool_calls),
                    hop_ms,
                    hop_usage.input_tokens if hop_usage else None,
                    hop_usage.output_tokens if hop_usage else None,
                    hop_usage.thought_tokens if hop_usage else None,
                    hop_usage.cached_tokens if hop_usage else None,
                )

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
                elif any_non_blocked_tool_called:
                    final_verified = last_readonly_ok
                elif _is_substantive_text_response(assistant_text) and (
                    goal_mode == "text_only"
                    or (goal_mode == "auto" and not _goal_requires_mutation(goal_text))
                ):
                    final_verified = True
                    last_verification_scope = "text_response"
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

                complete_ctx = await self.hook_pipeline.run_on_run_complete(
                    HookContext(
                        stage="on_run_complete",
                        run_id=tid,
                        user_text=goal_text,
                        goal_verified=final_verified,
                        summary=final_summary,
                    )
                )
                final_summary = complete_ctx.summary or final_summary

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
            pre_hook_cache: dict[int, HookContext] = {}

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
                            cand_args = _normalize_grounded_tool_args(
                                cand.name,
                                dict(cand.arguments or {}),
                            )
                            cand_mcp = self._mcp_host is not None and self._mcp_host.is_mcp_tool(
                                cand.name
                            )
                            cand_key = _target_fingerprint(cand.name, cand_args)
                            pair_key = (cand.name, cand_key)
                            in_run = seen_keys_in_run.get(pair_key, 0)
                            if (
                                "_argument_parse_error" not in cand_args
                                and self._is_parallel_safe_call(
                                    cand.name, cand_args, is_mcp=cand_mcp
                                )
                                and _validate_grounded_tool_call(cand.name, cand_args) is None
                                and (noop_target_counts.get(pair_key, 0) + in_run)
                                < self._max_consecutive_noops
                                and (readonly_failure_counts.get(pair_key, 0) + in_run)
                                < self._max_consecutive_noops
                            ):
                                cand_pre_ctx = pre_hook_cache.get(scan_idx)
                                if cand_pre_ctx is None:
                                    cand_tool_def: ToolDefinition | None = None
                                    if cand_mcp and self._mcp_host is not None:
                                        cand_tool_def = self._mcp_host.get_tool_definition(
                                            cand.name
                                        )
                                    else:
                                        try:
                                            cand_tool_def = self._registry.get(cand.name)
                                        except KeyError:
                                            cand_tool_def = None
                                    cand_pre_ctx = await self.hook_pipeline.run_before_tool_call(
                                        HookContext(
                                            stage="before_tool_call",
                                            run_id=tid,
                                            user_text=goal_text,
                                            tool_name=cand.name,
                                            arguments=dict(cand.arguments or {}),
                                            tool_definition=cand_tool_def,
                                            interaction_mode=self.interaction_mode,
                                            permission_mode=self.permission_mode,
                                            workspace_root=self.workspace_root,
                                            is_mcp=cand_mcp,
                                            compact_context=compact_context,
                                        )
                                    )
                                    pre_hook_cache[scan_idx] = cand_pre_ctx
                                if cand_pre_ctx.blocked_payload is not None:
                                    break
                                cand_args = cand_pre_ctx.arguments
                                run_indices.append((scan_idx, cand, cand_args, cand_mcp))
                                seen_keys_in_run[pair_key] = in_run + 1
                                budget_cursor -= 1
                            else:
                                break
                        if len(run_indices) >= 2:
                            try:
                                gathered = await asyncio.gather(
                                    *(
                                        self._execute_tool_call(
                                            c.name,
                                            c_args,
                                            is_mcp=c_mcp,
                                            available_tools=[t.name for t in tools],
                                        )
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
                raw_call_args = dict(call.arguments or {})
                is_mcp = self._mcp_host is not None and self._mcp_host.is_mcp_tool(call.name)
                tool_def_for_hook: ToolDefinition | None = None
                if is_mcp and self._mcp_host is not None:
                    tool_def_for_hook = self._mcp_host.get_tool_definition(call.name)
                else:
                    try:
                        tool_def_for_hook = self._registry.get(call.name)
                    except KeyError:
                        tool_def_for_hook = None

                # Hard unscoped-write sandbox: reject unsolicited file writes BEFORE
                # policy approval hooks so null-workspace subagents never trigger 120s
                # approval prompts or write unsolicited files to Desktop/Documents/repo.
                unscoped_write_rejection: dict[str, Any] | None = None
                if block_unscoped_writes and _is_unsolicited_file_write_call(
                    call.name, raw_call_args
                ):
                    unscoped_write_rejection = {
                        "ok": False,
                        "status": "blocked_unscoped_write",
                        "error": "unscoped_file_write_forbidden",
                        "goal_verified": False,
                        "verification_scope": "dispatch_only",
                        "hint": (
                            "No workspace is assigned to this run. Unsolicited file writes to "
                            "Desktop, Documents, or disk are forbidden by default—return your "
                            "answer directly as text instead."
                        ),
                    }

                if unscoped_write_rejection is not None:
                    call_args = raw_call_args
                    rejection = unscoped_write_rejection
                else:
                    # Delegate Guard 0 (malformed JSON), Guard 1 (grounding + @ref
                    # normalization), and RuntimePolicyEngine (plan mode, workspace containment,
                    # protected paths) to HookPipeline (reusing pre-checked batch contexts).
                    pre_ctx = pre_hook_cache.pop(call_idx, None)
                    if pre_ctx is None:
                        pre_ctx = await self.hook_pipeline.run_before_tool_call(
                            HookContext(
                                stage="before_tool_call",
                                run_id=tid,
                                user_text=goal_text,
                                tool_name=call.name,
                                arguments=raw_call_args,
                                tool_definition=tool_def_for_hook,
                                interaction_mode=self.interaction_mode,
                                permission_mode=self.permission_mode,
                                workspace_root=self.workspace_root,
                                is_mcp=is_mcp,
                                compact_context=compact_context,
                            )
                        )
                    call_args = pre_ctx.arguments
                    rejection = pre_ctx.blocked_payload
                target_key = _target_fingerprint(call.name, call_args)
                soft_blocked_snapshot = False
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
                    and not soft_blocked_snapshot_warned
                    and consecutive_identical_snapshots >= self._max_consecutive_noops
                    and last_snapshot_progress_sig is not None
                    and last_snapshot_progress_sig[:3]
                    == (
                        str(call_args.get("app_name") or "").strip().lower(),
                        bool(call_args.get("include_ocr")),
                        bool(call_args.get("interactive_only")),
                    )
                ):
                    soft_blocked_snapshot = True
                    soft_blocked_snapshot_warned = True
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
                            call.name,
                            call_args,
                            is_mcp=is_mcp,
                            available_tools=[t.name for t in tools],
                        )
                    except asyncio.CancelledError:
                        if running.cancel_event.is_set():
                            return await self._finish_cancelled(running)
                        raise
                    tier = _classify_tier(call.name, call_args, result_dict, is_mcp=is_mcp)
                    _record_tier(tier)

                # Determine verification and no-op / escalation status
                readonly_subaction = (
                    call.name == "system_control"
                    and str(call_args.get("action") or "").strip().lower() == "get"
                ) or (
                    call.name == "manage_window"
                    and str(call_args.get("action") or "").strip().lower()
                    in {"list", "inspect_layout", "layout"}
                )
                mcp_tool_info = (
                    self._mcp_host.get_tool(call.name)
                    if (is_mcp and self._mcp_host is not None)
                    else None
                )
                is_readonly_mcp = (
                    mcp_tool_info is not None and mcp_tool_info.risk_tier == "read_only"
                )
                is_mutating = not readonly_subaction and (
                    (is_mcp and not is_readonly_mcp)
                    or (call.name in _MUTATING_DESKTOP_TOOLS)
                    or (
                        call.name == "locate_visual_target"
                        and str(call_args.get("action") or "locate").strip().lower() != "locate"
                    )
                )
                is_unscoped_write_block = unscoped_write_rejection is not None
                if not is_unscoped_write_block:
                    any_non_blocked_tool_called = True
                if is_mutating and not is_unscoped_write_block:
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
                        "text_response",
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
                    if not last_readonly_ok and not soft_blocked_snapshot:
                        ro_fail_count = readonly_failure_counts.get((call.name, target_key), 0) + 1
                        readonly_failure_counts[(call.name, target_key)] = ro_fail_count
                        if ro_fail_count >= 2 and "anti_loop_hint" not in result_dict:
                            result_dict = dict(result_dict)
                            result_dict["anti_loop_hint"] = (
                                f"Read-only tool '{call.name}' failed {ro_fail_count} times for "
                                "this target. Pivot strategy immediately."
                            )
                    elif last_readonly_ok:
                        readonly_failure_counts.pop((call.name, target_key), None)

                # Track back-to-back identical ui_snapshot calls with no intervening action
                # AND unchanged ui_snapshot cycles after a UI-mutating action.
                repeated_snapshot_noop = False
                unchanged_cycle_noop = False
                unchanged_cycle_abort = False
                if call.name == "ui_snapshot" and not is_error and result_dict.get("ok") is True:
                    snap_state_sig = _snapshot_state_signature(result_dict)
                    snap_app = (
                        str(
                            call_args.get("app_name")
                            or result_dict.get("app")
                            or result_dict.get("process_name")
                            or ""
                        )
                        .strip()
                        .lower()
                    )
                    raw_inc_ocr = call_args.get("include_ocr")
                    snap_inc_ocr = (
                        bool(raw_inc_ocr)
                        if isinstance(raw_inc_ocr, bool)
                        else (int(result_dict.get("ocr_element_count") or 0) > 0)
                    )
                    # Allow a single back-to-back retry ONLY when upgrading include_ocr
                    # from False -> True actually yields a different snapshot state.
                    upgraded_ocr_changed = (
                        last_snapshot_include_ocr is False
                        and snap_inc_ocr is True
                        and last_snapshot_state_sig is not None
                        and snap_state_sig != last_snapshot_state_sig
                    )
                    if consecutive_snapshots >= 1 and (
                        last_snapshot_key == target_key
                        or (
                            (
                                last_snapshot_state_sig == snap_state_sig
                                or last_snapshot_app == snap_app
                            )
                            and not upgraded_ocr_changed
                        )
                    ):
                        consecutive_snapshots += 1
                    else:
                        consecutive_snapshots = 1
                    last_snapshot_key = target_key
                    last_snapshot_app = snap_app
                    last_snapshot_include_ocr = snap_inc_ocr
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

                    if pending_ui_action is not None:
                        act_name, act_target, pre_sig, act_was_noop = pending_ui_action
                        pending_ui_action = None
                        if snap_state_sig == pre_sig:
                            cycle_key = (act_name, act_target, snap_state_sig)
                            unchanged_action_cycle_counts[cycle_key] = (
                                unchanged_action_cycle_counts.get(cycle_key, 0) + 1
                            )
                            consecutive_unchanged_cycles += 1
                            cycle_count = unchanged_action_cycle_counts[cycle_key]
                            if not act_was_noop:
                                noop_target_counts[(act_name, act_target)] = (
                                    noop_target_counts.get((act_name, act_target), 0) + 1
                                )
                            result_dict = dict(result_dict)
                            result_dict["ui_state_unchanged_after_action"] = True
                            result_dict["escalation_required"] = "locate_visual_target"
                            result_dict["hint"] = (
                                f"UI state is unchanged after {act_name}({act_target}). "
                                f"Do NOT repeat {act_name}({act_target})—escalate immediately to "
                                "locate_visual_target(target_description, action='click') or "
                                "try a different grounded control."
                            )
                            last_noop_hint = (
                                f"{act_name}({act_target}) followed by unchanged ui_snapshot"
                            )
                            if (
                                cycle_count >= self._max_consecutive_noops
                                or consecutive_unchanged_cycles > self._max_consecutive_noops
                            ):
                                unchanged_cycle_abort = True
                            elif not act_was_noop:
                                unchanged_cycle_noop = True
                        else:
                            consecutive_unchanged_cycles = 0

                    last_snapshot_state_sig = snap_state_sig
                elif not soft_blocked_snapshot:
                    consecutive_snapshots = 0
                    last_snapshot_key = None
                    last_snapshot_app = None
                    last_snapshot_include_ocr = None

                # Track consecutive identical no-progress ui_snapshot spins
                if call.name == "ui_snapshot" and not soft_blocked_snapshot:
                    snap_progress_sig = (
                        snapshot_progress_signature(call_args, result_dict)
                        if not is_error
                        else None
                    )
                    if (
                        snap_progress_sig is not None
                        and snap_progress_sig == last_snapshot_progress_sig
                    ):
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
                    elif snap_progress_sig is not None:
                        last_snapshot_progress_sig = snap_progress_sig
                        consecutive_identical_snapshots = 1
                        soft_blocked_snapshot_warned = False
                    else:
                        last_snapshot_progress_sig = None
                        consecutive_identical_snapshots = 0
                        soft_blocked_snapshot_warned = False
                elif is_mutating or call.name == "locate_visual_target":
                    last_snapshot_progress_sig = None
                    consecutive_identical_snapshots = 0
                    soft_blocked_snapshot_warned = False

                transport_failed = bool(
                    is_error
                    or result_dict.get("ok") is False
                    or result_dict.get("success") is False
                )
                tool_failed = transport_failed or (
                    call.name == "locate_visual_target" and result_dict.get("found") is False
                )

                # Recoverable adapter_unavailable handling: only abort if the exact same
                # unavailable adapter is retried twice or zero alternatives exist.
                unavail_reason = _detect_adapter_unavailable_dict(result_dict)
                if unavail_reason is not None:
                    adapter_name = str(
                        result_dict.get("adapter") or call_args.get("adapter") or "unknown"
                    ).strip()
                    adapter_key = adapter_name.lower()
                    raw_avail = result_dict.get("available_adapters")
                    available_adapters = (
                        [
                            str(a).strip()
                            for a in raw_avail
                            if str(a).strip() and str(a).strip().lower() != adapter_key
                        ]
                        if isinstance(raw_avail, list)
                        else []
                    )
                    has_alternatives = bool(available_adapters)
                    result_dict = dict(result_dict)
                    result_dict["ok"] = False
                    result_dict["recoverable"] = has_alternatives
                    result_dict["error"] = "adapter_unavailable"
                    result_dict["available_adapters"] = available_adapters
                    unavailable_adapter_attempts[adapter_key] = (
                        unavailable_adapter_attempts.get(adapter_key, 0) + 1
                    )
                    if unavailable_adapter_attempts[adapter_key] >= 2 or not has_alternatives:
                        abort_summary = (
                            f"Stopped because adapter '{adapter_name}' is unavailable during "
                            f"{call.name}: {unavail_reason}"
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
                            abort_reason="adapter_unavailable",
                            error=unavail_reason,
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

                # Transport-level stall detection keyed by (tool_name, normalized_args_hash)
                # plus a rolling failure window (>=5 transport failures in last 6 calls across
                # ANY tools), allowing valid argument pivots while catching A->B->A->B loops.
                args_hash = hashlib.sha256(
                    json.dumps(
                        call_args, sort_keys=True, separators=(",", ":"), default=str
                    ).encode("utf-8")
                ).hexdigest()[:16]
                call_ident_key = (call.name.strip().lower(), args_hash)
                rolling_transport_failures.append(transport_failed)
                if transport_failed:
                    ident_count = identical_transport_failures.get(call_ident_key, 0) + 1
                    identical_transport_failures[call_ident_key] = ident_count
                    rolling_tripped = (
                        len(rolling_transport_failures) >= 5
                        and sum(rolling_transport_failures) >= 5
                    )
                    if ident_count >= 3 or rolling_tripped:
                        last_err = str(
                            result_dict.get("error")
                            or result_dict.get("message")
                            or result_dict.get("status")
                            or "tool error"
                        ).strip()
                        abort_summary = (
                            f"Stopped after tool failures tripped the circuit breaker on "
                            f"'{call.name}' ({sum(rolling_transport_failures)}/"
                            f"{len(rolling_transport_failures)} recent calls failed). "
                            f"Last error: {last_err}"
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
                            abort_reason="consecutive_tool_failure_stall",
                            error=last_err,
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
                    identical_transport_failures.pop(call_ident_key, None)
                is_repeated_unchanged_action = (
                    last_snapshot_state_sig is not None
                    and unchanged_action_cycle_counts.get(
                        (call.name, target_key, last_snapshot_state_sig), 0
                    )
                    > 0
                )
                repeated_unchanged_without_change = (
                    is_repeated_unchanged_action and result_dict.get("view_changed") is not True
                )
                step_is_noop = (
                    rejection is not None
                    or tool_failed
                    or repeated_snapshot_noop
                    or unchanged_cycle_noop
                    or unchanged_cycle_abort
                    or repeated_unchanged_without_change
                    or (is_mutating and _is_noop_result(call.name, call_args, result_dict))
                )

                # Record UI-mutating actions so the next ui_snapshot can detect unchanged cycles.
                # Note: if locate_visual_target(action='click') already verified a view change,
                # sparse OCR snapshots may still list identical static text labels, so do not
                # flag a follow-up ui_snapshot as an unchanged-action loop.
                is_ui_state_mutating = (
                    call.name in _UI_STATE_MUTATING_TOOLS
                    and not (
                        call.name == "gui_action"
                        and str(call_args.get("action") or "").strip().lower() == "wait"
                    )
                ) or (
                    call.name == "locate_visual_target"
                    and str(call_args.get("action") or "locate").strip().lower() != "locate"
                    and not (
                        result_dict.get("view_changed") is True
                        and result_dict.get("goal_verified") is True
                    )
                )
                if (
                    is_ui_state_mutating
                    and rejection is None
                    and last_snapshot_state_sig is not None
                ):
                    pending_ui_action = (
                        call.name,
                        target_key,
                        last_snapshot_state_sig,
                        step_is_noop,
                    )
                elif (
                    call.name
                    in {"open_url", "open_or_focus_app", "manage_window", "locate_visual_target"}
                    and not step_is_noop
                ):
                    pending_ui_action = None
                    consecutive_unchanged_cycles = 0

                # Run shared HookPipeline after_tool_call stage on EVERY executed tool call
                # (verification honesty, stale_ref/visual escalation hints, interrupt stop,
                # audit/trajectory hooks).
                post_ctx = await self.hook_pipeline.run_after_tool_call(
                    HookContext(
                        stage="after_tool_call",
                        run_id=tid,
                        user_text=goal_text,
                        tool_name=call.name,
                        arguments=call_args,
                        tool_definition=tool_def_for_hook,
                        is_mcp=is_mcp,
                        raw_result=result_dict,
                        is_error=is_error,
                        compact_context=compact_context,
                    )
                )
                if post_ctx.result_mutated and isinstance(post_ctx.raw_result, dict):
                    result_dict = post_ctx.raw_result
                if post_ctx.abort:
                    abort_reason = post_ctx.abort_reason or "user_interrupted"
                    abort_summary = f"Stopped immediately due to {abort_reason} during {call.name}."
                    res = TaskRunResult(
                        ok=False,
                        task_id=tid,
                        status="failed",
                        goal_verified=False,
                        verification_scope=last_verification_scope,
                        summary=abort_summary,
                        steps_taken=running.steps_taken,
                        used_tiers=list(running.used_tiers),
                        abort_reason=abort_reason,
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

                if step_is_noop:
                    consecutive_noops += 1
                    if not unchanged_cycle_noop and not unchanged_cycle_abort:
                        noop_target_counts[(call.name, target_key)] = (
                            noop_target_counts.get((call.name, target_key), 0) + 1
                        )
                    if (
                        call.name == "open_or_focus_app"
                        and tool_failed
                        and "hint" not in result_dict
                    ):
                        result_dict = dict(result_dict)
                        result_dict["hint"] = (
                            "Target app could not be opened or is not installed. Do NOT retry "
                            "open_or_focus_app or call ui_snapshot/system_control; only fall "
                            "back to open_url if the target is a web service with a URL, "
                            "otherwise stop now and report honestly."
                        )
                    last_noop_hint = str(
                        result_dict.get("error")
                        or result_dict.get("abort_reason")
                        or (
                            last_noop_hint
                            if (unchanged_cycle_noop or unchanged_cycle_abort)
                            else None
                        )
                        or result_dict.get("hint")
                        or f"{call.name}({target_key}) produced no observed change"
                    )

                    # Hard anti-loop break after >= max_consecutive_noops
                    # (skip once on Turn 3 soft-block so the model gets the blocked warning;
                    # Turn 4 then trips Guard 2 / hard-abort if ignored).
                    if not soft_blocked_snapshot and (
                        unchanged_cycle_abort
                        or (
                            consecutive_noops >= self._max_consecutive_noops
                            and (
                                noop_target_counts.get((call.name, target_key), 0)
                                >= self._max_consecutive_noops
                                or consecutive_noops > self._max_consecutive_noops
                            )
                        )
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
                    # Read-only ui_snapshot (and repeated actions on an unchanged snapshot)
                    # MUST NOT reset consecutive_noops, preventing ui_act <-> ui_snapshot loops.
                    if call.name != "ui_snapshot" and not is_repeated_unchanged_action:
                        consecutive_noops = 0
                        if is_mutating or call.name == "locate_visual_target":
                            for k in [key for key in noop_target_counts if key[0] == "ui_snapshot"]:
                                noop_target_counts.pop(k, None)
                            for k in [
                                key for key in readonly_failure_counts if key[0] == "ui_snapshot"
                            ]:
                                readonly_failure_counts.pop(k, None)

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

                serialized_result = (
                    _compact_tool_result_for_context(
                        result_dict,
                        tool_name=call.name,
                        is_error=is_error,
                    )
                    if compact_context
                    else result_dict
                )
                tool_content = (
                    json.dumps(serialized_result, separators=(",", ":"), default=str)
                    if compact_context
                    else json.dumps(serialized_result, default=str)
                )
                messages.append(
                    Message(
                        role="tool",
                        content=tool_content,
                        tool_call_id=call.id,
                        tool_name=call.name,
                        is_error=is_error,
                    )
                )

                # Unified snapshot superseding via HookPipeline on_compaction stage
                if call.name == "ui_snapshot" and not is_error and result_dict.get("ok") is True:
                    await self.hook_pipeline.run_on_compaction(
                        HookContext(
                            stage="on_compaction",
                            run_id=tid,
                            messages=messages,
                            compact_context=compact_context,
                            metadata={} if compact_context else {"min_snapshot_chars": 0},
                        )
                    )

                if running.cancel_event.is_set():
                    return await self._finish_cancelled(running)

            if compact_context:
                _compact_history_for_small_context(messages)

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
        available_tools: Sequence[str] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if is_mcp and self._mcp_host is not None:
            res = await self._mcp_host.call_tool(tool_name, arguments)
            return res, not bool(res.get("ok"))

        if tool_name not in _PLANNER_REGISTRY_ALLOWLIST_SET:
            hint = "Use only declared tools from your tool list."
            if available_tools:
                hint = f"Use one of the available tools: {', '.join(available_tools)}."
            return (
                {
                    "ok": False,
                    "error": f"Tool '{tool_name}' is not allowed in TaskPlanner.",
                    "hint": hint,
                    "goal_verified": False,
                    "verification_scope": "dispatch_only",
                },
                True,
            )

        try:

            def _confirm_with_policy(defn: ToolDefinition, args: dict[str, Any]) -> bool:
                if self._confirm_callback is not None:
                    return bool(self._confirm_callback(defn, args))
                decision = self.policy_engine.evaluate(
                    defn,
                    args,
                    interaction_mode=self.interaction_mode,
                    permission_mode=self.permission_mode,
                    workspace_root=self.workspace_root,
                )
                if not decision.allowed:
                    return False
                if not decision.requires_approval:
                    return True
                # In TaskPlanner, non-destructive approval mirrors legacy behavior when
                # permission_mode is auto_safe or full_access; otherwise fail closed.
                return False

            raw = await self._registry.execute(
                tool_name,
                arguments,
                confirm=_confirm_with_policy,
                permission_mode=self.permission_mode,
                interaction_mode=self.interaction_mode,
                workspace_root=self.workspace_root,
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
