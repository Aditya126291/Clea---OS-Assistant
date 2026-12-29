"""Declarative tool policy metadata, permission modes, and workspace containment checks.

Provides a single source of truth for:
- ``ToolPolicyMetadata`` attached to ``ToolDefinition`` records in ``ToolRegistry``.
- 2-tier ``InteractionMode`` (``plan`` | ``execute``).
- 4-tier ``RuntimePermissionMode`` (``supervised`` | ``auto_workspace_edits`` |
  ``auto_safe`` | ``full_access``).
- ``RuntimePolicyEngine`` enforcing mode gates, canonical workspace containment,
  and protected secret/runtime-state path guards.
"""

from __future__ import annotations

import os
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict

from clea.core.protocol import VerificationScope
from clea.paths import default_data_dir

if TYPE_CHECKING:
    from clea.tools.registry import RiskLevel, ToolDefinition

ToolCategory = Literal[
    "os",
    "browser",
    "uia",
    "vision",
    "file",
    "git",
    "clipboard",
    "memory",
    "timer",
    "mcp",
]

ToolEffect = Literal["read_only", "workspace_write", "command_exec", "os_mutate", "destructive"]


class InteractionMode(StrEnum):
    """2-tier agent interaction mode controlling whether mutations execute."""

    PLAN = "plan"
    EXECUTE = "execute"


class RuntimePermissionMode(StrEnum):
    """4-tier runtime permission mode governing tool approval requirements."""

    SUPERVISED = "supervised"
    AUTO_WORKSPACE_EDITS = "auto_workspace_edits"
    AUTO_SAFE = "auto_safe"
    FULL_ACCESS = "full_access"


class ToolPolicyMetadata(BaseModel):
    """Declarative execution, safety, and compaction metadata for a tool."""

    model_config = ConfigDict(frozen=True)

    category: ToolCategory = "os"
    capability_group: str = "core"
    effect: ToolEffect = "read_only"
    parallel_safe: bool = False
    requires_state_diff: bool = False
    requires_focus_guard: bool = False
    allows_raw_coords: bool = False
    expected_verification_scope: VerificationScope = "dispatch_only"
    compact_description: str | None = None
    dynamic_effect_fn: str | None = None


class PolicyDecision(BaseModel):
    """Structured authorization verdict produced by ``RuntimePolicyEngine``."""

    allowed: bool
    requires_approval: bool
    reason: str
    effective_effect: ToolEffect
    blocked_by_plan_mode: bool = False
    proposed_plan_entry: dict[str, Any] | None = None
    hard_blocked: bool = False
    inside_workspace: bool | None = None


DynamicEffectFn = Callable[[dict[str, Any]], ToolEffect]

_READ_ONLY_WINDOW_ACTIONS: frozenset[str] = frozenset({"list", "inspect_layout", "layout"})
_READ_ONLY_FILE_ACTIONS: frozenset[str] = frozenset({"read", "info", "list"})
_PROTECTED_ENV_TEMPLATE_NAMES: frozenset[str] = frozenset(
    {".env.example", ".env.sample", ".env.template", ".env.dist"}
)
_PRIVATE_KEY_FILENAMES: frozenset[str] = frozenset({"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"})
_PRIVATE_KEY_EXTENSIONS: frozenset[str] = frozenset({".pem", ".key", ".p12", ".pfx", ".ppk"})
_PROTECTED_READ_TOOLS: frozenset[str] = frozenset({"read_file", "read_document", "list_directory"})
_POSIX_SYSTEM_ROOTS: tuple[str, ...] = (
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/boot",
    "/sys",
    "/proc",
    "/System",
    "/Library",
)
_WINDOWS_SYSTEM_ENV_KEYS: tuple[str, ...] = (
    "WINDIR",
    "SystemRoot",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramData",
)
_WINDOWS_SYSTEM_STATIC_ROOTS: tuple[str, ...] = (
    r"C:\Windows",
    r"C:\Program Files",
    r"C:\Program Files (x86)",
    r"C:\ProgramData",
    r"C:\System Volume Information",
)
_PROTECTED_FILENAMES: frozenset[str] = frozenset(
    {
        "session_token",
        "extension_bridge.token",
        "memory.db",
        "memory.db-wal",
        "memory.db-shm",
        "harness.db",
        "harness.db-wal",
        "harness.db-shm",
        "daemon.lock",
        "voice.lock",
    }
)
_PATH_ARGUMENT_KEYS: tuple[str, ...] = (
    "source",
    "destination",
    "dest",
    "target_path",
    "path",
    "file_path",
    "output_path",
    "repo_path",
    "directory",
    "cwd",
)


def _effect_manage_window(arguments: dict[str, Any]) -> ToolEffect:
    action = str(arguments.get("action") or "").strip().lower()
    if action in _READ_ONLY_WINDOW_ACTIONS:
        return "read_only"
    return "os_mutate"


def _effect_system_control(arguments: dict[str, Any]) -> ToolEffect:
    action = str(arguments.get("action") or "").strip().lower()
    if action == "get":
        return "read_only"
    return "os_mutate"


def _effect_system_diagnostics(arguments: dict[str, Any]) -> ToolEffect:
    if bool(arguments.get("kill_port_process")):
        return "destructive"
    return "read_only"


def _effect_manage_file(arguments: dict[str, Any]) -> ToolEffect:
    action = str(arguments.get("action") or "").strip().lower()
    if action in _READ_ONLY_FILE_ACTIONS:
        return "read_only"
    if action == "delete_permanent":
        return "destructive"
    return "workspace_write"


def _effect_locate_visual_target(arguments: dict[str, Any]) -> ToolEffect:
    action = str(arguments.get("action") or "locate").strip().lower()
    if action == "locate":
        return "read_only"
    return "os_mutate"


def _effect_gui_action(arguments: dict[str, Any]) -> ToolEffect:
    action = str(arguments.get("action") or "").strip().lower()
    if action == "wait":
        return "read_only"
    return "os_mutate"


def _effect_transform_clipboard(arguments: dict[str, Any]) -> ToolEffect:
    if arguments.get("update_clipboard") is False:
        return "read_only"
    return "os_mutate"


def _effect_manage_memory(arguments: dict[str, Any]) -> ToolEffect:
    action = str(arguments.get("action") or "").strip().lower()
    if action == "delete":
        return "destructive"
    return "os_mutate"


_DYNAMIC_EFFECT_RESOLVERS: dict[str, DynamicEffectFn] = {
    "manage_window": _effect_manage_window,
    "system_control": _effect_system_control,
    "system_diagnostics": _effect_system_diagnostics,
    "manage_file": _effect_manage_file,
    "locate_visual_target": _effect_locate_visual_target,
    "gui_action": _effect_gui_action,
    "transform_clipboard": _effect_transform_clipboard,
    "manage_memory": _effect_manage_memory,
}


def derive_default_policy(tool_name: str, risk_level: RiskLevel) -> ToolPolicyMetadata:
    """Derive safe fallback ``ToolPolicyMetadata`` from legacy ``risk_level``."""
    norm = (tool_name or "").strip().lower()
    category: ToolCategory = "mcp" if "__" in norm else "os"
    if risk_level.value == "destructive":
        effect: ToolEffect = "destructive"
    elif risk_level.value == "reversible":
        effect = "os_mutate"
    else:
        effect = "read_only"
    return ToolPolicyMetadata(
        category=category,
        capability_group="mcp" if category == "mcp" else "core",
        effect=effect,
        parallel_safe=(effect == "read_only" and category == "mcp"),
        dynamic_effect_fn=(norm if norm in _DYNAMIC_EFFECT_RESOLVERS else None),
    )


def resolve_canonical_path(raw_path: str | Path, *, workspace_root: Path | None = None) -> Path:
    """Expand env/user tokens and return canonical resolved path."""
    if isinstance(raw_path, Path):
        candidate = raw_path.expanduser()
    else:
        expanded = os.path.expandvars(str(raw_path).strip())
        candidate = Path(expanded).expanduser()
    if not candidate.is_absolute() and workspace_root is not None:
        candidate = workspace_root / candidate
    return candidate.resolve()


def resolve_user_desktop_dir() -> Path:
    """Resolve the active user's Desktop directory cleanly across Windows/OneDrive/POSIX."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                raw_desktop, _ = winreg.QueryValueEx(key, "Desktop")
                if isinstance(raw_desktop, str) and raw_desktop.strip():
                    expanded = os.path.expandvars(raw_desktop.strip())
                    if "%USERPROFILE%" not in expanded.upper():
                        candidate = Path(expanded).expanduser()
                        if candidate.exists() or candidate.parent.exists():
                            return candidate.resolve()
        except OSError:
            pass

        for env_key in ("OneDriveConsumer", "OneDriveCommercial", "OneDrive"):
            od_root = os.environ.get(env_key, "").strip()
            if od_root:
                od_desktop = Path(od_root).expanduser() / "Desktop"
                if od_desktop.is_dir():
                    return od_desktop.resolve()

    home_od_desktop = Path.home() / "OneDrive" / "Desktop"
    if home_od_desktop.is_dir():
        return home_od_desktop.resolve()
    return (Path.home() / "Desktop").resolve()


def _expand_desktop_shorthand(raw_path: str | Path) -> str | Path:
    """Expand friendly ``Desktop/...`` shorthand to the resolved user Desktop directory."""
    if isinstance(raw_path, Path):
        return raw_path
    stripped = raw_path.strip()
    low = stripped.lower()
    if low == "desktop":
        return resolve_user_desktop_dir()
    if low.startswith("desktop/") or low.startswith("desktop\\"):
        return resolve_user_desktop_dir() / stripped[len("desktop/") :]
    return raw_path


def is_secret_key_path(path: str | Path, *, workspace_root: Path | None = None) -> bool:
    """Return True if *path* targets a private cryptographic key file.

    Explicitly allows public keys (``*.pub``) and ``~/.ssh/config`` for read-only inspection.
    """
    resolved = resolve_canonical_path(path, workspace_root=workspace_root)
    name_low = resolved.name.lower()

    if name_low.endswith(".pub"):
        return False
    if name_low == "config" and ".ssh" in {part.lower() for part in resolved.parts}:
        return False

    if name_low in _PRIVATE_KEY_FILENAMES:
        return True
    if resolved.suffix.lower() in _PRIVATE_KEY_EXTENSIONS:
        return True
    return False


def _is_relative_case_insensitive(target: Path, root: Path) -> bool:
    try:
        if target.is_relative_to(root):
            return True
    except ValueError:
        pass
    target_str = os.path.normcase(str(target)).rstrip("\\/")
    root_str = os.path.normcase(str(root)).rstrip("\\/")
    if not root_str:
        return False
    sep = os.sep
    return target_str == root_str or target_str.startswith(root_str + sep)


def is_system_protected_path(path: str | Path, *, workspace_root: Path | None = None) -> bool:
    """Return True if *path* targets an OS system directory or drive root directly."""
    raw_str = str(path).strip()
    if os.name == "nt" and raw_str.startswith("/") and not raw_str.startswith("//"):
        posix_norm = raw_str.replace("\\", "/").rstrip("/")
        if posix_norm == "":
            return True
        for root in _POSIX_SYSTEM_ROOTS:
            root_low = root.lower()
            pos_low = posix_norm.lower()
            if pos_low == root_low or pos_low.startswith(root_low + "/"):
                return True

    resolved = resolve_canonical_path(path, workspace_root=workspace_root)

    # Block bare drive roots like C:\ or /.
    if resolved.parent == resolved:
        return True

    win_roots: list[str] = list(_WINDOWS_SYSTEM_STATIC_ROOTS)
    for env_key in _WINDOWS_SYSTEM_ENV_KEYS:
        val = os.environ.get(env_key, "").strip()
        if val:
            win_roots.append(val)

    for root_str in win_roots:
        if os.name == "nt":
            root_path = Path(os.path.expandvars(root_str)).resolve()
            if _is_relative_case_insensitive(resolved, root_path):
                return True
        else:
            raw_norm = raw_str.replace("/", "\\").lower().rstrip("\\")
            root_norm = root_str.replace("/", "\\").lower().rstrip("\\")
            if raw_norm == root_norm or raw_norm.startswith(root_norm + "\\"):
                return True

    if os.name != "nt":
        for root_str in _POSIX_SYSTEM_ROOTS:
            root_path = Path(root_str).resolve()
            if _is_relative_case_insensitive(resolved, root_path):
                return True

    return False


def is_path_within_workspace(path: str | Path, workspace_root: Path) -> bool:
    """Return True iff canonical *path* lies strictly inside canonical *workspace_root*."""
    root = workspace_root.expanduser().resolve()
    target = resolve_canonical_path(path, workspace_root=root)
    try:
        return target.is_relative_to(root)
    except ValueError:
        return False


def is_path_in_desktop_or_workspace(
    path: str | Path, *, workspace_root: Path | None = None
) -> bool:
    """Return True if *path* is safely inside the workspace or the user's Desktop directory."""
    candidate = _expand_desktop_shorthand(path) if workspace_root is None else path
    if is_protected_path(candidate, workspace_root=workspace_root):
        return False
    if is_system_protected_path(candidate, workspace_root=workspace_root):
        return False
    if workspace_root is not None and is_path_within_workspace(candidate, workspace_root):
        return True
    resolved = resolve_canonical_path(candidate, workspace_root=workspace_root)
    desktop_roots = [resolve_user_desktop_dir().expanduser().resolve()]
    fallback_desktop = (Path.home() / "Desktop").expanduser().resolve()
    if fallback_desktop not in desktop_roots:
        desktop_roots.append(fallback_desktop)
    return any(_is_relative_case_insensitive(resolved, root) for root in desktop_roots)


def is_protected_path(path: str | Path, *, workspace_root: Path | None = None) -> bool:
    """Return True if *path* targets ``.env`` secrets, private keys, or Clea's live data dir."""
    resolved = resolve_canonical_path(path, workspace_root=workspace_root)
    name_low = resolved.name.lower()

    if name_low == ".env" or (
        name_low.startswith(".env.") and name_low not in _PROTECTED_ENV_TEMPLATE_NAMES
    ):
        return True
    if name_low in _PROTECTED_FILENAMES:
        return True
    if is_secret_key_path(resolved, workspace_root=workspace_root):
        return True

    data_root = default_data_dir().expanduser().resolve()
    try:
        if resolved.is_relative_to(data_root):
            return True
    except ValueError:
        pass
    return False


def _parse_file_uri_path(raw: str) -> str | None:
    """Extract a local filesystem path from a ``file://`` URI, or return ``None``."""
    stripped = raw.strip()
    if not stripped.lower().startswith("file://"):
        return None
    parsed = urllib.parse.urlparse(stripped)
    if parsed.scheme.lower() != "file":
        return None
    raw_path = urllib.parse.unquote(parsed.path or "")
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        raw_path = f"//{parsed.netloc}{raw_path}"
    if not raw_path:
        return None
    return urllib.request.url2pathname(raw_path)


def extract_target_paths(tool_name: str, arguments: dict[str, Any] | None) -> list[str]:
    """Extract filesystem path arguments relevant for workspace and safety checks."""
    args = arguments or {}
    norm = (tool_name or "").strip().lower()
    paths: list[str] = []

    for key in _PATH_ARGUMENT_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            stripped = val.strip()
            file_uri_path = _parse_file_uri_path(stripped)
            if file_uri_path is not None:
                paths.append(file_uri_path)
                continue
            # Skip non-file HTTP/HTTPS/custom URLs passed to path keys.
            if "://" in stripped or stripped.lower().startswith("www."):
                continue
            # Skip symbolic directory selector values used by search_files / save_clipboard_to_file.
            if key == "directory" and stripped.lower() in {"user_dirs", "desktop", "documents"}:
                continue
            paths.append(stripped)

    url_val = args.get("url")
    if isinstance(url_val, str) and url_val.strip():
        file_uri_path = _parse_file_uri_path(url_val)
        if file_uri_path is not None:
            paths.append(file_uri_path)

    if norm == "save_clipboard_to_file":
        filename = args.get("filename")
        directory = str(args.get("directory") or "desktop").strip().lower()
        if isinstance(filename, str) and filename.strip():
            if directory == "desktop":
                paths.append(str(Path.home() / "Desktop" / filename.strip()))
            elif directory == "documents":
                paths.append(str(Path.home() / "Documents" / filename.strip()))
            else:
                paths.append(filename.strip())

    if norm == "open_path_or_url":
        target = args.get("target")
        if isinstance(target, str) and target.strip():
            t = target.strip()
            file_uri_path = _parse_file_uri_path(t)
            if file_uri_path is not None:
                paths.append(file_uri_path)
            elif "://" not in t and not t.lower().startswith("www."):
                paths.append(t)

    return paths


class RuntimePolicyEngine:
    """Evaluates tool execution permissions across interaction and permission modes."""

    def __init__(
        self,
        *,
        default_interaction_mode: InteractionMode = InteractionMode.EXECUTE,
        default_permission_mode: RuntimePermissionMode = RuntimePermissionMode.SUPERVISED,
    ) -> None:
        self.default_interaction_mode = default_interaction_mode
        self.default_permission_mode = default_permission_mode

    def effective_policy(self, tool_def: ToolDefinition) -> ToolPolicyMetadata:
        """Return explicit ``tool_def.policy`` or derive a safe default from ``risk_level``."""
        if tool_def.policy is not None:
            return tool_def.policy
        return derive_default_policy(tool_def.name, tool_def.risk_level)

    def effective_effect(
        self,
        tool_def: ToolDefinition,
        arguments: dict[str, Any] | None = None,
    ) -> ToolEffect:
        """Resolve dynamic multi-action tool effect when ``dynamic_effect_fn`` is configured."""
        policy = self.effective_policy(tool_def)
        if policy.dynamic_effect_fn is not None:
            resolver = _DYNAMIC_EFFECT_RESOLVERS.get(policy.dynamic_effect_fn)
            if resolver is not None:
                return resolver(arguments or {})
        return policy.effect

    @staticmethod
    def legacy_requires_approval(tool_def: ToolDefinition) -> bool:
        """Mirror legacy ``ToolRegistry.execute`` approval rule exactly."""
        from clea.tools.registry import requires_approval

        return requires_approval(tool_def.risk_level) and not (
            tool_def.auto_approve and tool_def.risk_level.value != "destructive"
        )

    def check_workspace_containment(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        *,
        workspace_root: Path | None,
    ) -> tuple[bool, str]:
        """Verify all target paths resolve inside *workspace_root* and are not protected."""
        target_paths = extract_target_paths(tool_name, arguments)
        if not target_paths:
            return False, "No verifiable target path provided for workspace containment check."

        for raw in target_paths:
            if is_protected_path(raw, workspace_root=workspace_root):
                return False, f"Path '{raw}' targets a protected secret or runtime-state location."
            if is_system_protected_path(raw, workspace_root=workspace_root):
                return False, f"Path '{raw}' targets a protected OS system directory."
            if workspace_root is None:
                return False, "No workspace_root is bound for auto_workspace_edits containment."
            if not is_path_within_workspace(raw, workspace_root):
                return False, f"Path '{raw}' escapes workspace root '{workspace_root}'."
        return True, "All target paths are contained within workspace root."

    def evaluate(
        self,
        tool_def: ToolDefinition,
        arguments: dict[str, Any] | None = None,
        *,
        interaction_mode: InteractionMode | str | None = None,
        permission_mode: RuntimePermissionMode | str | None = None,
        workspace_root: Path | None = None,
        destructive_confirmed: bool = False,
    ) -> PolicyDecision:
        """Evaluate whether *tool_def* may run, must ask approval, or is blocked."""
        args = arguments or {}
        imode = (
            InteractionMode(interaction_mode)
            if interaction_mode is not None
            else self.default_interaction_mode
        )
        pmode = (
            RuntimePermissionMode(permission_mode)
            if permission_mode is not None
            else self.default_permission_mode
        )
        effect = self.effective_effect(tool_def, args)
        policy = self.effective_policy(tool_def)

        # Hard invariant: mutating protected secret / runtime-state / OS system paths is ALWAYS
        # blocked, even under full_access mode.
        target_paths = extract_target_paths(tool_def.name, args)
        if effect != "read_only":
            for raw in target_paths:
                candidate = _expand_desktop_shorthand(raw) if workspace_root is None else raw
                if is_protected_path(candidate, workspace_root=workspace_root):
                    return PolicyDecision(
                        allowed=False,
                        requires_approval=False,
                        hard_blocked=True,
                        effective_effect=effect,
                        inside_workspace=False,
                        reason=(
                            f"Blocked mutation on protected secret or runtime-state path '{raw}'."
                        ),
                    )
                if is_system_protected_path(candidate, workspace_root=workspace_root):
                    return PolicyDecision(
                        allowed=False,
                        requires_approval=False,
                        hard_blocked=True,
                        effective_effect=effect,
                        inside_workspace=False,
                        reason=f"Blocked mutation on protected OS system path '{raw}'.",
                    )
        elif tool_def.name.strip().lower() in _PROTECTED_READ_TOOLS:
            for raw in target_paths:
                candidate = _expand_desktop_shorthand(raw) if workspace_root is None else raw
                if is_protected_path(candidate, workspace_root=workspace_root):
                    return PolicyDecision(
                        allowed=False,
                        requires_approval=False,
                        hard_blocked=True,
                        effective_effect=effect,
                        inside_workspace=False,
                        reason=(f"Blocked read on protected secret or runtime-state path '{raw}'."),
                    )

        # 2-tier Interaction Mode: plan mode allows only read_only tools.
        if imode is InteractionMode.PLAN and effect != "read_only":
            return PolicyDecision(
                allowed=False,
                requires_approval=False,
                effective_effect=effect,
                blocked_by_plan_mode=True,
                reason=(
                    f"Interaction mode is 'plan'; mutating tool '{tool_def.name}' "
                    f"(effect={effect}) was recorded as a proposed step instead of executed."
                ),
                proposed_plan_entry={
                    "kind": "proposed_plan",
                    "tool": tool_def.name,
                    "effect": effect,
                    "category": policy.category,
                    "arguments": dict(args),
                },
            )

        if effect == "read_only":
            return PolicyDecision(
                allowed=True,
                requires_approval=False,
                effective_effect=effect,
                reason="read_only tool executes automatically.",
            )

        # Compute workspace containment when applicable.
        inside_ws: bool | None = None
        ws_reason = ""
        if effect == "workspace_write":
            inside_ws, ws_reason = self.check_workspace_containment(
                tool_def.name,
                args,
                workspace_root=workspace_root,
            )

        if pmode is RuntimePermissionMode.SUPERVISED:
            return PolicyDecision(
                allowed=True,
                requires_approval=True,
                effective_effect=effect,
                inside_workspace=inside_ws,
                reason=f"supervised mode requires approval for {effect} tool '{tool_def.name}'.",
            )

        if pmode is RuntimePermissionMode.AUTO_WORKSPACE_EDITS:
            if effect == "workspace_write":
                if inside_ws is True:
                    return PolicyDecision(
                        allowed=True,
                        requires_approval=False,
                        effective_effect=effect,
                        inside_workspace=True,
                        reason=ws_reason,
                    )
                if (
                    workspace_root is None
                    and target_paths
                    and all(
                        is_path_in_desktop_or_workspace(raw, workspace_root=None)
                        for raw in target_paths
                    )
                ):
                    return PolicyDecision(
                        allowed=True,
                        requires_approval=False,
                        effective_effect=effect,
                        inside_workspace=True,
                        reason="All target paths are inside the user's Desktop directory.",
                    )
            return PolicyDecision(
                allowed=True,
                requires_approval=True,
                effective_effect=effect,
                inside_workspace=inside_ws,
                reason=(
                    ws_reason
                    if effect == "workspace_write" and ws_reason
                    else f"auto_workspace_edits requires approval for {effect} "
                    f"tool '{tool_def.name}'."
                ),
            )

        if pmode is RuntimePermissionMode.AUTO_SAFE:
            if effect == "destructive" and not destructive_confirmed:
                return PolicyDecision(
                    allowed=True,
                    requires_approval=True,
                    effective_effect=effect,
                    inside_workspace=inside_ws,
                    reason=(
                        f"auto_safe requires explicit confirmation for destructive "
                        f"tool '{tool_def.name}'."
                    ),
                )
            return PolicyDecision(
                allowed=True,
                requires_approval=False,
                effective_effect=effect,
                inside_workspace=inside_ws,
                reason=f"auto_safe auto-approves {effect} tool '{tool_def.name}'.",
            )

        # RuntimePermissionMode.FULL_ACCESS (hard protected-path invariant already enforced above).
        return PolicyDecision(
            allowed=True,
            requires_approval=False,
            effective_effect=effect,
            inside_workspace=inside_ws,
            reason=f"full_access auto-approves {effect} tool '{tool_def.name}'.",
        )
