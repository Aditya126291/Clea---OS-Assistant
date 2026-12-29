"""MCP-compatible tool registry with risk-level permissions and audit logging."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from clea.core.policy import (
    InteractionMode,
    RuntimePermissionMode,
    RuntimePolicyEngine,
    ToolEffect,
    ToolPolicyMetadata,
    derive_default_policy,
    is_path_within_workspace,
)
from clea.paths import default_data_dir


class RiskLevel(StrEnum):
    """Risk classification for registered tools."""

    READ_ONLY = "read_only"
    REVERSIBLE = "reversible"
    DESTRUCTIVE = "destructive"


def requires_approval(level: RiskLevel) -> bool:
    """Policy: read_only runs automatically; reversible and destructive need approval."""
    return level is not RiskLevel.READ_ONLY


class ToolDefinition(BaseModel):
    """MCP-compatible metadata and JSON Schema for a tool."""

    name: str
    description: str
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "additionalProperties": False}
    )
    risk_level: RiskLevel = RiskLevel.READ_ONLY
    auto_approve: bool = False
    policy: ToolPolicyMetadata | None = None

    def effective_policy(self) -> ToolPolicyMetadata:
        """Return explicit ``policy`` or derive a safe fallback from ``risk_level``."""
        if self.policy is not None:
            return self.policy
        return derive_default_policy(self.name, self.risk_level)

    def to_mcp_tool(self) -> dict[str, Any]:
        """Return an MCP-compatible tool descriptor."""
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


class ToolNotFoundError(KeyError):
    """Raised when attempting to execute an unregistered tool."""


class PermissionDeniedError(PermissionError):
    """Raised when a destructive tool is invoked without confirmation approval."""


ToolHandler = Callable[..., Awaitable[Any] | Any]
ConfirmationCallback = Callable[[ToolDefinition, dict[str, Any]], Awaitable[bool] | bool]


@dataclass(slots=True)
class RegisteredTool:
    """Internal pairing of a tool definition and its callable handler."""

    definition: ToolDefinition
    handler: ToolHandler


_SENSITIVE_INPUT_TOOLS: frozenset[str] = frozenset(
    {
        "gui_action",
        "ui_act",
        "ui_batch",
        "execute_ui_plan",
        "write_clipboard",
        "set_clipboard",
        "browser_act",
    }
)
_SENSITIVE_INPUT_KEYS: frozenset[str] = frozenset({"text", "value", "content", "clipboard_text"})
_SECRET_KEY_EXACT: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "auth_token",
        "refresh_token",
        "session_token",
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "private_key",
        "client_secret",
    }
)
_SECRET_KEY_SUFFIXES: tuple[str, ...] = (
    "_password",
    "_passwd",
    "_secret",
    "_token",
    "_api_key",
    "_apikey",
    "_private_key",
    "_credential",
)
_SECRET_VALUE_RE = re.compile(
    r"(?i)("
    r"authorization\s*[:=]\s*(?:bearer|basic|token)\s+\S+"
    r"|bearer\s+[a-z0-9._\-+/=]+"
    r"|(?:api[_-]?key|token|secret|password|passwd|authorization)\s*[:=]\s*\S+"
    r"|\bsk-[a-z0-9_\-]{20,}\b"
    r"|\baiza[0-9a-z_\-]{35,}\b"
    r"|-----BEGIN [A-Z ]+PRIVATE KEY-----"
    r")"
)


def _is_secret_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    return normalized in _SECRET_KEY_EXACT or normalized.endswith(_SECRET_KEY_SUFFIXES)


def _sanitize_audit_string(value: str) -> str:
    return _SECRET_VALUE_RE.sub("[REDACTED]", value)


def _sanitize_audit_value(value: Any, *, redact_input_keys: bool = False) -> Any:
    if isinstance(value, str):
        return _sanitize_audit_string(value)
    if isinstance(value, dict):
        sanitized: dict[Any, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            key_norm = key_str.strip().lower().replace("-", "_")
            if _is_secret_key(key_str) or (
                redact_input_keys and key_norm in _SENSITIVE_INPUT_KEYS and v is not None
            ):
                sanitized[k] = "[REDACTED]"
            else:
                sanitized[k] = _sanitize_audit_value(v, redact_input_keys=redact_input_keys)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_audit_value(item, redact_input_keys=redact_input_keys) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_audit_value(item, redact_input_keys=redact_input_keys) for item in value]
    return value


def _sanitize_audit_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    redact_inputs = tool_name.strip().lower() in _SENSITIVE_INPUT_TOOLS
    result = _sanitize_audit_value(arguments, redact_input_keys=redact_inputs)
    return result if isinstance(result, dict) else {}


class AuditLogger:
    """Appends structured JSONL audit records for every tool invocation."""

    def __init__(self, log_path: Path | None = None) -> None:
        self._explicit_log_path = log_path is not None
        self.log_path = (log_path or (default_data_dir() / "logs" / "audit.jsonl")).resolve()
        self._lock = threading.Lock()
        self._dir_ensured = False

    def _append_entry(self, entry: dict[str, Any]) -> None:
        line = json.dumps(entry, default=str) + "\n"
        with self._lock:
            if not self._dir_ensured:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                self._dir_ensured = True
            for attempt in range(5):
                try:
                    with self.log_path.open("a", encoding="utf-8") as handle:
                        handle.write(line)
                    return
                except FileNotFoundError:
                    self.log_path.parent.mkdir(parents=True, exist_ok=True)
                    self._dir_ensured = True
                    with self.log_path.open("a", encoding="utf-8") as handle:
                        handle.write(line)
                    return
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.01 * (2**attempt))

    def record(
        self,
        *,
        tool_name: str,
        risk_level: RiskLevel,
        arguments: dict[str, Any],
        allowed: bool,
        outcome: str,
        error: str | None = None,
    ) -> None:
        """Write one sanitized audit log line to disk."""
        sanitized_args = _sanitize_audit_arguments(tool_name, arguments)
        sanitized_error = _sanitize_audit_string(error) if error is not None else None
        self._append_entry(
            {
                "timestamp": datetime.now(UTC).isoformat(),
                "tool": tool_name,
                "risk_level": risk_level.value,
                "arguments": sanitized_args,
                "allowed": allowed,
                "outcome": outcome,
                "error": sanitized_error,
            }
        )

    def record_event(
        self,
        *,
        action: str,
        details: dict[str, Any],
    ) -> None:
        """Write an administrative event to audit.jsonl without logging conversation text."""
        sanitized_details = _sanitize_audit_value(details, redact_input_keys=False)
        self._append_entry(
            {
                "timestamp": datetime.now(UTC).isoformat(),
                "action": action,
                "details": sanitized_details if isinstance(sanitized_details, dict) else {},
            }
        )


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _effect_to_risk_level(effect: ToolEffect) -> RiskLevel:
    if effect == "destructive":
        return RiskLevel.DESTRUCTIVE
    if effect == "read_only":
        return RiskLevel.READ_ONLY
    return RiskLevel.REVERSIBLE


class ToolRegistry:
    """Central registry that validates, authorizes, audits, and executes tools."""

    def __init__(
        self,
        audit_logger: AuditLogger | None = None,
        policy_engine: RuntimePolicyEngine | None = None,
    ) -> None:
        self._tools: dict[str, RegisteredTool] = {}
        self._has_explicit_audit_logger = audit_logger is not None
        self._audit = audit_logger or AuditLogger()
        self._policy_engine = policy_engine or RuntimePolicyEngine(
            default_permission_mode=RuntimePermissionMode.SUPERVISED,
        )

    def bind_default_audit_log_path(self, log_path: Path) -> bool:
        """Bind default audit.jsonl path when no explicit AuditLogger was provided."""
        if self._has_explicit_audit_logger or self._audit._explicit_log_path:
            return False
        with self._audit._lock:
            self._audit.log_path = log_path.resolve()
            self._audit._dir_ensured = False
        return True

    def register(
        self,
        *,
        name: str,
        description: str,
        input_schema: dict[str, Any] | None = None,
        risk_level: RiskLevel = RiskLevel.READ_ONLY,
        auto_approve: bool = False,
        policy: ToolPolicyMetadata | None = None,
        handler: ToolHandler,
    ) -> ToolDefinition:
        """Register a tool by name with its JSON schema, risk level, and handler."""
        if name in self._tools:
            raise ValueError(f"Tool '{name}' is already registered.")
        definition = ToolDefinition(
            name=name,
            description=description,
            input_schema=input_schema
            or {"type": "object", "properties": {}, "additionalProperties": False},
            risk_level=risk_level,
            auto_approve=auto_approve,
            policy=policy,
        )
        self._tools[name] = RegisteredTool(definition=definition, handler=handler)
        return definition

    def get(self, name: str) -> ToolDefinition:
        """Return the ToolDefinition for a registered tool."""
        if name not in self._tools:
            raise ToolNotFoundError(f"Unknown tool: {name}")
        return self._tools[name].definition

    def list_definitions(self) -> list[ToolDefinition]:
        """Return all registered tool definitions."""
        return [item.definition for item in self._tools.values()]

    def list_mcp_schemas(self) -> list[dict[str, Any]]:
        """Return MCP-compatible tool descriptors for all registered tools."""
        return [item.definition.to_mcp_tool() for item in self._tools.values()]

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        confirm: ConfirmationCallback | None = None,
        permission_mode: RuntimePermissionMode | str | None = None,
        interaction_mode: InteractionMode | str | None = None,
        workspace_root: Path | None = None,
        destructive_confirmed: bool = False,
    ) -> Any:
        """Execute a registered tool after enforcing RuntimePolicyEngine checks."""
        if name not in self._tools:
            raise ToolNotFoundError(f"Unknown tool: {name}")

        tool = self._tools[name]
        args = arguments or {}

        decision = self._policy_engine.evaluate(
            tool.definition,
            args,
            interaction_mode=interaction_mode,
            permission_mode=permission_mode,
            workspace_root=workspace_root,
            destructive_confirmed=destructive_confirmed,
        )
        effective_effect = decision.effective_effect
        effective_risk = _effect_to_risk_level(effective_effect)
        effective_pmode = (
            RuntimePermissionMode(permission_mode)
            if permission_mode is not None
            else self._policy_engine.default_permission_mode
        )

        if not decision.allowed:
            msg = decision.reason or f"Policy denied execution of tool '{name}'."
            self._audit.record(
                tool_name=name,
                risk_level=effective_risk,
                arguments=args,
                allowed=False,
                outcome="denied",
                error=msg,
            )
            raise PermissionDeniedError(msg)

        is_window_close = (
            effective_effect == "os_mutate"
            and tool.definition.name == "manage_window"
            and str(args.get("action") or "").strip().lower() == "close"
        )
        static_requires_confirm = (
            requires_approval(tool.definition.risk_level) and not tool.definition.auto_approve
        )

        if effective_effect == "destructive":
            needs_confirm = decision.requires_approval
        elif effective_effect == "read_only":
            needs_confirm = False
        elif is_window_close and effective_pmode is not RuntimePermissionMode.FULL_ACCESS:
            needs_confirm = True
        elif permission_mode is None:
            if workspace_root is not None and effective_effect == "workspace_write":
                needs_confirm = decision.inside_workspace is not True
            elif workspace_root is not None and effective_effect == "command_exec":
                raw_cwd = args.get("cwd")
                cwd_contained = (
                    isinstance(raw_cwd, str)
                    and bool(raw_cwd.strip())
                    and is_path_within_workspace(raw_cwd, workspace_root)
                )
                needs_confirm = not cwd_contained
            else:
                needs_confirm = static_requires_confirm
        else:
            needs_confirm = decision.requires_approval
            if effective_pmode is RuntimePermissionMode.AUTO_SAFE:
                if (
                    workspace_root is not None
                    and effective_effect == "workspace_write"
                    and decision.inside_workspace is True
                ):
                    # Active workspace edits are auto-allowed inside the bound workspace.
                    needs_confirm = False
                elif (
                    workspace_root is not None
                    and effective_effect == "workspace_write"
                    and decision.inside_workspace is False
                ):
                    needs_confirm = True
                elif workspace_root is not None and effective_effect == "command_exec":
                    raw_cwd = args.get("cwd")
                    cwd_contained = (
                        isinstance(raw_cwd, str)
                        and bool(raw_cwd.strip())
                        and is_path_within_workspace(raw_cwd, workspace_root)
                    )
                    if not cwd_contained:
                        needs_confirm = True
                elif static_requires_confirm:
                    # Honor explicit auto_approve=False on reversible/mutating tools.
                    needs_confirm = True

        if needs_confirm:
            approved = False
            confirm_def = (
                tool.definition
                if tool.definition.risk_level is effective_risk
                else tool.definition.model_copy(update={"risk_level": effective_risk})
            )
            if confirm is not None:
                approved = bool(await _maybe_await(confirm(confirm_def, args)))
            if not approved:
                msg = (
                    f"Permission denied for {effective_risk.value} tool '{name}' "
                    f"(effect={effective_effect})."
                )
                self._audit.record(
                    tool_name=name,
                    risk_level=effective_risk,
                    arguments=args,
                    allowed=False,
                    outcome="denied",
                    error=msg,
                )
                raise PermissionDeniedError(msg)

        try:
            if inspect.iscoroutinefunction(tool.handler):
                result = await tool.handler(**args)
            else:
                raw_result = await asyncio.to_thread(tool.handler, **args)
                result = await raw_result if inspect.isawaitable(raw_result) else raw_result
        except Exception as exc:
            self._audit.record(
                tool_name=name,
                risk_level=effective_risk,
                arguments=args,
                allowed=True,
                outcome="error",
                error=str(exc),
            )
            raise

        self._audit.record(
            tool_name=name,
            risk_level=effective_risk,
            arguments=args,
            allowed=True,
            outcome="ok",
        )
        return result
