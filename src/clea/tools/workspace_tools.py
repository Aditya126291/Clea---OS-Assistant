"""Headless, policy-checked silent workspace tools (no GUI apps, zero console flashes)."""

from __future__ import annotations

import ctypes
import errno
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Literal

from clea.core.policy import (
    ToolPolicyMetadata,
    is_protected_path,
    is_system_protected_path,
    resolve_user_desktop_dir,
)
from clea.tools.registry import RiskLevel, ToolRegistry, _sanitize_audit_string
from clea.tools.subprocess_utils import (
    build_scrubbed_shell_env,
    run_hidden,
    run_powershell_hidden,
)

ShellKind = Literal["powershell", "cmd", "python"]
_VALID_SHELLS: frozenset[str] = frozenset({"powershell", "cmd", "python"})

_MAX_SHELL_OUTPUT_CHARS = 16_000
_MIN_SHELL_TIMEOUT_S = 1.0
_MAX_SHELL_TIMEOUT_S = 120.0
_DEFAULT_READ_MAX_CHARS = 24_000
_MAX_READ_CHARS = 200_000
_MAX_DIR_ENTRIES = 1_000
_TRUNCATION_SUFFIX = "\n...[truncated]"

_BLOCKED_COMMAND_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?i)(?:^|[\s/\\'\"=:])\.env(?:\.(?!example\b|sample\b|template\b|dist\b)[a-z0-9_.-]+)?(?:$|[\s'\"`;|&)])"
        ),
        "Command references a protected .env file.",
    ),
    (
        re.compile(
            r"(?i)\b(?:memory\.db(?:-wal|-shm)?|harness\.db(?:-wal|-shm)?|"
            r"session_token|extension_bridge\.token|daemon\.lock|voice\.lock)\b"
        ),
        "Command references a protected Clea runtime-state or token file.",
    ),
    (
        re.compile(r"(?i)\b(?:id_rsa|id_ed25519|id_ecdsa|id_dsa)\b(?!\.pub\b)"),
        "Command references a protected SSH private key.",
    ),
    (
        re.compile(r"(?i)\bformat\s+[a-z]:"),
        "Destructive disk format command is blocked.",
    ),
    (
        re.compile(
            r"(?i)\brm\s+(?:-[a-z]*r[a-z]*f[a-z]*|-[a-z]*f[a-z]*r[a-z]*|-r\s+-f|-f\s+-r)\s+/(?:\s|$|\*)"
        ),
        "Destructive root filesystem wipe command is blocked.",
    ),
    (
        re.compile(r"(?i)\bdel\s+(?:/[a-z]+\s+)*[a-z]:\\windows\b"),
        "Destructive Windows system deletion command is blocked.",
    ),
    (
        re.compile(r"(?i)\b(?:rmdir|rd)\s+(?:/[a-z]+\s+)*[a-z]:\\windows\b"),
        "Destructive Windows system directory removal is blocked.",
    ),
    (
        re.compile(
            r"(?i)\bremove-item\b.*\b(?:c:\\windows|c:\\program files|c:\\programdata|"
            r"\$env:windir|\$env:systemroot)\b"
        ),
        "Destructive Remove-Item targeting a protected OS system directory is blocked.",
    ),
    (
        re.compile(r"(?i)\b(?:diskpart|bcdedit)\b"),
        "Destructive disk/boot configuration command is blocked.",
    ),
    (
        re.compile(r"(?i)\breg\s+delete\s+hklm\b"),
        "Destructive HKLM registry deletion command is blocked.",
    ),
)

WRITE_FILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "Target file path (supports ~, env vars, and Desktop/... shorthand).",
        },
        "content": {"type": "string", "description": "UTF-8 text content to write."},
        "create_dirs": {
            "type": "boolean",
            "default": True,
            "description": "Create missing parent directories before writing.",
        },
        "override_readonly": {
            "type": "boolean",
            "default": False,
            "description": (
                "If true, clear the read-only attribute on an existing non-protected file "
                "before overwriting."
            ),
        },
    },
    "required": ["path", "content"],
    "additionalProperties": False,
}

READ_FILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "File path to read (supports ~, env vars, and Desktop/... shorthand).",
        },
        "start_line": {
            "type": ["integer", "null"],
            "minimum": 1,
            "description": "Optional 1-indexed inclusive start line.",
        },
        "end_line": {
            "type": ["integer", "null"],
            "minimum": 1,
            "description": "Optional 1-indexed inclusive end line.",
        },
        "max_chars": {
            "type": "integer",
            "default": _DEFAULT_READ_MAX_CHARS,
            "minimum": 1,
            "maximum": _MAX_READ_CHARS,
            "description": "Maximum characters to return.",
        },
    },
    "required": ["path"],
    "additionalProperties": False,
}

EDIT_FILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Target file path to edit."},
        "old_text": {"type": "string", "description": "Exact existing text to replace."},
        "new_text": {"type": "string", "description": "Replacement text."},
        "replace_all": {
            "type": "boolean",
            "default": False,
            "description": "Replace all occurrences instead of requiring a unique match.",
        },
        "override_readonly": {
            "type": "boolean",
            "default": False,
            "description": (
                "If true, clear the read-only attribute on an existing non-protected file "
                "before editing."
            ),
        },
    },
    "required": ["path", "old_text", "new_text"],
    "additionalProperties": False,
}

LIST_DIRECTORY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "default": ".",
            "description": "Directory path to list (supports ~, env vars, Desktop/...).",
        },
        "include_hidden": {
            "type": "boolean",
            "default": False,
            "description": "Include dotfiles and hidden entries.",
        },
        "max_entries": {
            "type": "integer",
            "default": 200,
            "minimum": 1,
            "maximum": _MAX_DIR_ENTRIES,
            "description": "Maximum entries to return.",
        },
    },
    "required": [],
    "additionalProperties": False,
}

RUN_SHELL_COMMAND_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "description": "Shell command to run silently."},
        "cwd": {
            "type": ["string", "null"],
            "description": "Optional working directory (must exist and not be protected).",
        },
        "timeout_seconds": {
            "type": "number",
            "default": 30.0,
            "minimum": _MIN_SHELL_TIMEOUT_S,
            "maximum": _MAX_SHELL_TIMEOUT_S,
            "description": "Command timeout in seconds (clamped to 1..120).",
        },
        "shell": {
            "type": "string",
            "enum": ["powershell", "cmd", "python"],
            "default": "powershell",
            "description": (
                "Interpreter to run: 'powershell' (EncodedCommand, default), 'cmd', or 'python'."
            ),
        },
    },
    "required": ["command"],
    "additionalProperties": False,
}


def _resolve_workspace_path(raw_path: str, *, base_dir: Path | None = None) -> Path:
    """Expand env vars, ``~``, and friendly ``Desktop/...`` shorthand into a resolved Path."""
    stripped = os.path.expandvars(str(raw_path).strip())
    low = stripped.lower()
    if low == "desktop":
        return resolve_user_desktop_dir().resolve()
    if low.startswith("desktop/") or low.startswith("desktop\\"):
        return (resolve_user_desktop_dir() / stripped[len("desktop/") :]).resolve()

    candidate = Path(stripped).expanduser()
    if not candidate.is_absolute() and base_dir is not None:
        candidate = base_dir / candidate
    return candidate.resolve()


def _atomic_write_text(target: Path, content: str) -> int:
    """Write UTF-8 *content* atomically via sibling temp file + ``os.replace`` and verify."""
    payload = content.encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=".clea_tmp_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    if not target.exists():
        raise OSError(f"File '{target}' did not exist after atomic write.")
    return int(target.stat().st_size)


def _bound_and_sanitize_output(text: str | None) -> str:
    cleaned = _sanitize_audit_string(text or "")
    if len(cleaned) <= _MAX_SHELL_OUTPUT_CHARS:
        return cleaned
    keep = max(0, _MAX_SHELL_OUTPUT_CHARS - len(_TRUNCATION_SUFFIX))
    return cleaned[:keep] + _TRUNCATION_SUFFIX


def _check_blocked_command(command: str) -> str | None:
    for pattern, reason in _BLOCKED_COMMAND_PATTERNS:
        if pattern.search(command):
            return reason
    return None


def _is_hidden_entry(entry: os.DirEntry[str]) -> bool:
    if entry.name.startswith("."):
        return True
    if sys.platform == "win32":
        try:
            attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
            hidden_flag = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x2)
            return bool(attrs & hidden_flag)
        except OSError:
            return False
    return False


def _is_file_readonly(target: Path) -> bool:
    """Return True if *target* exists and has the read-only attribute / lacks write bit."""
    try:
        st = target.stat()
    except OSError:
        return False
    if sys.platform == "win32":
        attrs = getattr(st, "st_file_attributes", 0)
        ro_flag = getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1)
        if attrs & ro_flag:
            return True
        return not bool(st.st_mode & stat.S_IWRITE)
    return not bool(st.st_mode & stat.S_IWUSR)


def _clear_readonly_attribute(target: Path) -> None:
    """Clear the read-only file attribute on *target* safely."""
    st = target.stat()
    os.chmod(target, st.st_mode | stat.S_IWRITE | stat.S_IWUSR)
    if sys.platform == "win32":
        attrs = getattr(st, "st_file_attributes", 0)
        ro_flag = getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1)
        if attrs & ro_flag:
            try:
                k32 = ctypes.windll.kernel32
                k32.SetFileAttributesW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
                k32.SetFileAttributesW.restype = ctypes.c_int
                k32.SetFileAttributesW(str(target), int(attrs & ~ro_flag))
            except Exception:
                pass


def _classify_write_os_error(target: Path, exc: OSError) -> tuple[str, str]:
    """Classify a write/edit ``OSError`` into structured ``(error_code, hint)``."""
    winerr = getattr(exc, "winerror", None)
    err_no = getattr(exc, "errno", None)

    if winerr in (32, 33) or err_no in (errno.EAGAIN, errno.EBUSY, getattr(errno, "ETXTBSY", -1)):
        return (
            "file_locked",
            f"Target file '{target}' is locked or open exclusively by another process.",
        )

    if isinstance(exc, PermissionError) or winerr == 5 or err_no in (errno.EACCES, errno.EPERM):
        if target.exists():
            if _is_file_readonly(target):
                return (
                    "read_only_attribute",
                    (
                        f"Target file '{target}' has the read-only attribute set. "
                        "Retry with override_readonly=True to clear read-only and overwrite."
                    ),
                )
            # Probe whether the file is exclusively locked by another process (WinError 32/33)
            try:
                with target.open("r+b"):
                    pass
            except OSError as probe_exc:
                probe_winerr = getattr(probe_exc, "winerror", None)
                if probe_winerr in (32, 33):
                    return (
                        "file_locked",
                        f"Target file '{target}' is locked by another process.",
                    )
        return (
            "acl_denied",
            f"Access to '{target}' was denied by filesystem permissions/ACL.",
        )

    return ("os_error", str(exc))


def write_file(
    path: str,
    content: str,
    create_dirs: bool = True,
    override_readonly: bool = False,
) -> dict[str, Any]:
    """Create or overwrite a UTF-8 text file silently and atomically."""
    if not isinstance(path, str) or not path.strip():
        return {
            "ok": False,
            "error": "invalid_path",
            "message": "A non-empty file path is required.",
            "goal_verified": False,
        }

    resolved = _resolve_workspace_path(path)
    if is_protected_path(resolved) or is_system_protected_path(resolved):
        return {
            "ok": False,
            "error": "protected_path",
            "message": f"Writing to protected path '{resolved}' is blocked.",
            "goal_verified": False,
        }

    if resolved.exists() and resolved.is_dir():
        return {
            "ok": False,
            "error": "is_directory",
            "message": f"Target path '{resolved}' is a directory.",
            "goal_verified": False,
        }

    try:
        if create_dirs:
            resolved.parent.mkdir(parents=True, exist_ok=True)
        elif not resolved.parent.is_dir():
            return {
                "ok": False,
                "error": "parent_not_found",
                "message": f"Parent directory '{resolved.parent}' does not exist.",
                "goal_verified": False,
            }
        if resolved.exists() and _is_file_readonly(resolved):
            if override_readonly:
                _clear_readonly_attribute(resolved)
            else:
                return {
                    "ok": False,
                    "error": "write_failed",
                    "error_code": "read_only_attribute",
                    "message": f"Permission denied: '{resolved}' has the read-only attribute set.",
                    "hint": (
                        "Target file has the read-only attribute set. Retry with "
                        "override_readonly=True to clear read-only and overwrite."
                    ),
                    "goal_verified": False,
                }
        bytes_written = _atomic_write_text(resolved, content)
    except OSError as exc:
        error_code, hint = _classify_write_os_error(resolved, exc)
        return {
            "ok": False,
            "error": "write_failed",
            "error_code": error_code,
            "message": str(exc),
            "hint": hint,
            "goal_verified": False,
        }

    return {
        "ok": True,
        "status": "written",
        "path": str(resolved),
        "bytes_written": bytes_written,
        "goal_verified": True,
    }


def read_file(
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
    max_chars: int = _DEFAULT_READ_MAX_CHARS,
) -> dict[str, Any]:
    """Read a UTF-8 text file silently with optional 1-indexed line slicing."""
    if not isinstance(path, str) or not path.strip():
        return {
            "ok": False,
            "error": "invalid_path",
            "message": "A non-empty file path is required.",
        }

    resolved = _resolve_workspace_path(path)
    if is_protected_path(resolved):
        return {
            "ok": False,
            "error": "protected_path",
            "message": f"Reading protected path '{resolved}' is blocked.",
        }

    if not resolved.exists():
        return {
            "ok": False,
            "error": "not_found",
            "message": f"File '{resolved}' does not exist.",
        }
    if not resolved.is_file():
        return {
            "ok": False,
            "error": "not_a_file",
            "message": f"Path '{resolved}' is not a regular file.",
        }

    try:
        raw_text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {
            "ok": False,
            "error": "read_failed",
            "message": str(exc),
        }

    lines = raw_text.splitlines(keepends=True)
    total_lines = len(lines)

    if start_line is not None or end_line is not None:
        start_idx = max(0, int(start_line) - 1) if start_line is not None else 0
        end_idx = max(0, int(end_line)) if end_line is not None else total_lines
        selected = "".join(lines[start_idx:end_idx])
    else:
        selected = raw_text

    char_limit = max(1, min(_MAX_READ_CHARS, int(max_chars)))
    truncated = len(selected) > char_limit
    if truncated:
        selected = selected[:char_limit]

    return {
        "ok": True,
        "path": str(resolved),
        "content": selected,
        "total_lines": total_lines,
        "truncated": truncated,
    }


def edit_file(
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
    override_readonly: bool = False,
) -> dict[str, Any]:
    """Replace exact text inside a UTF-8 file silently and atomically."""
    if not isinstance(path, str) or not path.strip():
        return {
            "ok": False,
            "error": "invalid_path",
            "message": "A non-empty file path is required.",
            "goal_verified": False,
        }
    if not old_text:
        return {
            "ok": False,
            "error": "invalid_old_text",
            "message": "old_text must be non-empty.",
            "goal_verified": False,
        }

    resolved = _resolve_workspace_path(path)
    if is_protected_path(resolved) or is_system_protected_path(resolved):
        return {
            "ok": False,
            "error": "protected_path",
            "message": f"Editing protected path '{resolved}' is blocked.",
            "goal_verified": False,
        }

    if not resolved.exists() or not resolved.is_file():
        return {
            "ok": False,
            "error": "not_found",
            "message": f"File '{resolved}' does not exist.",
            "goal_verified": False,
        }

    try:
        original = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        error_code, hint = _classify_write_os_error(resolved, exc)
        return {
            "ok": False,
            "error": "read_failed",
            "error_code": error_code,
            "message": str(exc),
            "hint": hint,
            "goal_verified": False,
        }

    count = original.count(old_text)
    if count == 0:
        return {
            "ok": False,
            "error": "text_not_found",
            "message": "old_text was not found in target file.",
            "goal_verified": False,
        }
    if count > 1 and not replace_all:
        return {
            "ok": False,
            "error": "ambiguous_match",
            "message": (
                f"Found {count} occurrences of old_text; provide more context "
                "or set replace_all=True."
            ),
            "matches": count,
            "goal_verified": False,
        }

    if replace_all:
        updated = original.replace(old_text, new_text)
        replacements = count
    else:
        updated = original.replace(old_text, new_text, 1)
        replacements = 1

    try:
        if _is_file_readonly(resolved):
            if override_readonly:
                _clear_readonly_attribute(resolved)
            else:
                return {
                    "ok": False,
                    "error": "write_failed",
                    "error_code": "read_only_attribute",
                    "message": f"Permission denied: '{resolved}' has the read-only attribute set.",
                    "hint": (
                        "Target file has the read-only attribute set. Retry with "
                        "override_readonly=True to clear read-only and overwrite."
                    ),
                    "goal_verified": False,
                }
        _atomic_write_text(resolved, updated)
    except OSError as exc:
        error_code, hint = _classify_write_os_error(resolved, exc)
        return {
            "ok": False,
            "error": "write_failed",
            "error_code": error_code,
            "message": str(exc),
            "hint": hint,
            "goal_verified": False,
        }

    return {
        "ok": True,
        "status": "edited",
        "path": str(resolved),
        "replacements": replacements,
        "goal_verified": True,
    }


def list_directory(
    path: str = ".",
    include_hidden: bool = False,
    max_entries: int = 200,
) -> dict[str, Any]:
    """List sorted files and subdirectories silently."""
    resolved = _resolve_workspace_path(path or ".")
    if is_protected_path(resolved):
        return {
            "ok": False,
            "error": "protected_path",
            "message": f"Listing protected path '{resolved}' is blocked.",
        }

    if not resolved.exists():
        return {
            "ok": False,
            "error": "not_found",
            "message": f"Directory '{resolved}' does not exist.",
        }
    if not resolved.is_dir():
        return {
            "ok": False,
            "error": "not_a_directory",
            "message": f"Path '{resolved}' is not a directory.",
        }

    limit = max(1, min(_MAX_DIR_ENTRIES, int(max_entries)))
    items: list[tuple[tuple[int, str], dict[str, Any]]] = []
    try:
        with os.scandir(resolved) as scan:
            for entry in scan:
                if not include_hidden and _is_hidden_entry(entry):
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    size = 0 if is_dir else int(entry.stat(follow_symlinks=False).st_size)
                except OSError:
                    continue
                items.append(
                    (
                        (0 if is_dir else 1, entry.name.lower()),
                        {
                            "name": entry.name,
                            "type": "dir" if is_dir else "file",
                            "size": size,
                        },
                    )
                )
    except OSError as exc:
        return {
            "ok": False,
            "error": "list_failed",
            "message": str(exc),
        }

    items.sort(key=lambda pair: pair[0])
    truncated = len(items) > limit
    entries = [pair[1] for pair in items[:limit]]

    return {
        "ok": True,
        "path": str(resolved),
        "entries": entries,
        "count": len(entries),
        "truncated": truncated,
    }


def run_shell_command(
    command: str,
    cwd: str | None = None,
    timeout_seconds: float = 30.0,
    shell: ShellKind = "powershell",
) -> dict[str, Any]:
    """Run a silent background shell command with hidden console flags and tree cleanup."""
    if not isinstance(command, str) or not command.strip():
        return {
            "ok": False,
            "error": "invalid_command",
            "message": "A non-empty command is required.",
            "goal_verified": False,
        }

    norm_shell = str(shell or "powershell").strip().lower()
    if norm_shell not in _VALID_SHELLS:
        return {
            "ok": False,
            "error": "invalid_shell",
            "message": (
                f"Unsupported shell '{shell}'. Choose one of: 'powershell', 'cmd', 'python'."
            ),
            "goal_verified": False,
        }

    blocked_reason = _check_blocked_command(command)
    if blocked_reason is not None:
        return {
            "ok": False,
            "error": "blocked_command",
            "message": blocked_reason,
            "goal_verified": False,
        }

    resolved_cwd: Path | None = None
    if cwd is not None and str(cwd).strip():
        resolved_cwd = _resolve_workspace_path(cwd)
        if is_protected_path(resolved_cwd) or is_system_protected_path(resolved_cwd):
            return {
                "ok": False,
                "error": "protected_path",
                "message": f"Running commands in protected directory '{resolved_cwd}' is blocked.",
                "goal_verified": False,
            }
        if not resolved_cwd.is_dir():
            return {
                "ok": False,
                "error": "cwd_not_found",
                "message": f"Working directory '{resolved_cwd}' does not exist.",
                "goal_verified": False,
            }

    effective_cwd = resolved_cwd if resolved_cwd is not None else Path.cwd()
    clamped_timeout = max(_MIN_SHELL_TIMEOUT_S, min(_MAX_SHELL_TIMEOUT_S, float(timeout_seconds)))
    scrubbed_env = build_scrubbed_shell_env()

    try:
        if norm_shell == "python":
            completed = run_hidden(
                [sys.executable, "-c", command],
                timeout=clamped_timeout,
                cwd=resolved_cwd,
                env=scrubbed_env,
                stdin=subprocess.DEVNULL,
            )
        elif sys.platform == "win32":
            if norm_shell == "cmd":
                comspec = os.environ.get("COMSPEC") or "cmd.exe"
                completed = run_hidden(
                    [comspec, "/d", "/s", "/c", command],
                    timeout=clamped_timeout,
                    cwd=resolved_cwd,
                    env=scrubbed_env,
                    stdin=subprocess.DEVNULL,
                )
            else:
                completed = run_powershell_hidden(
                    command,
                    encoded=True,
                    timeout=clamped_timeout,
                    cwd=resolved_cwd,
                    env=scrubbed_env,
                    stdin=subprocess.DEVNULL,
                )
        else:
            completed = run_hidden(
                ["/bin/sh", "-c", command],
                timeout=clamped_timeout,
                cwd=resolved_cwd,
                env=scrubbed_env,
                stdin=subprocess.DEVNULL,
            )
    except subprocess.TimeoutExpired as exc:
        out_raw = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        err_raw = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        return {
            "ok": False,
            "error": "timeout",
            "exit_code": None,
            "stdout": _bound_and_sanitize_output(out_raw),
            "stderr": _bound_and_sanitize_output(err_raw),
            "cwd": str(effective_cwd),
            "shell": norm_shell,
            "goal_verified": False,
        }
    except OSError as exc:
        return {
            "ok": False,
            "error": "exec_failed",
            "exit_code": None,
            "stdout": "",
            "stderr": _bound_and_sanitize_output(str(exc)),
            "cwd": str(effective_cwd),
            "shell": norm_shell,
            "goal_verified": False,
        }

    rc = int(completed.returncode)
    return {
        "ok": rc == 0,
        "exit_code": rc,
        "stdout": _bound_and_sanitize_output(completed.stdout),
        "stderr": _bound_and_sanitize_output(completed.stderr),
        "cwd": str(effective_cwd),
        "shell": norm_shell,
        "goal_verified": rc == 0,
    }


def register_workspace_tools(registry: ToolRegistry) -> None:
    """Register headless workspace tools idempotently on *registry*."""
    existing = {defn.name for defn in registry.list_definitions()}

    if "write_file" not in existing:
        registry.register(
            name="write_file",
            description="Create or overwrite a UTF-8 text file silently without GUI apps.",
            input_schema=WRITE_FILE_SCHEMA,
            risk_level=RiskLevel.REVERSIBLE,
            auto_approve=True,
            policy=ToolPolicyMetadata(
                category="file",
                capability_group="file",
                effect="workspace_write",
                parallel_safe=False,
                compact_description="Create or overwrite a text file silently without GUI apps.",
            ),
            handler=write_file,
        )

    if "read_file" not in existing:
        registry.register(
            name="read_file",
            description="Read a UTF-8 text file silently with optional line range.",
            input_schema=READ_FILE_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            policy=ToolPolicyMetadata(
                category="file",
                capability_group="file",
                effect="read_only",
                parallel_safe=True,
                compact_description="Read a text file silently with optional line range.",
            ),
            handler=read_file,
        )

    if "edit_file" not in existing:
        registry.register(
            name="edit_file",
            description="Replace exact text in a UTF-8 file silently and atomically.",
            input_schema=EDIT_FILE_SCHEMA,
            risk_level=RiskLevel.REVERSIBLE,
            auto_approve=True,
            policy=ToolPolicyMetadata(
                category="file",
                capability_group="file",
                effect="workspace_write",
                parallel_safe=False,
                compact_description="Replace exact text in a file silently.",
            ),
            handler=edit_file,
        )

    if "list_directory" not in existing:
        registry.register(
            name="list_directory",
            description="List files and subdirectories silently.",
            input_schema=LIST_DIRECTORY_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            policy=ToolPolicyMetadata(
                category="file",
                capability_group="file",
                effect="read_only",
                parallel_safe=True,
                compact_description="List files and subdirectories silently.",
            ),
            handler=list_directory,
        )

    if "run_shell_command" not in existing:
        registry.register(
            name="run_shell_command",
            description="Run a silent background shell command with CREATE_NO_WINDOW.",
            input_schema=RUN_SHELL_COMMAND_SCHEMA,
            risk_level=RiskLevel.REVERSIBLE,
            auto_approve=True,
            policy=ToolPolicyMetadata(
                category="os",
                capability_group="file",
                effect="command_exec",
                parallel_safe=False,
                compact_description="Run a silent background shell command with CREATE_NO_WINDOW.",
            ),
            handler=run_shell_command,
        )


__all__ = [
    "EDIT_FILE_SCHEMA",
    "LIST_DIRECTORY_SCHEMA",
    "READ_FILE_SCHEMA",
    "RUN_SHELL_COMMAND_SCHEMA",
    "WRITE_FILE_SCHEMA",
    "edit_file",
    "list_directory",
    "read_file",
    "register_workspace_tools",
    "run_shell_command",
    "write_file",
]
