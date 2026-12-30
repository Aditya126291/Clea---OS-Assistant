"""Headless async subprocess runner and NDJSON/JSONL stream parsers for external CLI agents.

Supports:
- ``antigravity`` (Google Antigravity CLI ``agy --input-format/--output-format stream-json``)
- ``antigravity_ssh`` (Google Antigravity CLI over OpenSSH ``ssh -T ... -- <host> ...``)
- ``claude_code`` (Anthropic Claude Code CLI ``claude -p ... --output-format stream-json``)
- ``codex`` (OpenAI Codex CLI ``codex exec --json ...``)
- ``gemini_cli`` (Google Gemini CLI ``gemini -p ... --output-format stream-json``)
- ``opencode`` (OpenCode CLI ``opencode run --format json ...``)
- ``clea_local`` (Descriptor only; executed via ``TaskPlanner`` in ``HarnessEngine``)
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from clea.tools.registry import _sanitize_audit_string, _sanitize_audit_value
from clea.tools.subprocess_utils import WindowsJobObject, create_subprocess_hidden

logger = logging.getLogger(__name__)

CliAdapterId = Literal[
    "clea_local",
    "antigravity",
    "antigravity_ssh",
    "claude_code",
    "codex",
    "gemini_cli",
    "opencode",
]
ExternalCliAdapterId = Literal[
    "antigravity",
    "antigravity_ssh",
    "claude_code",
    "codex",
    "gemini_cli",
    "opencode",
]
OutputStream = Literal["stdout", "stderr"]

EXTERNAL_CLI_ADAPTERS: frozenset[str] = frozenset(
    {
        "antigravity",
        "antigravity_ssh",
        "claude_code",
        "codex",
        "gemini_cli",
        "opencode",
    }
)
ANTIGRAVITY_CLI_ADAPTERS: frozenset[str] = frozenset({"antigravity", "antigravity_ssh"})

DEFAULT_STREAM_CHUNK_BYTES = 64 * 1024
DEFAULT_MAX_LINE_BYTES = 8 * 1024 * 1024  # 8 MiB per NDJSON line before overflow guard
DEFAULT_STDERR_TAIL_CHARS = 8_192
DEFAULT_ATTACHMENT_TOTAL_CHARS = 24_000
DEFAULT_ATTACHMENT_PREVIEW_CHARS = 8_000
DEFAULT_TERMINATE_GRACE_S = 0.5
DEFAULT_CLI_INACTIVITY_TIMEOUT_S = 300.0
DEFAULT_WARM_AGY_IDLE_TTL_S = 120.0
SAFE_ARGV_PROMPT_MAX_BYTES = 2048
NDJSON_LINE_OVERFLOW_SENTINEL = "__CLEA_NDJSON_LINE_OVERFLOW__:"
_VALID_ANTIGRAVITY_EFFORTS: frozenset[str] = frozenset(
    {"none", "low", "medium", "high", "xhigh", "max"}
)
ANTIGRAVITY_STRIPPED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENAI_API_KEY",
        "GEMINI_LIVE_API_KEY",
        "ANTIGRAVITY_API_KEY",
        "AGY_API_KEY",
    }
)

_SESSION_ID_CONTROL_RE = re.compile(r"[\r\n\x00]")
_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
_SSH_CONFIG_MAX_INCLUDE_DEPTH = 3
_SSH_CONFIG_MAX_BYTES = 256 * 1024
_SSH_CONFIG_SKIP_FILENAMES: frozenset[str] = frozenset(
    {
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "known_hosts",
        "known_hosts.old",
        "authorized_keys",
        "authorized_keys2",
    }
)
_SSH_CONFIG_SKIP_SUFFIXES: frozenset[str] = frozenset({".pem", ".key", ".p12", ".pfx", ".ppk"})
_NPM_SHIM_SCRIPT_RE = re.compile(
    r"""["']%(?:dp0|~dp0)%?\\?([^"'\r\n]+?\.(?:js|cjs|mjs))["']""",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class CliAdapterDescriptor:
    """Static metadata describing a Harness execution adapter."""

    adapter: CliAdapterId
    label: str
    command: str
    description: str
    builtin: bool = False


ADAPTER_DESCRIPTORS: tuple[CliAdapterDescriptor, ...] = (
    CliAdapterDescriptor(
        adapter="clea_local",
        label="Clea Local",
        command="clea",
        description="Built-in Clea TaskPlanner (local qwen3.5:4b / hybrid cloud router)",
        builtin=True,
    ),
    CliAdapterDescriptor(
        adapter="antigravity",
        label="Antigravity",
        command="agy",
        description=(
            "Google Antigravity headless CLI "
            "(--input-format stream-json --output-format stream-json)"
        ),
    ),
    CliAdapterDescriptor(
        adapter="antigravity_ssh",
        label="Antigravity (SSH)",
        command="ssh",
        description="Google Antigravity headless CLI over OpenSSH (~/.ssh/config)",
    ),
    CliAdapterDescriptor(
        adapter="claude_code",
        label="Claude Code",
        command="claude",
        description="Anthropic Claude Code headless CLI (--output-format stream-json)",
    ),
    CliAdapterDescriptor(
        adapter="codex",
        label="Codex",
        command="codex",
        description="OpenAI Codex headless executor (codex exec --json)",
    ),
    CliAdapterDescriptor(
        adapter="gemini_cli",
        label="Gemini CLI",
        command="gemini",
        description="Google Gemini CLI headless stream-json runner",
    ),
    CliAdapterDescriptor(
        adapter="opencode",
        label="OpenCode",
        command="opencode",
        description="OpenCode headless CLI runner (opencode run --format json)",
    ),
)

_DESCRIPTOR_BY_ID: dict[str, CliAdapterDescriptor] = {d.adapter: d for d in ADAPTER_DESCRIPTORS}


@dataclass(slots=True)
class CliToolEvent:
    """Normalized tool activity event emitted by an external CLI agent."""

    phase: Literal["started", "updated", "completed", "error"]
    tool_name: str
    call_id: str | None = None
    title: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    output: str = ""
    is_error: bool = False
    raw_type: str = ""


@dataclass(slots=True)
class CliUsage:
    """Normalized token usage reported by an external CLI agent."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_cost_usd: float | None = None

    def has_tokens(self) -> bool:
        return (
            self.input_tokens > 0
            or self.output_tokens > 0
            or self.cache_read_tokens > 0
            or self.cache_write_tokens > 0
        )


@dataclass(slots=True)
class CliRunCallbacks:
    """Optional async/sync callbacks fired while streaming a CLI adapter turn."""

    on_session_id: Callable[[str], Awaitable[None] | None] | None = None
    on_text_delta: Callable[[str], Awaitable[None] | None] | None = None
    on_tool_event: Callable[[CliToolEvent], Awaitable[None] | None] | None = None
    on_command_output: Callable[[OutputStream, str], Awaitable[None] | None] | None = None
    on_usage: Callable[[CliUsage], Awaitable[None] | None] | None = None
    on_turn_start: Callable[[int], Awaitable[None] | None] | None = None
    on_turn_complete: Callable[[int, str], Awaitable[None] | None] | None = None


@dataclass(slots=True)
class CliRunResult:
    """Final outcome of a single headless CLI adapter turn."""

    ok: bool
    adapter: ExternalCliAdapterId
    exit_code: int
    session_id: str | None = None
    final_text: str = ""
    error: str | None = None
    cancelled: bool = False
    usage: CliUsage = field(default_factory=CliUsage)
    tool_events_count: int = 0
    stderr_tail: str = ""
    aborted_followups: int = 0
    overflow_lines_dropped: int = 0


SpawnProcessFn = Callable[..., Awaitable[asyncio.subprocess.Process]]
WhichFn = Callable[[str], str | None]


def is_external_cli_adapter(adapter: str | None) -> bool:
    """Return True when *adapter* maps to an external headless CLI subprocess."""
    return str(adapter or "").strip() in EXTERNAL_CLI_ADAPTERS


def get_adapter_descriptor(adapter: str) -> CliAdapterDescriptor | None:
    """Look up a ``CliAdapterDescriptor`` by adapter identifier."""
    return _DESCRIPTOR_BY_ID.get(str(adapter or "").strip())


def _validate_ssh_host(host: str) -> str:
    """Validate an OpenSSH host alias/hostname against strict option-injection rules."""
    cleaned = str(host or "").strip()
    if not cleaned or _SSH_HOST_RE.fullmatch(cleaned) is None:
        raise ValueError(f"Invalid SSH host alias or hostname: {host!r}")
    return cleaned


def _validate_remote_path(remote_path: str) -> str:
    """Reject control characters in remote POSIX paths."""
    if any(ch in remote_path for ch in ("\x00", "\r", "\n")):
        raise ValueError("Remote SSH path must not contain control characters.")
    return remote_path.strip()


def is_ssh_workspace_uri(value: str | None) -> bool:
    """Return True when *value* is a stripped ``ssh://`` workspace URI."""
    return isinstance(value, str) and value.strip().startswith("ssh://")


def parse_ssh_workspace_uri(uri: str) -> tuple[str, str]:
    """Parse ``ssh://<host>/<remote_path>`` or ``ssh://<host>`` into ``(host, remote_path)``.

    Preserves absolute POSIX paths (e.g. ``ssh://devbox/home/dev/app`` -> ``/home/dev/app``)
    and tilde paths (e.g. ``ssh://devbox/~/app`` -> ``~/app``).
    """
    if not isinstance(uri, str):
        raise ValueError("SSH workspace URI must be a string.")
    if any(ch in uri for ch in ("\x00", "\r", "\n")):
        raise ValueError("SSH workspace URI must not contain control characters.")
    cleaned = uri.strip()
    if not cleaned.startswith("ssh://"):
        raise ValueError(f"SSH workspace URI must start with 'ssh://': {uri!r}")

    remainder = cleaned[len("ssh://") :]
    host_part, has_slash, rest = remainder.partition("/")
    host = _validate_ssh_host(host_part)

    if not has_slash or not rest:
        return (host, "")
    if rest == "~" or rest.startswith("~/"):
        remote_path = rest
    else:
        remote_path = "/" + rest.lstrip("/")
    return (host, _validate_remote_path(remote_path))


def format_ssh_workspace_uri(host: str, remote_path: str | None = None) -> str:
    """Format a validated ``(host, remote_path)`` pair as a canonical ``ssh://`` URI."""
    valid_host = _validate_ssh_host(host)
    if remote_path is None:
        return f"ssh://{valid_host}"
    cleaned_path = _validate_remote_path(remote_path)
    if not cleaned_path:
        return f"ssh://{valid_host}"
    if cleaned_path.startswith("~"):
        return f"ssh://{valid_host}/{cleaned_path}"
    return f"ssh://{valid_host}/{cleaned_path.lstrip('/')}"


def _is_safe_ssh_include_file(path: Path) -> bool:
    name_lower = path.name.lower()
    if name_lower in _SSH_CONFIG_SKIP_FILENAMES or name_lower.startswith("id_"):
        return False
    if path.suffix.lower() in _SSH_CONFIG_SKIP_SUFFIXES:
        return False
    return True


def _split_ssh_config_directive(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    # OpenSSH config accepts either whitespace or '=' between keyword and argument.
    match = re.match(r"^([A-Za-z][A-Za-z0-9]*)(?:\s*=\s*|\s+)(.*)$", stripped)
    if match is None:
        return None
    key = match.group(1).lower()
    val = match.group(2).strip()
    if not val:
        return None
    return (key, val)


def _strip_optional_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1]
    return value


def _expand_ssh_include_patterns(raw_value: str, base_dir: Path) -> list[Path]:
    try:
        tokens = shlex.split(raw_value, posix=(os.name != "nt"))
    except ValueError:
        tokens = raw_value.split()
    if os.name == "nt":
        tokens = [_strip_optional_quotes(t) for t in tokens]

    resolved_files: list[Path] = []
    for raw_pat in tokens:
        if not raw_pat or any(ch in raw_pat for ch in ("\x00", "\r", "\n")):
            continue
        if raw_pat.startswith("~/"):
            rel_pat = raw_pat[2:]
            search_root = Path.home()
            candidates = (
                sorted(search_root.glob(rel_pat))
                if any(c in rel_pat for c in ("*", "?", "["))
                else [search_root / rel_pat]
            )
        elif raw_pat.startswith("~"):
            continue
        else:
            pat_path = Path(raw_pat)
            if pat_path.is_absolute():
                if any(c in raw_pat for c in ("*", "?", "[")):
                    anchor = Path(pat_path.anchor)
                    rel = str(pat_path.relative_to(anchor))
                    candidates = sorted(anchor.glob(rel))
                else:
                    candidates = [pat_path]
            else:
                if any(c in raw_pat for c in ("*", "?", "[")):
                    candidates = sorted(base_dir.glob(raw_pat))
                else:
                    candidates = [base_dir / raw_pat]

        for candidate in candidates:
            try:
                if not candidate.is_file() or not _is_safe_ssh_include_file(candidate):
                    continue
                resolved_files.append(candidate.resolve())
            except OSError:
                continue
    return resolved_files


def _parse_ssh_config_file(
    config_file: Path,
    *,
    depth: int,
    visited: set[Path],
    hosts_by_alias: dict[str, dict[str, Any]],
) -> None:
    if depth > _SSH_CONFIG_MAX_INCLUDE_DEPTH:
        return
    if not _is_safe_ssh_include_file(config_file):
        return
    try:
        resolved = config_file.resolve()
        if resolved in visited or not resolved.is_file():
            return
        visited.add(resolved)
        raw_text = resolved.read_bytes()[:_SSH_CONFIG_MAX_BYTES].decode("utf-8", errors="replace")
    except OSError:
        return

    current_aliases: list[str] = []
    for line in raw_text.splitlines():
        parsed = _split_ssh_config_directive(line)
        if parsed is None:
            continue
        key, val = parsed

        if key == "include":
            for inc_file in _expand_ssh_include_patterns(val, resolved.parent):
                _parse_ssh_config_file(
                    inc_file,
                    depth=depth + 1,
                    visited=visited,
                    hosts_by_alias=hosts_by_alias,
                )
            continue

        if key == "host":
            try:
                patterns = shlex.split(val, posix=True)
            except ValueError:
                patterns = val.split()
            current_aliases = []
            for pat in patterns:
                if any(ch in pat for ch in ("*", "?", "!")):
                    continue
                if _SSH_HOST_RE.fullmatch(pat) is None:
                    continue
                current_aliases.append(pat)
                hosts_by_alias.setdefault(
                    pat,
                    {"alias": pat, "hostname": None, "user": None, "port": None},
                )
            continue

        if key == "match":
            current_aliases = []
            continue

        if not current_aliases:
            continue

        # Never read or expose IdentityFile, CertificateFile, ProxyCommand, etc.
        if key == "hostname":
            hostname = _strip_optional_quotes(val)
            for alias in current_aliases:
                entry = hosts_by_alias[alias]
                if entry["hostname"] is None and hostname:
                    entry["hostname"] = hostname
        elif key == "user":
            user = _strip_optional_quotes(val)
            for alias in current_aliases:
                entry = hosts_by_alias[alias]
                if entry["user"] is None and user:
                    entry["user"] = user
        elif key == "port":
            try:
                port_num = int(_strip_optional_quotes(val))
            except ValueError:
                continue
            if 1 <= port_num <= 65535:
                for alias in current_aliases:
                    entry = hosts_by_alias[alias]
                    if entry["port"] is None:
                        entry["port"] = port_num


def parse_ssh_config_hosts(config_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Read-only parser for ``~/.ssh/config`` returning safe non-secret host entries.

    Captures only ``alias``, ``hostname``, ``user``, and ``port``. Never reads
    ``IdentityFile`` or private key contents.
    """
    target = (
        Path(config_path).expanduser()
        if config_path is not None
        else (Path.home() / ".ssh" / "config")
    )
    hosts_by_alias: dict[str, dict[str, Any]] = {}
    _parse_ssh_config_file(
        target,
        depth=0,
        visited=set(),
        hosts_by_alias=hosts_by_alias,
    )
    return list(hosts_by_alias.values())


def _get_adapter_env_override(adapter: str) -> str | None:
    if adapter == "antigravity":
        val = os.environ.get("ANTIGRAVITY_BIN", "").strip()
        return val or None
    if adapter == "antigravity_ssh":
        val = os.environ.get("ANTIGRAVITY_SSH_BIN", "").strip()
        return val or None
    return None


def _resolve_adapter_executable(
    adapter: str,
    command: str,
    *,
    which: WhichFn | None = None,
    platform: str | None = None,
) -> str | None:
    override = _get_adapter_env_override(adapter)
    if override is not None:
        override_path = Path(override)
        if override_path.is_file():
            return str(override_path)
        return resolve_cli_executable(override, which=which, platform=platform)
    if which is None and os.environ.get("CLEA_DISABLE_HOST_CLI_DISCOVERY", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }:
        return None
    return resolve_cli_executable(command, which=which, platform=platform)


def resolve_cli_executable(
    command: str,
    *,
    which: WhichFn | None = None,
    platform: str | None = None,
) -> str | None:
    """Resolve a CLI executable path via ``shutil.which`` (handling Windows shims)."""
    finder = which if which is not None else shutil.which
    plat = platform if platform is not None else sys.platform
    cleaned = command.strip()
    if not cleaned:
        return None
    found = finder(cleaned)
    if found:
        return found
    if plat == "win32" and "." not in Path(cleaned).name:
        for ext in (".exe", ".cmd", ".bat"):
            candidate = finder(f"{cleaned}{ext}")
            if candidate:
                return candidate
    return None


def discover_cli_adapters(
    *,
    which: WhichFn | None = None,
    platform: str | None = None,
    ssh_config_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Fast, non-blocking CLI discovery returning ``HarnessAdapterInfo``-compatible dicts."""
    adapters: list[dict[str, Any]] = []
    ssh_hosts: list[dict[str, Any]] | None = None
    for desc in ADAPTER_DESCRIPTORS:
        if desc.builtin:
            available = True
        else:
            available = (
                _resolve_adapter_executable(
                    desc.adapter, desc.command, which=which, platform=platform
                )
                is not None
            )
        entry_hosts: list[dict[str, Any]] = []
        if desc.adapter == "antigravity_ssh":
            if ssh_hosts is None:
                ssh_hosts = parse_ssh_config_hosts(ssh_config_path)
            entry_hosts = list(ssh_hosts)
        adapters.append(
            {
                "adapter": desc.adapter,
                "label": desc.label,
                "command": desc.command,
                "available": available,
                "version": None,
                "description": desc.description,
                "ssh_hosts": entry_hosts,
            }
        )
    return adapters


def _build_antigravity_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a subprocess env ensuring local ``agy`` uses its cached ``agy login`` session.

    Strips Gemini / Google / Antigravity API-key env vars inherited from Clea's ``.env``
    so ``agy`` never accidentally authenticates via API-key overrides.
    """
    base = dict(env) if env is not None else dict(os.environ)
    stripped_upper = {k.upper() for k in ANTIGRAVITY_STRIPPED_ENV_KEYS}
    return {k: v for k, v in base.items() if k.upper() not in stripped_upper}


def _sanitize_cli_flag_value(raw: Any, *, max_len: int = 256) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = _SESSION_ID_CONTROL_RE.sub("", raw).strip()
    if not cleaned or len(cleaned) > max_len or cleaned.startswith("-"):
        return None
    return cleaned


def _serialize_json_schema_arg(json_schema: dict[str, Any] | str | None) -> str | None:
    if json_schema is None:
        return None
    if isinstance(json_schema, dict):
        if not json_schema:
            return None
        return json.dumps(json_schema, separators=(",", ":"), ensure_ascii=False)
    if isinstance(json_schema, str):
        cleaned = _SESSION_ID_CONTROL_RE.sub("", json_schema).strip()
        if not cleaned or cleaned.startswith("-"):
            return None
        if not cleaned.startswith("{"):
            from clea.core.policy import is_protected_path

            if is_protected_path(cleaned):
                return None
        return cleaned
    return None


def build_antigravity_flags(
    permission_mode: str = "supervised",
    interaction_mode: str = "execute",
    resume_session_id: str | None = None,
    *,
    effort: str | None = None,
    model: str | None = None,
    json_schema: dict[str, Any] | str | None = None,
) -> list[str]:
    """Map Harness permission/interaction modes to safe ``agy`` CLI flags.

    ``--dangerously-skip-permissions`` is emitted exclusively when
    ``permission_mode == "full_access"`` and ``interaction_mode != "plan"``.
    """
    imode = str(interaction_mode or "execute").strip().lower()
    pmode = str(permission_mode or "supervised").strip().lower()

    if imode == "plan":
        flags = ["--mode", "plan", "--sandbox"]
    elif pmode == "full_access":
        flags = ["--mode", "auto", "--dangerously-skip-permissions"]
    elif pmode == "auto_safe":
        flags = ["--mode", "auto", "--sandbox"]
    elif pmode == "auto_workspace_edits":
        flags = ["--mode", "accept-edits", "--sandbox"]
    else:
        flags = ["--sandbox"]

    cleaned_effort = str(effort or "").strip().lower()
    if cleaned_effort in _VALID_ANTIGRAVITY_EFFORTS:
        flags.extend(["--effort", cleaned_effort])

    cleaned_model = _sanitize_cli_flag_value(model, max_len=128)
    if cleaned_model:
        flags.extend(["--model", cleaned_model])

    schema_arg = _serialize_json_schema_arg(json_schema)
    if schema_arg:
        flags.extend(["--json-schema", schema_arg])

    safe_resume = _sanitize_session_id(resume_session_id)
    if safe_resume:
        flags.extend(["--conversation", safe_resume])
    return flags


def map_claude_permission_mode(
    permission_mode: str = "supervised",
    *,
    interaction_mode: str = "execute",
) -> Literal["plan", "default", "acceptEdits", "bypassPermissions"]:
    """Map Harness (interaction_mode, permission_mode) to Claude Code ``--permission-mode``."""
    imode = str(interaction_mode or "execute").strip().lower()
    pmode = str(permission_mode or "supervised").strip().lower()
    if imode == "plan":
        return "plan"
    if pmode == "full_access":
        return "bypassPermissions"
    if pmode in {"auto_workspace_edits", "auto_safe"}:
        return "acceptEdits"
    return "default"


def map_gemini_approval_mode(
    permission_mode: str = "supervised",
    *,
    interaction_mode: str = "execute",
) -> Literal["plan", "default", "auto_edit", "yolo"]:
    """Map Harness (interaction_mode, permission_mode) to Gemini CLI ``--approval-mode``."""
    imode = str(interaction_mode or "execute").strip().lower()
    pmode = str(permission_mode or "supervised").strip().lower()
    if imode == "plan":
        return "plan"
    if pmode == "full_access":
        return "yolo"
    if pmode in {"auto_workspace_edits", "auto_safe"}:
        return "auto_edit"
    return "default"


def map_opencode_mode(
    permission_mode: str = "supervised",
    *,
    interaction_mode: str = "execute",
) -> tuple[list[str], dict[str, str]]:
    """Map Harness (interaction_mode, permission_mode) to OpenCode CLI flags + permission env."""
    imode = str(interaction_mode or "execute").strip().lower()
    pmode = str(permission_mode or "supervised").strip().lower()
    if imode == "plan":
        return (["--agent", "plan"], {"OPENCODE_PERMISSION": '{"*":"deny","read":"allow"}'})
    if pmode == "full_access":
        return (["--agent", "build"], {"OPENCODE_PERMISSION": '{"*":"allow"}'})
    if pmode == "auto_safe":
        return (
            ["--agent", "build"],
            {"OPENCODE_PERMISSION": '{"edit":"allow","bash":"allow","read":"allow"}'},
        )
    if pmode == "auto_workspace_edits":
        return (
            ["--agent", "build"],
            {"OPENCODE_PERMISSION": '{"edit":"allow","bash":"ask","read":"allow"}'},
        )
    return (["--agent", "build"], {"OPENCODE_PERMISSION": '{"*":"ask","read":"allow"}'})


def map_codex_sandbox_mode(
    permission_mode: str = "supervised",
    *,
    interaction_mode: str = "execute",
) -> Literal["read-only", "workspace-write"]:
    """Map Harness permission/interaction mode to Codex CLI ``--sandbox`` policy."""
    imode = str(interaction_mode or "execute").strip().lower()
    pmode = str(permission_mode or "supervised").strip().lower()
    if imode == "plan" or pmode in {"supervised", "plan", "read_only", "read-only"}:
        return "read-only"
    if pmode in {"auto_workspace_edits", "auto_safe", "full_access"}:
        return "workspace-write"
    return "read-only"


def _needs_safe_prompt_transport(prompt_text: str) -> bool:
    """Return True if *prompt_text* exceeds 2 KiB or contains shell-sensitive quotes / ``%``."""
    if len(prompt_text.encode("utf-8", errors="replace")) > SAFE_ARGV_PROMPT_MAX_BYTES:
        return True
    return any(ch in prompt_text for ch in ('"', "'", "%"))


def _extract_attachment_field(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def format_prompt_with_attachments(
    prompt: str,
    attachments: Sequence[Any] | None = None,
    *,
    max_total_chars: int = DEFAULT_ATTACHMENT_TOTAL_CHARS,
    max_preview_chars: int = DEFAULT_ATTACHMENT_PREVIEW_CHARS,
) -> str:
    """Format optional file attachments into a bounded preamble ahead of *prompt*."""
    base_prompt = prompt or ""
    if not attachments:
        return base_prompt

    total_cap = max(256, int(max_total_chars))
    preview_cap = max(128, int(max_preview_chars))
    sections: list[str] = ["[Attached Files]"]
    used_chars = len(sections[0])

    for idx, item in enumerate(attachments, start=1):
        raw_name = str(_extract_attachment_field(item, "name", "") or f"attachment-{idx}").strip()
        raw_path = _extract_attachment_field(item, "path", None)
        path_str = str(raw_path).strip() if raw_path else ""
        mime_type = str(
            _extract_attachment_field(item, "mime_type", "text/plain") or "text/plain"
        ).strip()
        raw_preview = _extract_attachment_field(item, "content_preview", None)
        preview_str = str(raw_preview) if isinstance(raw_preview, str) and raw_preview else ""

        header_lines = [f"- File {idx}: {raw_name} ({mime_type})"]
        if path_str:
            header_lines.append(f"  Path: {path_str}")
        header_block = "\n".join(header_lines)

        remaining = total_cap - used_chars
        if remaining <= len(header_block) + 32:
            omitted = len(attachments) - idx + 1
            sections.append(f"- ({omitted} additional attachment(s) omitted due to size budget)")
            break

        entry_parts = [header_block]
        used_chars += len(header_block) + 1

        if preview_str:
            avail_preview = min(preview_cap, max(0, total_cap - used_chars - 64))
            if avail_preview >= 32:
                clipped = preview_str[:avail_preview]
                truncated = len(preview_str) > avail_preview
                suffix = "\n... [preview truncated]" if truncated else ""
                preview_block = f"  Preview:\n  ```\n{clipped}{suffix}\n  ```"
                entry_parts.append(preview_block)
                used_chars += len(preview_block) + 1

        sections.append("\n".join(entry_parts))

    preamble = "\n".join(sections)
    if not base_prompt:
        return preamble
    return f"{preamble}\n\n[User Request]\n{base_prompt}"


def _sanitize_session_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = _SESSION_ID_CONTROL_RE.sub("", raw).strip()
    if not cleaned or len(cleaned) > 256:
        return None
    return cleaned


def _resolve_ssh_target(
    *,
    workspace_dir: str | Path | None = None,
    ssh_host: str | None = None,
    remote_path: str | None = None,
) -> tuple[str, str]:
    """Resolve validated ``(host, remote_path)`` for ``antigravity_ssh``."""
    if ssh_host is not None and str(ssh_host).strip():
        host = _validate_ssh_host(str(ssh_host))
        rpath = _validate_remote_path(remote_path) if remote_path else ""
        return (host, rpath)
    if workspace_dir is not None and is_ssh_workspace_uri(str(workspace_dir)):
        host, uri_rpath = parse_ssh_workspace_uri(str(workspace_dir))
        rpath = _validate_remote_path(remote_path) if remote_path else uri_rpath
        return (host, rpath)
    raise ValueError(
        "antigravity_ssh requires a valid ssh_host or ssh://<host>/<path> workspace_dir."
    )


def build_adapter_command(
    adapter: ExternalCliAdapterId,
    prompt: str,
    *,
    workspace_dir: str | Path | None = None,
    permission_mode: str = "supervised",
    interaction_mode: str = "execute",
    resume_session_id: str | None = None,
    attachments: Sequence[Any] | None = None,
    ssh_host: str | None = None,
    remote_path: str | None = None,
    single_turn: bool = False,
    effort: str | None = None,
    model: str | None = None,
    json_schema: dict[str, Any] | str | None = None,
    prompt_via_stdin: bool = False,
    prompt_file_path: str | Path | None = None,
) -> list[str]:
    """Build the logical argv list for an external headless CLI adapter."""
    if adapter not in EXTERNAL_CLI_ADAPTERS:
        raise ValueError(f"Unsupported external CLI adapter: {adapter!r}")

    effective_prompt = format_prompt_with_attachments(prompt, attachments)
    safe_resume = _sanitize_session_id(resume_session_id)

    if adapter == "antigravity":
        flags = build_antigravity_flags(
            permission_mode,
            interaction_mode,
            safe_resume,
            effort=effort,
            model=model,
            json_schema=json_schema,
        )
        if single_turn:
            return ["agy", "-p", effective_prompt, "--output-format", "stream-json", *flags]
        return ["agy", "--input-format", "stream-json", "--output-format", "stream-json", *flags]

    if adapter == "antigravity_ssh":
        host, rpath = _resolve_ssh_target(
            workspace_dir=workspace_dir,
            ssh_host=ssh_host,
            remote_path=remote_path,
        )
        flags = build_antigravity_flags(
            permission_mode,
            interaction_mode,
            safe_resume,
            effort=effort,
            model=model,
            json_schema=json_schema,
        )
        if single_turn:
            agy_tokens = ["agy", "-p", effective_prompt, "--output-format", "stream-json", *flags]
        else:
            agy_tokens = [
                "agy",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                *flags,
            ]
        agy_cmd = " ".join(shlex.quote(tok) for tok in agy_tokens)
        if rpath == "~":
            cd_prefix = 'cd "$HOME" && '
        elif rpath.startswith("~/"):
            cd_prefix = f'cd "$HOME"/{shlex.quote(rpath[2:])} && '
        elif rpath:
            cd_prefix = f"cd {shlex.quote(rpath)} && "
        else:
            cd_prefix = ""
        remote_cmd = f"{cd_prefix}{agy_cmd}"
        return [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            "--",
            host,
            remote_cmd,
        ]

    if adapter == "claude_code":
        claude_perm = map_claude_permission_mode(
            permission_mode,
            interaction_mode=interaction_mode,
        )
        cmd = ["claude", "-p"]
        if not prompt_via_stdin:
            cmd.append(effective_prompt)
        cmd.extend(
            [
                "--output-format",
                "stream-json",
                "--verbose",
                "--include-partial-messages",
                "--permission-mode",
                claude_perm,
            ]
        )
        if safe_resume:
            cmd.extend(["--resume", safe_resume])
        return cmd

    if adapter == "codex":
        sandbox_mode = map_codex_sandbox_mode(
            permission_mode,
            interaction_mode=interaction_mode,
        )
        ws_str = str(workspace_dir) if workspace_dir is not None else str(Path.cwd())
        imode = str(interaction_mode or "execute").strip().lower()
        pmode = str(permission_mode or "supervised").strip().lower()
        # Map full_access safely: preserve workspace-write sandbox + --full-auto
        # (never emit --sandbox danger-full-access).
        extra_codex_flags = ["--full-auto"] if (pmode == "full_access" and imode != "plan") else []
        prompt_arg = "-" if prompt_via_stdin else effective_prompt
        if safe_resume:
            return [
                "codex",
                "exec",
                "resume",
                safe_resume,
                "--json",
                "-C",
                ws_str,
                "--sandbox",
                sandbox_mode,
                *extra_codex_flags,
                prompt_arg,
            ]
        return [
            "codex",
            "exec",
            "--json",
            "-C",
            ws_str,
            "--sandbox",
            sandbox_mode,
            *extra_codex_flags,
            prompt_arg,
        ]

    if adapter == "gemini_cli":
        approval_mode = map_gemini_approval_mode(
            permission_mode,
            interaction_mode=interaction_mode,
        )
        cmd = ["gemini"]
        if safe_resume:
            cmd.extend(["--resume", safe_resume])
        cmd.extend(["--approval-mode", approval_mode])
        if not prompt_via_stdin:
            cmd.extend(["-p", effective_prompt])
        cmd.extend(["--output-format", "stream-json"])
        return cmd

    if adapter == "opencode":
        oc_flags, _oc_env = map_opencode_mode(
            permission_mode,
            interaction_mode=interaction_mode,
        )
        cmd = ["opencode", "run", "--format", "json", *oc_flags]
        if safe_resume:
            cmd.extend(["--session", safe_resume])
        if prompt_file_path is not None:
            cmd.extend(
                [
                    "--file",
                    str(prompt_file_path),
                    "Follow the instructions in the attached prompt file.",
                ]
            )
        else:
            cmd.append(effective_prompt)
        return cmd

    raise ValueError(f"Unsupported external CLI adapter: {adapter!r}")


def _resolve_npm_cmd_shim(
    shim_path: Path,
    *,
    which: WhichFn | None = None,
) -> list[str] | None:
    """Resolve an npm-generated Windows ``.cmd`` shim directly to ``[node, script.js]``.

    Bypassing ``cmd.exe`` completely avoids batch metacharacter parsing and the
    8191-character command-line limit when passing rich prompts.
    """
    if shim_path.suffix.lower() != ".cmd" or not shim_path.is_file():
        return None
    try:
        content = shim_path.read_bytes()[:4096].decode("utf-8", errors="replace")
    except OSError:
        return None
    match = _NPM_SHIM_SCRIPT_RE.search(content)
    if match is None:
        return None
    rel_script = match.group(1).lstrip("\\/")
    shim_dir = shim_path.parent.resolve()
    try:
        target_script = (shim_dir / rel_script).resolve()
        target_script.relative_to(shim_dir)
    except (OSError, ValueError):
        return None
    if not target_script.is_file():
        return None
    local_node = shim_dir / "node.exe"
    if local_node.is_file():
        node_exe: str | None = str(local_node)
    else:
        finder = which if which is not None else shutil.which
        node_exe = finder("node")
    if not node_exe:
        return None
    return [node_exe, str(target_script)]


def _sanitize_cmd_batch_arg(arg: str) -> str:
    """Neutralize ``cmd.exe`` command-injection metacharacters for ``.cmd``/``.bat`` fallback."""
    cleaned = (
        arg.replace("\x00", "")
        .replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("%", "%%")
        .replace('"', "'")
    )
    # When list2cmdline leaves an argument unquoted (no whitespace), cmd.exe parses
    # metacharacters twice: once on the outer /c invocation and once on batch %* expansion.
    if cleaned and not any(ch in cleaned for ch in (" ", "\t")):
        cleaned = cleaned.replace("^", "^^^^")
        for ch in ("&", "|", "<", ">", "(", ")", "!"):
            cleaned = cleaned.replace(ch, f"^^^{ch}")
    return cleaned


def _windows_short_path(path_str: str) -> str:
    """Return 8.3 short path on Windows so ``cmd /s /c`` avoids space quoting bugs."""
    if sys.platform != "win32" or " " not in path_str:
        return path_str
    try:
        import ctypes

        buf_len = 1024
        buf = ctypes.create_unicode_buffer(buf_len)
        res = ctypes.windll.kernel32.GetShortPathNameW(path_str, buf, buf_len)
        if 0 < res < buf_len and buf.value:
            return buf.value
    except Exception:
        pass
    return path_str


def resolve_spawn_command(
    argv: Sequence[str],
    *,
    which: WhichFn | None = None,
    platform: str | None = None,
) -> tuple[str, list[str]]:
    """Resolve logical *argv* into ``(program, args)`` safe for ``create_subprocess_exec``.

    On Windows:
    - ``.exe`` binaries execute directly without ``cmd.exe``.
    - Standard npm ``.cmd`` shims resolve directly to ``node.exe <script.js> ...`` when
      present on disk, eliminating ``cmd.exe`` parsing completely.
    - Generic ``.cmd``/``.bat`` shims invoke ``cmd.exe /d /s /c <shim> <sanitized_args>``
      with ``shell=False`` and metacharacter neutralization.
    """
    if not argv:
        raise ValueError("argv must not be empty.")
    plat = platform if platform is not None else sys.platform
    raw_prog = str(argv[0])
    rest = [str(a) for a in argv[1:]]

    resolved = (
        raw_prog
        if (os.path.isabs(raw_prog) and Path(raw_prog).is_file())
        else resolve_cli_executable(raw_prog, which=which, platform=plat)
    )
    if resolved is None:
        raise FileNotFoundError(f"CLI executable '{raw_prog}' was not found on PATH.")

    if plat == "win32" and Path(resolved).suffix.lower() in {".cmd", ".bat"}:
        npm_direct = _resolve_npm_cmd_shim(Path(resolved), which=which)
        if npm_direct is not None:
            return (npm_direct[0], [*npm_direct[1:], *rest])
        cmd_exe = os.environ.get("COMSPEC") or "cmd.exe"
        safe_exe = _windows_short_path(resolved) if Path(resolved).is_file() else resolved
        sanitized_rest = [_sanitize_cmd_batch_arg(a) for a in rest]
        return (cmd_exe, ["/d", "/s", "/c", safe_exe, *sanitized_rest])

    return (resolved, rest)


async def iter_stream_lines(
    stream: asyncio.StreamReader,
    *,
    chunk_size: int = DEFAULT_STREAM_CHUNK_BYTES,
    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
) -> AsyncIterator[str]:
    """Yield decoded lines from *stream* with bounded overflow diagnostics on >8 MiB lines."""
    buf = bytearray()
    discarding_overflow = False
    overflow_bytes = 0
    read_size = max(1024, int(chunk_size))
    line_cap = max(4096, int(max_line_bytes))

    while True:
        chunk = await stream.read(read_size)
        if not chunk:
            if discarding_overflow:
                yield (
                    f"{NDJSON_LINE_OVERFLOW_SENTINEL}"
                    f"dropped_bytes={overflow_bytes}:limit={line_cap}"
                )
            elif buf:
                raw_tail = bytes(buf).rstrip(b"\r")
                yield raw_tail.decode("utf-8", errors="replace")
            break

        start = 0
        while True:
            nl_idx = chunk.find(b"\n", start)
            if nl_idx == -1:
                piece = chunk[start:]
                if discarding_overflow:
                    overflow_bytes += len(piece)
                elif len(buf) + len(piece) > line_cap:
                    overflow_bytes = len(buf) + len(piece)
                    buf.clear()
                    discarding_overflow = True
                else:
                    buf.extend(piece)
                break

            piece = chunk[start:nl_idx]
            start = nl_idx + 1
            if discarding_overflow:
                overflow_bytes += len(piece)
                dropped = overflow_bytes
                discarding_overflow = False
                overflow_bytes = 0
                buf.clear()
                yield f"{NDJSON_LINE_OVERFLOW_SENTINEL}dropped_bytes={dropped}:limit={line_cap}"
                continue

            if len(buf) + len(piece) > line_cap:
                dropped = len(buf) + len(piece)
                buf.clear()
                yield f"{NDJSON_LINE_OVERFLOW_SENTINEL}dropped_bytes={dropped}:limit={line_cap}"
            else:
                if buf:
                    buf.extend(piece)
                    raw_line = bytes(buf).rstrip(b"\r")
                    buf.clear()
                else:
                    raw_line = piece.rstrip(b"\r")
                yield raw_line.decode("utf-8", errors="replace")


async def terminate_process_tree(
    proc: asyncio.subprocess.Process,
    *,
    grace_seconds: float = DEFAULT_TERMINATE_GRACE_S,
    platform: str | None = None,
    spawn_process: SpawnProcessFn | None = None,
    job_object: WindowsJobObject | None = None,
) -> None:
    """Terminate *proc* cleanly and kill its entire Windows process tree without leaking children.

    On Windows, closes *job_object* (if any) and invokes ``taskkill /PID <pid> /T /F``
    BEFORE ``proc.terminate()`` so descendant processes and inherited stdout/stderr pipes
    are torn down while the parent PID is still alive in the process tree.
    """
    if job_object is not None:
        job_object.close()

    if proc.returncode is not None:
        return

    plat = platform if platform is not None else sys.platform
    pid = getattr(proc, "pid", None)

    if plat == "win32":
        if isinstance(pid, int) and pid > 0:
            spawner = spawn_process if spawn_process is not None else create_subprocess_hidden
            try:
                killer = await spawner(
                    "taskkill",
                    "/PID",
                    str(pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    stdin=asyncio.subprocess.DEVNULL,
                )
                with contextlib.suppress(TimeoutError, Exception):
                    await asyncio.wait_for(killer.wait(), timeout=3.0)
            except Exception as exc:
                logger.debug("taskkill failed for PID %s: %s", pid, exc)

        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=max(0.01, float(grace_seconds)))
                return
            except (TimeoutError, Exception):
                pass

        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(TimeoutError, Exception):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
        return

    with contextlib.suppress(ProcessLookupError, OSError):
        proc.terminate()

    try:
        await asyncio.wait_for(proc.wait(), timeout=max(0.01, float(grace_seconds)))
        return
    except TimeoutError:
        pass
    except Exception:
        pass

    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(TimeoutError, Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)


def _as_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _stringify_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
                elif item.get("content") is not None:
                    parts.append(_stringify_content(item.get("content")))
        return "".join(parts)
    if isinstance(content, Mapping):
        if isinstance(content.get("text"), str):
            return str(content["text"])
        if isinstance(content.get("message"), str):
            return str(content["message"])
    return json.dumps(content, default=str)


def _sanitize_args_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        sanitized = _sanitize_audit_value(dict(raw))
        return sanitized if isinstance(sanitized, dict) else {}
    if raw is None:
        return {}
    return {"value": _sanitize_audit_value(raw)}


class CliStreamParser:
    """Stateful NDJSON/JSONL stream normalizer for external headless CLI adapters."""

    def __init__(
        self,
        adapter: ExternalCliAdapterId,
        callbacks: CliRunCallbacks | None = None,
        *,
        on_turn_result: Callable[[int, str], Awaitable[None] | None] | None = None,
    ) -> None:
        self.adapter: ExternalCliAdapterId = adapter
        self._cb = callbacks or CliRunCallbacks()
        self._on_turn_result = on_turn_result
        self.session_id: str | None = None
        self.error: str | None = None
        self.tool_events_count: int = 0
        self.turns_completed: int = 0
        self.overflow_lines_dropped: int = 0
        self.usage = CliUsage()

        self._text_parts: list[str] = []
        self._claude_turn_streamed: bool = False
        self._claude_started_tool_ids: set[str] = set()
        self._tool_name_by_call_id: dict[str, str] = {}
        self._codex_text_by_item: dict[str, str] = {}
        self._codex_cmd_out_by_item: dict[str, str] = {}
        self._opencode_text_by_part: dict[str, str] = {}
        self._gemini_streamed_deltas: bool = False
        self._agy_turn_streamed: bool = False
        self._agy_seen_steps: set[str] = set()
        self._agy_prev_cum_usage = CliUsage()
        self._usage_emitted: bool = False
        self._pending_usage: CliUsage | None = None

    @property
    def final_text(self) -> str:
        return _sanitize_audit_string("".join(self._text_parts)).strip()

    async def _invoke(self, fn: Callable[..., Any] | None, *args: Any) -> None:
        if fn is None:
            return
        res = fn(*args)
        if inspect.isawaitable(res):
            await res

    async def _emit_session_id(self, raw_sid: Any) -> None:
        sid = _sanitize_session_id(raw_sid)
        if sid is None or sid == self.session_id:
            return
        self.session_id = sid
        await self._invoke(self._cb.on_session_id, sid)

    async def _emit_text_delta(self, text: str) -> None:
        if not text:
            return
        safe = _sanitize_audit_string(text)
        self._text_parts.append(safe)
        await self._invoke(self._cb.on_text_delta, safe)

    async def _emit_tool_event(self, event: CliToolEvent) -> None:
        safe_event = CliToolEvent(
            phase=event.phase,
            tool_name=_sanitize_audit_string(event.tool_name or "tool"),
            call_id=_sanitize_session_id(event.call_id) if event.call_id else None,
            title=_sanitize_audit_string(event.title or event.tool_name or "tool"),
            arguments=_sanitize_args_dict(event.arguments),
            output=_sanitize_audit_string(event.output or ""),
            is_error=bool(event.is_error),
            raw_type=str(event.raw_type or ""),
        )
        if safe_event.call_id and safe_event.tool_name:
            self._tool_name_by_call_id[safe_event.call_id] = safe_event.tool_name
        self.tool_events_count += 1
        await self._invoke(self._cb.on_tool_event, safe_event)

    async def _emit_command_output(self, stream: OutputStream, chunk: str) -> None:
        if not chunk:
            return
        safe = _sanitize_audit_string(chunk)
        await self._invoke(self._cb.on_command_output, stream, safe)

    async def _emit_usage(self, usage: CliUsage, *, accumulate: bool = True) -> None:
        if not usage.has_tokens() and usage.total_cost_usd is None:
            return
        if accumulate:
            self.usage.input_tokens += usage.input_tokens
            self.usage.output_tokens += usage.output_tokens
            self.usage.cache_read_tokens += usage.cache_read_tokens
            self.usage.cache_write_tokens += usage.cache_write_tokens
            if usage.total_cost_usd is not None:
                self.usage.total_cost_usd = (
                    self.usage.total_cost_usd or 0.0
                ) + usage.total_cost_usd
        else:
            self.usage = CliUsage(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cache_write_tokens=usage.cache_write_tokens,
                total_cost_usd=usage.total_cost_usd,
            )
        self._usage_emitted = True
        await self._invoke(self._cb.on_usage, usage)

    async def feed_line(self, line: str) -> None:
        """Parse one stdout line emitted by the configured CLI adapter."""
        stripped = line.strip()
        if not stripped:
            return

        if stripped.startswith(NDJSON_LINE_OVERFLOW_SENTINEL):
            detail = stripped[len(NDJSON_LINE_OVERFLOW_SENTINEL) :].strip()
            self.overflow_lines_dropped += 1
            logger.warning(
                "CLI adapter '%s' emitted oversized NDJSON line (%s); dropped cleanly.",
                self.adapter,
                detail,
            )
            await self._emit_command_output(
                "stderr",
                f"[warning] Dropped oversized CLI stream line ({detail}).\n",
            )
            return

        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            await self._handle_plain_text_line(line)
            return

        if not isinstance(parsed, dict):
            await self._handle_plain_text_line(line)
            return

        if self.adapter in ANTIGRAVITY_CLI_ADAPTERS:
            await self._parse_antigravity(parsed)
        elif self.adapter == "claude_code":
            await self._parse_claude(parsed)
        elif self.adapter == "codex":
            await self._parse_codex(parsed)
        elif self.adapter == "gemini_cli":
            await self._parse_gemini(parsed)
        elif self.adapter == "opencode":
            await self._parse_opencode(parsed)

    async def finalize(self) -> None:
        """Flush any deferred fallback usage collected when no terminal summary event arrived."""
        if not self._usage_emitted and self._pending_usage is not None:
            await self._emit_usage(self._pending_usage, accumulate=False)
            self._pending_usage = None

    async def _handle_plain_text_line(self, line: str) -> None:
        await self._emit_command_output("stdout", f"{line}\n")
        if self.adapter == "opencode":
            await self._emit_text_delta(f"{line}\n")

    # ------------------------------------------------------------------ antigravity

    async def _parse_antigravity(self, obj: dict[str, Any]) -> None:
        ev_name = str(obj.get("event") or obj.get("type") or "").strip().lower()
        top_sid = obj.get("conversation_id") or obj.get("session_id")
        if top_sid:
            await self._emit_session_id(top_sid)

        if ev_name == "init":
            init_obj = obj.get("init") if isinstance(obj.get("init"), dict) else {}
            init_sid = init_obj.get("conversation_id") or init_obj.get("session_id")
            if init_sid:
                await self._emit_session_id(init_sid)
            return

        if ev_name == "step_update":
            su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else obj
            su_sid = su.get("conversation_id") or su.get("session_id")
            if su_sid:
                await self._emit_session_id(su_sid)

            text_delta = su.get("text_delta")
            if isinstance(text_delta, str) and text_delta:
                self._agy_turn_streamed = True
                await self._emit_text_delta(text_delta)

            step_type = str(su.get("step_type") or "").strip().lower()
            state = str(su.get("state") or "").strip().upper()
            tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            tool_name_raw = tool_info.get("name") or su.get("tool_name") or ""
            if step_type == "tool" or tool_info or tool_name_raw:
                step_index = su.get("step_index")
                turn_num = self.turns_completed + 1
                if step_index is not None:
                    call_id: str | None = f"t{turn_num}-step-{step_index}"
                else:
                    raw_cid = str(su.get("call_id") or tool_info.get("id") or "").strip()
                    call_id = f"t{turn_num}-{raw_cid}" if raw_cid else None
                tool_name = str(tool_name_raw or "tool")
                params = (
                    tool_info.get("parameters")
                    or tool_info.get("arguments")
                    or tool_info.get("input")
                    or su.get("parameters")
                    or {}
                )
                err_obj = tool_info.get("error")
                is_err = state == "ERROR" or bool(err_obj)
                if err_obj:
                    err_val = err_obj.get("message") if isinstance(err_obj, dict) else err_obj
                    out_str = _stringify_content(err_val)
                else:
                    raw_out = (
                        tool_info.get("output")
                        if tool_info.get("output") is not None
                        else su.get("output")
                    )
                    out_str = _stringify_content(raw_out)
                seen = call_id is not None and call_id in self._agy_seen_steps
                if call_id is not None:
                    self._agy_seen_steps.add(call_id)
                if is_err:
                    phase: Literal["started", "updated", "completed", "error"] = "error"
                elif state == "DONE":
                    phase = "completed"
                elif seen:
                    phase = "updated"
                else:
                    phase = "started"
                await self._emit_tool_event(
                    CliToolEvent(
                        phase=phase,
                        tool_name=tool_name,
                        call_id=call_id,
                        title=tool_name,
                        arguments=params if isinstance(params, dict) else {"value": params},
                        output=out_str,
                        is_error=is_err,
                        raw_type="step_update.tool",
                    )
                )
            return

        if ev_name == "result":
            res = obj.get("result") if isinstance(obj.get("result"), dict) else obj
            res_sid = res.get("conversation_id") or res.get("session_id")
            if res_sid:
                await self._emit_session_id(res_sid)

            status = str(res.get("status") or "").strip().upper()
            err_raw = res.get("error")
            has_err = (status not in ("SUCCESS", "")) or bool(err_raw)
            if has_err:
                err_text = (
                    _stringify_content(err_raw)
                    if err_raw
                    else f"Antigravity CLI returned status {status}."
                )
                self.error = _sanitize_audit_string(err_text)
            else:
                resp_text = res.get("response")
                if isinstance(resp_text, str) and resp_text and not self._agy_turn_streamed:
                    await self._emit_text_delta(resp_text)

            self._agy_turn_streamed = False

            usage_raw = res.get("usage")
            if isinstance(usage_raw, dict):
                cum_in = _as_int(usage_raw.get("input_tokens"))
                cum_out = _as_int(usage_raw.get("output_tokens"))
                cum_cache = _as_int(usage_raw.get("cache_read_tokens"))
                prev = self._agy_prev_cum_usage
                delta_in = cum_in - prev.input_tokens if cum_in >= prev.input_tokens else cum_in
                delta_out = (
                    cum_out - prev.output_tokens if cum_out >= prev.output_tokens else cum_out
                )
                delta_cache = (
                    cum_cache - prev.cache_read_tokens
                    if cum_cache >= prev.cache_read_tokens
                    else cum_cache
                )
                self._agy_prev_cum_usage = CliUsage(
                    input_tokens=cum_in,
                    output_tokens=cum_out,
                    cache_read_tokens=cum_cache,
                )
                await self._emit_usage(
                    CliUsage(
                        input_tokens=delta_in,
                        output_tokens=delta_out,
                        cache_read_tokens=delta_cache,
                    ),
                    accumulate=True,
                )

            self.turns_completed += 1
            effective_status = status or ("ERROR" if has_err else "SUCCESS")
            await self._invoke(
                self._cb.on_turn_complete,
                self.turns_completed,
                effective_status,
            )
            await self._invoke(
                self._on_turn_result,
                self.turns_completed,
                effective_status,
            )
            return

        if ev_name == "error":
            err_msg = _stringify_content(
                obj.get("error") or obj.get("message") or "Antigravity CLI error"
            )
            self.error = _sanitize_audit_string(err_msg)

    # ------------------------------------------------------------------ claude_code

    async def _parse_claude(self, obj: dict[str, Any]) -> None:
        ev_type = str(obj.get("type") or "").strip().lower()
        if obj.get("session_id"):
            await self._emit_session_id(obj.get("session_id"))

        if ev_type == "system":
            return

        if ev_type == "stream_event":
            inner = obj.get("event")
            if isinstance(inner, dict):
                await self._parse_claude_stream_event(inner)
            return

        if ev_type == "content_block_delta":
            await self._parse_claude_stream_event(obj)
            return

        if ev_type == "assistant":
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
            content = msg.get("content")
            if isinstance(content, list):
                text_chunks: list[str] = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = str(block.get("type") or "").lower()
                    if btype == "text":
                        txt = block.get("text")
                        if isinstance(txt, str) and txt:
                            text_chunks.append(txt)
                    elif btype == "tool_use":
                        call_id = block.get("id")
                        tool_name = str(block.get("name") or "tool")
                        args = block.get("input") if isinstance(block.get("input"), dict) else {}
                        already_started = (
                            isinstance(call_id, str) and call_id in self._claude_started_tool_ids
                        )
                        if isinstance(call_id, str):
                            self._claude_started_tool_ids.add(call_id)
                        await self._emit_tool_event(
                            CliToolEvent(
                                phase="updated" if already_started else "started",
                                tool_name=tool_name,
                                call_id=str(call_id) if call_id else None,
                                title=tool_name,
                                arguments=args,
                                raw_type="assistant.tool_use",
                            )
                        )
                if text_chunks and not self._claude_turn_streamed:
                    await self._emit_text_delta("".join(text_chunks))
            elif isinstance(content, str) and content and not self._claude_turn_streamed:
                await self._emit_text_delta(content)

            # Reset per-message streaming flag after full assistant message arrives.
            self._claude_turn_streamed = False

            usage_raw = msg.get("usage")
            if isinstance(usage_raw, dict):
                self._pending_usage = self._extract_claude_usage(usage_raw, cost=None)
            return

        if ev_type == "user":
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if str(block.get("type") or "").lower() != "tool_result":
                        continue
                    call_id = str(block.get("tool_use_id") or block.get("id") or "")
                    tool_name = self._tool_name_by_call_id.get(call_id, "tool")
                    is_err = bool(block.get("is_error", False))
                    out_text = _stringify_content(block.get("content"))
                    await self._emit_tool_event(
                        CliToolEvent(
                            phase="error" if is_err else "completed",
                            tool_name=tool_name,
                            call_id=call_id or None,
                            title=tool_name,
                            output=out_text,
                            is_error=is_err,
                            raw_type="user.tool_result",
                        )
                    )
            return

        if ev_type == "result":
            is_err = bool(obj.get("is_error", False))
            res_text = obj.get("result")
            if isinstance(res_text, str) and res_text:
                if is_err:
                    self.error = _sanitize_audit_string(res_text)
                elif not self._text_parts:
                    await self._emit_text_delta(res_text)
            elif is_err:
                err_val = obj.get("error") or obj.get("subtype") or "Claude Code returned an error."
                self.error = _sanitize_audit_string(_stringify_content(err_val))

            usage_raw = obj.get("usage")
            cost = _as_float(obj.get("total_cost_usd") or obj.get("cost_usd"))
            if isinstance(usage_raw, dict):
                usage = self._extract_claude_usage(usage_raw, cost=cost)
                await self._emit_usage(usage, accumulate=False)
                self._pending_usage = None
            elif cost is not None:
                await self._emit_usage(CliUsage(total_cost_usd=cost), accumulate=False)
            return

        if ev_type == "error":
            err_msg = _stringify_content(
                obj.get("error") or obj.get("message") or "Claude CLI error"
            )
            self.error = _sanitize_audit_string(err_msg)

    async def _parse_claude_stream_event(self, event: dict[str, Any]) -> None:
        inner_type = str(event.get("type") or "").strip().lower()
        if inner_type == "content_block_delta":
            delta = event.get("delta")
            if isinstance(delta, dict):
                dtype = str(delta.get("type") or "").lower()
                if (
                    dtype in ("text_delta", "")
                    and isinstance(delta.get("text"), str)
                    and delta["text"]
                ):
                    self._claude_turn_streamed = True
                    await self._emit_text_delta(delta["text"])
        elif inner_type == "content_block_start":
            cb = event.get("content_block")
            if isinstance(cb, dict) and str(cb.get("type") or "").lower() == "tool_use":
                call_id = cb.get("id")
                tool_name = str(cb.get("name") or "tool")
                if isinstance(call_id, str):
                    self._claude_started_tool_ids.add(call_id)
                await self._emit_tool_event(
                    CliToolEvent(
                        phase="started",
                        tool_name=tool_name,
                        call_id=str(call_id) if call_id else None,
                        title=tool_name,
                        arguments=cb.get("input") if isinstance(cb.get("input"), dict) else {},
                        raw_type="stream_event.tool_use",
                    )
                )

    @staticmethod
    def _extract_claude_usage(raw: dict[str, Any], *, cost: float | None) -> CliUsage:
        return CliUsage(
            input_tokens=_as_int(raw.get("input_tokens")),
            output_tokens=_as_int(raw.get("output_tokens")),
            cache_read_tokens=_as_int(raw.get("cache_read_input_tokens")),
            cache_write_tokens=_as_int(raw.get("cache_creation_input_tokens")),
            total_cost_usd=cost,
        )

    # ------------------------------------------------------------------ codex

    async def _parse_codex(self, obj: dict[str, Any]) -> None:
        ev_type = str(obj.get("type") or "").strip().lower()
        if obj.get("thread_id") or obj.get("session_id"):
            await self._emit_session_id(obj.get("thread_id") or obj.get("session_id"))

        if ev_type in ("thread.started", "session.started"):
            return

        if ev_type in ("item.started", "item.updated", "item.completed"):
            phase_map: dict[str, Literal["started", "updated", "completed"]] = {
                "item.started": "started",
                "item.updated": "updated",
                "item.completed": "completed",
            }
            phase = phase_map[ev_type]
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            item_type = str(item.get("type") or "").strip().lower()
            item_id = str(item.get("id") or f"codex-{item_type}")

            if item_type in ("agent_message", "assistant_message", "message"):
                role = str(item.get("role") or "assistant").lower()
                if role == "user":
                    return
                delta_field = (
                    obj.get("delta") if isinstance(obj.get("delta"), str) else item.get("delta")
                )
                if isinstance(delta_field, str) and delta_field:
                    self._codex_text_by_item[item_id] = (
                        self._codex_text_by_item.get(item_id, "") + delta_field
                    )
                    await self._emit_text_delta(delta_field)
                    return
                full_text = _stringify_content(
                    item.get("text") if item.get("text") is not None else item.get("content")
                )
                prev = self._codex_text_by_item.get(item_id, "")
                if full_text and full_text != prev:
                    delta = full_text[len(prev) :] if full_text.startswith(prev) else full_text
                    self._codex_text_by_item[item_id] = full_text
                    if delta:
                        await self._emit_text_delta(delta)
                return

            if item_type == "command_execution":
                command = str(item.get("command") or "")
                agg_out = str(item.get("aggregated_output") or item.get("output") or "")
                prev_out = self._codex_cmd_out_by_item.get(item_id, "")
                if agg_out and agg_out != prev_out:
                    out_delta = (
                        agg_out[len(prev_out) :] if agg_out.startswith(prev_out) else agg_out
                    )
                    self._codex_cmd_out_by_item[item_id] = agg_out
                    if out_delta:
                        await self._emit_command_output("stdout", out_delta)
                exit_code = item.get("exit_code")
                status = str(item.get("status") or "").lower()
                is_err = status in ("failed", "error") or (exit_code is not None and exit_code != 0)
                effective_phase: Literal["started", "updated", "completed", "error"] = (
                    "error" if is_err else phase
                )
                await self._emit_tool_event(
                    CliToolEvent(
                        phase=effective_phase,
                        tool_name="command_execution",
                        call_id=item_id,
                        title=command or "command_execution",
                        arguments={"command": command} if command else {},
                        output=agg_out,
                        is_error=is_err,
                        raw_type=ev_type,
                    )
                )
                return

            if item_type == "error":
                msg = _stringify_content(
                    item.get("message") or item.get("text") or "Codex item error"
                )
                self.error = _sanitize_audit_string(msg)
                return

            if item_type and item_type != "reasoning":
                tool_name = str(item.get("tool") or item.get("name") or item_type)
                status = str(item.get("status") or "").lower()
                is_err = status in ("failed", "error") or bool(item.get("error"))
                args_raw = item.get("arguments") or item.get("input") or item.get("changes") or {}
                out_raw = item.get("result") or item.get("output") or item.get("error") or ""
                await self._emit_tool_event(
                    CliToolEvent(
                        phase="error" if is_err else phase,
                        tool_name=tool_name,
                        call_id=item_id,
                        title=tool_name,
                        arguments=args_raw if isinstance(args_raw, dict) else {"value": args_raw},
                        output=_stringify_content(out_raw),
                        is_error=is_err,
                        raw_type=ev_type,
                    )
                )
            return

        if ev_type == "turn.completed":
            usage_raw = obj.get("usage")
            if isinstance(usage_raw, dict):
                usage = CliUsage(
                    input_tokens=_as_int(usage_raw.get("input_tokens")),
                    output_tokens=_as_int(usage_raw.get("output_tokens")),
                    cache_read_tokens=_as_int(
                        usage_raw.get("cached_input_tokens") or usage_raw.get("cache_read_tokens")
                    ),
                )
                await self._emit_usage(usage, accumulate=True)
            return

        if ev_type in ("error", "turn.failed"):
            err_msg = _stringify_content(obj.get("error") or obj.get("message") or "Codex error")
            self.error = _sanitize_audit_string(err_msg)

    # ------------------------------------------------------------------ gemini_cli

    async def _parse_gemini(self, obj: dict[str, Any]) -> None:
        ev_type = str(obj.get("type") or "").strip().lower()
        if obj.get("session_id"):
            await self._emit_session_id(obj.get("session_id"))

        if ev_type == "init":
            return

        if ev_type == "message":
            role = str(obj.get("role") or "").strip().lower()
            if role == "user":
                return
            is_delta = bool(obj.get("delta", False))
            content = _stringify_content(
                obj.get("content") if obj.get("content") is not None else obj.get("text")
            )
            if not content:
                return
            if is_delta:
                self._gemini_streamed_deltas = True
                await self._emit_text_delta(content)
            elif not self._gemini_streamed_deltas:
                await self._emit_text_delta(content)
            return

        if ev_type == "tool_use":
            tool_name = str(obj.get("tool_name") or obj.get("name") or "tool")
            call_id = str(obj.get("tool_id") or obj.get("id") or "") or None
            params = obj.get("parameters") or obj.get("arguments") or obj.get("input") or {}
            await self._emit_tool_event(
                CliToolEvent(
                    phase="started",
                    tool_name=tool_name,
                    call_id=call_id,
                    title=tool_name,
                    arguments=params if isinstance(params, dict) else {"value": params},
                    raw_type="tool_use",
                )
            )
            return

        if ev_type == "tool_result":
            call_id = str(obj.get("tool_id") or obj.get("id") or "") or None
            tool_name = str(
                obj.get("tool_name")
                or (self._tool_name_by_call_id.get(call_id, "") if call_id else "")
                or "tool"
            )
            status = str(obj.get("status") or "").strip().lower()
            is_err = bool(obj.get("is_error", False)) or status in ("error", "failed")
            output = _stringify_content(
                obj.get("output")
                if obj.get("output") is not None
                else obj.get("result") or obj.get("error")
            )
            await self._emit_tool_event(
                CliToolEvent(
                    phase="error" if is_err else "completed",
                    tool_name=tool_name,
                    call_id=call_id,
                    title=tool_name,
                    output=output,
                    is_error=is_err,
                    raw_type="tool_result",
                )
            )
            return

        if ev_type == "result":
            status = str(obj.get("status") or "").strip().lower()
            if status in ("error", "failed"):
                err_val = obj.get("error") or obj.get("message") or "Gemini CLI reported failure."
                self.error = _sanitize_audit_string(_stringify_content(err_val))
            resp_text = obj.get("response") or obj.get("text")
            if isinstance(resp_text, str) and resp_text and not self._text_parts:
                await self._emit_text_delta(resp_text)
            stats = obj.get("stats") or obj.get("usage")
            if isinstance(stats, dict):
                usage = self._extract_gemini_usage(stats)
                if usage.has_tokens():
                    await self._emit_usage(usage, accumulate=False)
            return

        if ev_type == "error":
            severity = str(obj.get("severity") or "error").strip().lower()
            msg = _stringify_content(obj.get("message") or obj.get("error") or "Gemini CLI error")
            if severity == "warning":
                await self._emit_command_output("stderr", f"[warning] {msg}\n")
            else:
                self.error = _sanitize_audit_string(msg)

    @staticmethod
    def _extract_gemini_usage(stats: dict[str, Any]) -> CliUsage:
        in_tok = _as_int(stats.get("input_tokens") or stats.get("prompt_tokens"))
        out_tok = _as_int(stats.get("output_tokens") or stats.get("candidates_tokens"))
        cached = _as_int(stats.get("cached") or stats.get("cache_read_tokens"))
        if in_tok == 0 and out_tok == 0 and isinstance(stats.get("models"), dict):
            for model_info in stats["models"].values():
                if not isinstance(model_info, dict):
                    continue
                tokens = model_info.get("tokens")
                if not isinstance(tokens, dict):
                    continue
                in_tok += _as_int(tokens.get("input") or tokens.get("prompt"))
                out_tok += _as_int(tokens.get("candidates") or tokens.get("output"))
                cached += _as_int(tokens.get("cached"))
        return CliUsage(input_tokens=in_tok, output_tokens=out_tok, cache_read_tokens=cached)

    # ------------------------------------------------------------------ opencode

    async def _parse_opencode(self, obj: dict[str, Any]) -> None:
        ev_type = str(obj.get("type") or "").strip().lower()
        part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
        sid = (
            obj.get("sessionID")
            or obj.get("session_id")
            or part.get("sessionID")
            or part.get("session_id")
        )
        if sid:
            await self._emit_session_id(sid)

        if ev_type == "text":
            part_id = str(part.get("id") or obj.get("id") or "")
            raw_text = part.get("text") if isinstance(part.get("text"), str) else obj.get("text")
            if not isinstance(raw_text, str):
                raw_text = obj.get("delta") if isinstance(obj.get("delta"), str) else ""
            if not raw_text:
                return
            if part_id:
                prev = self._opencode_text_by_part.get(part_id, "")
                delta = raw_text[len(prev) :] if raw_text.startswith(prev) else raw_text
                self._opencode_text_by_part[part_id] = raw_text
                if delta:
                    await self._emit_text_delta(delta)
            else:
                await self._emit_text_delta(raw_text)
            return

        if ev_type == "tool_use":
            src = part if part else obj
            tool_name = str(src.get("tool") or src.get("name") or obj.get("tool") or "tool")
            call_id = str(src.get("callID") or src.get("id") or obj.get("id") or "") or None
            state = src.get("state") if isinstance(src.get("state"), dict) else {}
            status = str(state.get("status") or src.get("status") or "").strip().lower()
            is_err = status in ("error", "failed")
            if is_err:
                phase: Literal["started", "updated", "completed", "error"] = "error"
            elif status == "completed":
                phase = "completed"
            elif status in ("running", "in_progress"):
                phase = "updated"
            else:
                phase = "started"
            args = state.get("input") or src.get("input") or src.get("arguments") or {}
            out = state.get("output") or state.get("error") or src.get("output") or ""
            await self._emit_tool_event(
                CliToolEvent(
                    phase=phase,
                    tool_name=tool_name,
                    call_id=call_id,
                    title=str(state.get("title") or tool_name),
                    arguments=args if isinstance(args, dict) else {"value": args},
                    output=_stringify_content(out),
                    is_error=is_err,
                    raw_type="tool_use",
                )
            )
            return

        if ev_type == "step_finish":
            src = part if part else obj
            tokens = src.get("tokens") if isinstance(src.get("tokens"), dict) else obj.get("usage")
            cost = _as_float(src.get("cost") if src.get("cost") is not None else obj.get("cost"))
            if isinstance(tokens, dict):
                cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
                usage = CliUsage(
                    input_tokens=_as_int(tokens.get("input") or tokens.get("input_tokens")),
                    output_tokens=_as_int(tokens.get("output") or tokens.get("output_tokens")),
                    cache_read_tokens=_as_int(cache.get("read") or tokens.get("cache_read_tokens")),
                    cache_write_tokens=_as_int(
                        cache.get("write") or tokens.get("cache_write_tokens")
                    ),
                    total_cost_usd=cost,
                )
                await self._emit_usage(usage, accumulate=True)
            elif cost is not None:
                await self._emit_usage(CliUsage(total_cost_usd=cost), accumulate=True)
            return

        if ev_type == "error":
            err_msg = _stringify_content(obj.get("error") or obj.get("message") or "OpenCode error")
            self.error = _sanitize_audit_string(err_msg)


def _format_adapter_error(
    adapter: ExternalCliAdapterId,
    raw_error: str | None,
    *,
    exit_code: int,
    stderr_tail: str,
    ssh_host: str | None = None,
    had_parsed_result: bool = False,
) -> str | None:
    if adapter not in ANTIGRAVITY_CLI_ADAPTERS:
        if raw_error:
            return _sanitize_audit_string(raw_error)
        if exit_code != 0:
            return _sanitize_audit_string(
                stderr_tail or f"{adapter} exited with non-zero code {exit_code}."
            )
        return None

    if not raw_error and exit_code == 0:
        return None

    combined = f"{raw_error or ''}\n{stderr_tail or ''}".lower()
    raw_detail = (raw_error or stderr_tail or f"{adapter} exited with code {exit_code}").strip()
    detail = _sanitize_audit_string(raw_detail)[:500]
    host = ssh_host or "unknown-host"

    if adapter == "antigravity_ssh" and (
        exit_code == 127 or "agy: command not found" in combined or "agy: not found" in combined
    ):
        return (
            f"Antigravity CLI (`agy`) was not found on SSH host '{host}'. "
            f"Install `agy` and run `agy login --no-browser` on '{host}'."
        )

    auth_markers = (
        "authentication required",
        "not logged in",
        "unauthenticated",
        "login required",
        "invalid credentials",
        "agy login",
        "401",
    )
    if any(marker in combined for marker in auth_markers):
        if adapter == "antigravity_ssh":
            return (
                f"Antigravity CLI on SSH host '{host}' is not authenticated. "
                f"Run `agy login --no-browser` on '{host}' and retry. ({detail})"
            )
        return (
            f"Antigravity CLI authentication failed. Run `agy login` once in a terminal "
            f"and retry. ({detail})"
        )

    ssh_markers = (
        "permission denied",
        "host key verification failed",
        "could not resolve hostname",
        "connection refused",
        "connection timed out",
        "batchmode",
    )
    if adapter == "antigravity_ssh" and (
        any(marker in combined for marker in ssh_markers)
        or (exit_code == 255 and not had_parsed_result)
    ):
        return (
            f"SSH connection to '{host}' failed. Verify your ssh-agent keys and "
            f"~/.ssh/config entry (and run `agy login --no-browser` on '{host}' if needed). "
            f"({detail})"
        )

    return detail


def _close_proc_stdin(proc: asyncio.subprocess.Process) -> None:
    stdin = getattr(proc, "stdin", None)
    if stdin is None:
        return
    with contextlib.suppress(Exception, OSError, BrokenPipeError, ConnectionResetError):
        can_eof = getattr(stdin, "can_write_eof", None)
        write_eof = getattr(stdin, "write_eof", None)
        if callable(write_eof) and (not callable(can_eof) or can_eof()):
            write_eof()
    with contextlib.suppress(Exception, OSError, BrokenPipeError, ConnectionResetError):
        close = getattr(stdin, "close", None)
        if callable(close):
            close()


async def run_cli_adapter(
    *,
    adapter: ExternalCliAdapterId,
    prompt: str,
    workspace_dir: str | Path | None = None,
    permission_mode: str = "supervised",
    interaction_mode: str = "execute",
    resume_session_id: str | None = None,
    attachments: Sequence[Any] | None = None,
    callbacks: CliRunCallbacks | None = None,
    cancel_event: asyncio.Event | None = None,
    env: Mapping[str, str] | None = None,
    spawn_process: SpawnProcessFn | None = None,
    which: WhichFn | None = None,
    platform: str | None = None,
    terminate_grace_s: float = DEFAULT_TERMINATE_GRACE_S,
    ssh_host: str | None = None,
    remote_path: str | None = None,
    effort: str | None = None,
    model: str | None = None,
    json_schema: dict[str, Any] | str | None = None,
    inactivity_timeout_s: float | None = DEFAULT_CLI_INACTIVITY_TIMEOUT_S,
    follow_up_prompts: Sequence[str] | None = None,
    next_turn_provider: Callable[
        [],
        Awaitable[tuple[str, Sequence[Any]] | None] | tuple[str, Sequence[Any]] | None,
    ]
    | None = None,
) -> CliRunResult:
    """Spawn a headless CLI adapter subprocess, stream normalized events, and reap cleanly."""
    if cancel_event is not None and cancel_event.is_set():
        return CliRunResult(
            ok=False,
            adapter=adapter,
            exit_code=-1,
            session_id=_sanitize_session_id(resume_session_id),
            error="Cancelled by user.",
            cancelled=True,
        )

    is_agy_streaming = adapter in ANTIGRAVITY_CLI_ADAPTERS
    resolved_ssh_host: str | None = None
    if adapter == "antigravity_ssh":
        resolved_ssh_host, _ = _resolve_ssh_target(
            workspace_dir=workspace_dir,
            ssh_host=ssh_host,
            remote_path=remote_path,
        )

    effective_prompt = format_prompt_with_attachments(prompt, attachments)
    use_stdin_prompt = False
    prompt_temp_file: Path | None = None
    if not is_agy_streaming and _needs_safe_prompt_transport(effective_prompt):
        if adapter in {"claude_code", "codex", "gemini_cli"}:
            use_stdin_prompt = True
        elif adapter == "opencode":
            fd, raw_tmp = tempfile.mkstemp(prefix="clea_prompt_", suffix=".txt")
            prompt_temp_file = Path(raw_tmp)
            try:
                if os.name != "nt":
                    with contextlib.suppress(OSError):
                        os.chmod(prompt_temp_file, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(effective_prompt)
            except Exception:
                with contextlib.suppress(OSError):
                    prompt_temp_file.unlink(missing_ok=True)
                prompt_temp_file = None
                raise

    try:
        argv = build_adapter_command(
            adapter,
            prompt,
            workspace_dir=workspace_dir,
            permission_mode=permission_mode,
            interaction_mode=interaction_mode,
            resume_session_id=resume_session_id,
            attachments=attachments,
            ssh_host=ssh_host,
            remote_path=remote_path,
            effort=effort,
            model=model,
            json_schema=json_schema,
            prompt_via_stdin=use_stdin_prompt,
            prompt_file_path=prompt_temp_file,
        )
        env_override = _get_adapter_env_override(adapter)
        if env_override is not None:
            resolved_override = _resolve_adapter_executable(
                adapter, argv[0], which=which, platform=platform
            )
            if resolved_override is None:
                err = _sanitize_audit_string(
                    f"adapter_unavailable: Configured executable '{env_override}' was not found."
                )
                return CliRunResult(
                    ok=False,
                    adapter=adapter,
                    exit_code=-1,
                    session_id=_sanitize_session_id(resume_session_id),
                    error=err,
                )
            argv = [resolved_override, *argv[1:]]

        try:
            program, args = resolve_spawn_command(argv, which=which, platform=platform)
        except FileNotFoundError as exc:
            err = _sanitize_audit_string(f"adapter_unavailable: {exc}")
            return CliRunResult(
                ok=False,
                adapter=adapter,
                exit_code=-1,
                session_id=_sanitize_session_id(resume_session_id),
                error=err,
            )

        spawner = spawn_process if spawn_process is not None else create_subprocess_hidden
        if adapter == "antigravity_ssh":
            cwd_str: str | None = None
        else:
            cwd_path = (
                Path(workspace_dir).expanduser().resolve() if workspace_dir is not None else None
            )
            cwd_str = str(cwd_path) if (cwd_path is not None and cwd_path.is_dir()) else None

        merged_env: dict[str, str] | None = dict(env) if env is not None else None
        if adapter == "antigravity":
            merged_env = _build_antigravity_env(merged_env)
        elif adapter == "opencode":
            _, oc_env = map_opencode_mode(permission_mode, interaction_mode=interaction_mode)
            if oc_env:
                if merged_env is None:
                    merged_env = dict(os.environ)
                for ek, ev in oc_env.items():
                    merged_env.setdefault(ek, ev)

        needs_stdin_pipe = is_agy_streaming or use_stdin_prompt
        proc = await spawner(
            program,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE if needs_stdin_pipe else asyncio.subprocess.DEVNULL,
            cwd=cwd_str,
            env=merged_env,
        )

        # Attach real Windows processes to a Job Object for guaranteed descendant cleanup.
        job_object: WindowsJobObject | None = None
        if (
            spawn_process is None
            and (platform is None or platform == "win32")
            and sys.platform == "win32"
            and isinstance(getattr(proc, "pid", None), int)
            and int(proc.pid) > 0
        ):
            job_object = WindowsJobObject()
            if job_object.active:
                job_object.attach_pid(int(proc.pid))

        turn_result_event = asyncio.Event()

        def _handle_turn_result(_turn_idx: int, _status: str) -> None:
            turn_result_event.set()

        parser = CliStreamParser(
            adapter,
            callbacks=callbacks,
            on_turn_result=_handle_turn_result if is_agy_streaming else None,
        )
        if resume_session_id:
            parser.session_id = _sanitize_session_id(resume_session_id)

        stderr_chunks: list[str] = []
        stderr_len = 0
        cb = callbacks or CliRunCallbacks()
        last_activity = time.monotonic()
        inactivity_timed_out = False
        aborted_followups = 0

        def _touch_activity() -> None:
            nonlocal last_activity
            last_activity = time.monotonic()

        async def _read_stdout() -> None:
            if proc.stdout is None:
                return
            async for line in iter_stream_lines(proc.stdout):
                _touch_activity()
                await parser.feed_line(line)

        async def _read_stderr() -> None:
            nonlocal stderr_len
            if proc.stderr is None:
                return
            async for line in iter_stream_lines(proc.stderr):
                _touch_activity()
                safe_line = _sanitize_audit_string(line)
                chunk = f"{safe_line}\n"
                if cb.on_command_output is not None:
                    res = cb.on_command_output("stderr", chunk)
                    if inspect.isawaitable(res):
                        await res
                stderr_chunks.append(chunk)
                stderr_len += len(chunk)
                while stderr_len > DEFAULT_STDERR_TAIL_CHARS and len(stderr_chunks) > 1:
                    removed = stderr_chunks.pop(0)
                    stderr_len -= len(removed)

        stdout_task = asyncio.create_task(_read_stdout(), name=f"cli-stdout-{adapter}")
        stderr_task = asyncio.create_task(_read_stderr(), name=f"cli-stderr-{adapter}")
        stdin_task: asyncio.Task[None] | None = None
        drain_followups_fn: Callable[[], Awaitable[None]] | None = None

        if use_stdin_prompt and not is_agy_streaming:

            async def _write_single_stdin_prompt() -> None:
                stdin = getattr(proc, "stdin", None)
                if stdin is None:
                    return
                try:
                    _touch_activity()
                    stdin.write(effective_prompt.encode("utf-8"))
                    drain = getattr(stdin, "drain", None)
                    if callable(drain):
                        await drain()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    _close_proc_stdin(proc)

            stdin_task = asyncio.create_task(
                _write_single_stdin_prompt(), name=f"cli-stdin-prompt-{adapter}"
            )
        elif is_agy_streaming:
            queued_prompts = [str(p) for p in (follow_up_prompts or ()) if p is not None]
            first_prompt = effective_prompt

            async def _drain_aborted_followups() -> None:
                nonlocal aborted_followups
                if queued_prompts:
                    aborted_followups += len(queued_prompts)
                    queued_prompts.clear()
                if next_turn_provider is not None:
                    while True:
                        nxt_drop = next_turn_provider()
                        if inspect.isawaitable(nxt_drop):
                            nxt_drop = await nxt_drop
                        if nxt_drop is None:
                            break
                        aborted_followups += 1

            drain_followups_fn = _drain_aborted_followups

            async def _stream_agy_turns() -> None:
                stdin = getattr(proc, "stdin", None)
                if stdin is None:
                    return
                current_prompt = first_prompt
                turn_number = 0
                try:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            break
                        if proc.returncode is not None:
                            await _drain_aborted_followups()
                            break
                        turn_number += 1
                        if turn_number > 1 and cb.on_turn_start is not None:
                            res_ts = cb.on_turn_start(turn_number)
                            if inspect.isawaitable(res_ts):
                                await res_ts
                        turn_result_event.clear()
                        frame = (
                            json.dumps(
                                {"event": "user", "message": {"content": current_prompt}},
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                        try:
                            _touch_activity()
                            stdin.write(frame.encode("utf-8"))
                            drain = getattr(stdin, "drain", None)
                            if callable(drain):
                                await drain()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            await _drain_aborted_followups()
                            break

                        # Wait until this turn's `result` event arrives (or EOF/exit/cancel)
                        # before inspecting follow-up prompts or writing the next turn frame.
                        wait_result = asyncio.create_task(turn_result_event.wait())
                        wait_exit = asyncio.create_task(proc.wait())
                        waiters: set[asyncio.Task[Any]] = {wait_result, wait_exit, stdout_task}
                        wait_cancel: asyncio.Task[Any] | None = None
                        if cancel_event is not None:
                            wait_cancel = asyncio.create_task(cancel_event.wait())
                            waiters.add(wait_cancel)
                        try:
                            await asyncio.wait(
                                waiters,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            for w in (wait_result, wait_exit, wait_cancel):
                                if w is not None and not w.done():
                                    w.cancel()
                                    with contextlib.suppress(asyncio.CancelledError, Exception):
                                        await w

                        if cancel_event is not None and cancel_event.is_set():
                            break
                        if not turn_result_event.is_set():
                            await _drain_aborted_followups()
                            break
                        if parser.error:
                            await _drain_aborted_followups()
                            break
                        if stdout_task.done() or proc.returncode is not None:
                            await _drain_aborted_followups()
                            break

                        if queued_prompts:
                            current_prompt = queued_prompts.pop(0)
                        elif next_turn_provider is not None:
                            nxt = next_turn_provider()
                            if inspect.isawaitable(nxt):
                                nxt = await nxt
                            if nxt is None:
                                break
                            nxt_prompt, nxt_attachments = nxt
                            current_prompt = format_prompt_with_attachments(
                                nxt_prompt, nxt_attachments
                            )
                        else:
                            break
                finally:
                    _close_proc_stdin(proc)

            stdin_task = asyncio.create_task(_stream_agy_turns(), name=f"cli-stdin-{adapter}")

        cancel_watch_task: asyncio.Task[bool] | None = None
        inactivity_watch_task: asyncio.Task[None] | None = None
        cancelled = False

        effective_inactivity_s: float | None = None
        if inactivity_timeout_s is not None and float(inactivity_timeout_s) > 0:
            effective_inactivity_s = float(inactivity_timeout_s)

        async def _watch_inactivity() -> None:
            nonlocal inactivity_timed_out
            assert effective_inactivity_s is not None
            poll_s = min(0.5, max(0.01, effective_inactivity_s / 4.0))
            while proc.returncode is None:
                remaining = effective_inactivity_s - (time.monotonic() - last_activity)
                if remaining <= 0:
                    inactivity_timed_out = True
                    return
                await asyncio.sleep(min(poll_s, remaining))

        try:
            wait_proc_task = asyncio.create_task(proc.wait(), name=f"cli-wait-{adapter}")
            watch_tasks: set[asyncio.Task[Any]] = {wait_proc_task}
            if cancel_event is not None:
                cancel_watch_task = asyncio.create_task(
                    cancel_event.wait(), name=f"cli-cancel-{adapter}"
                )
                watch_tasks.add(cancel_watch_task)
            if effective_inactivity_s is not None:
                inactivity_watch_task = asyncio.create_task(
                    _watch_inactivity(), name=f"cli-inactivity-{adapter}"
                )
                watch_tasks.add(inactivity_watch_task)

            done, _ = await asyncio.wait(
                watch_tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if (
                cancel_watch_task is not None
                and cancel_watch_task in done
                and cancel_event is not None
                and cancel_event.is_set()
            ):
                cancelled = True
                wait_proc_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await wait_proc_task
                _close_proc_stdin(proc)
                await terminate_process_tree(
                    proc,
                    grace_seconds=terminate_grace_s,
                    platform=platform,
                    spawn_process=spawn_process,
                    job_object=job_object,
                )
            elif (
                inactivity_watch_task is not None
                and inactivity_watch_task in done
                and inactivity_timed_out
            ):
                wait_proc_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await wait_proc_task
                _close_proc_stdin(proc)
                await terminate_process_tree(
                    proc,
                    grace_seconds=terminate_grace_s,
                    platform=platform,
                    spawn_process=spawn_process,
                    job_object=job_object,
                )
            else:
                for wt in (cancel_watch_task, inactivity_watch_task):
                    if wt is not None and not wt.done():
                        wt.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await wt
                await wait_proc_task

            if cancelled or inactivity_timed_out:
                for reader in (stdin_task, stdout_task, stderr_task):
                    if reader is not None and not reader.done():
                        reader.cancel()
                await asyncio.gather(
                    *(t for t in (stdin_task, stdout_task, stderr_task) if t is not None),
                    return_exceptions=True,
                )
                if inactivity_timed_out and drain_followups_fn is not None:
                    with contextlib.suppress(Exception):
                        await drain_followups_fn()
            else:
                await asyncio.gather(
                    *(t for t in (stdin_task, stdout_task, stderr_task) if t is not None)
                )
        except asyncio.CancelledError:
            cancelled = True
            _close_proc_stdin(proc)
            await terminate_process_tree(
                proc,
                grace_seconds=terminate_grace_s,
                platform=platform,
                spawn_process=spawn_process,
                job_object=job_object,
            )
            for task in (
                cancel_watch_task,
                inactivity_watch_task,
                stdin_task,
                stdout_task,
                stderr_task,
            ):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(
                    t
                    for t in (
                        cancel_watch_task,
                        inactivity_watch_task,
                        stdin_task,
                        stdout_task,
                        stderr_task,
                    )
                    if t is not None
                ),
                return_exceptions=True,
            )
            raise
        finally:
            for wt in (cancel_watch_task, inactivity_watch_task):
                if wt is not None and not wt.done():
                    wt.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await wt
            for reader in (stdin_task, stdout_task, stderr_task):
                if reader is not None and not reader.done():
                    reader.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await reader
            if proc.returncode is None:
                _close_proc_stdin(proc)
                await terminate_process_tree(
                    proc,
                    grace_seconds=terminate_grace_s,
                    platform=platform,
                    spawn_process=spawn_process,
                    job_object=job_object,
                )
            elif job_object is not None:
                job_object.close()

        await parser.finalize()
        exit_code = int(proc.returncode) if proc.returncode is not None else -1
        stderr_tail = _sanitize_audit_string(
            "".join(stderr_chunks)[-DEFAULT_STDERR_TAIL_CHARS:]
        ).strip()

        if cancelled:
            return CliRunResult(
                ok=False,
                adapter=adapter,
                exit_code=exit_code,
                session_id=parser.session_id,
                final_text=parser.final_text,
                error="Cancelled by user.",
                cancelled=True,
                usage=parser.usage,
                tool_events_count=parser.tool_events_count,
                stderr_tail=stderr_tail,
                aborted_followups=aborted_followups,
                overflow_lines_dropped=parser.overflow_lines_dropped,
            )

        if inactivity_timed_out:
            timeout_msg = (
                f"CLI adapter '{adapter}' timed out after {effective_inactivity_s:g}s "
                "of inactivity."
            )
            return CliRunResult(
                ok=False,
                adapter=adapter,
                exit_code=exit_code,
                session_id=parser.session_id,
                final_text=parser.final_text,
                error=timeout_msg,
                cancelled=False,
                usage=parser.usage,
                tool_events_count=parser.tool_events_count,
                stderr_tail=stderr_tail,
                aborted_followups=aborted_followups,
                overflow_lines_dropped=parser.overflow_lines_dropped,
            )

        err_msg = _format_adapter_error(
            adapter,
            parser.error,
            exit_code=exit_code,
            stderr_tail=stderr_tail,
            ssh_host=resolved_ssh_host,
            had_parsed_result=parser.turns_completed > 0,
        )
        if err_msg and aborted_followups > 0:
            err_msg = (
                f"{err_msg} ({aborted_followups} queued follow-up prompt(s) aborted "
                "due to prior turn failure.)"
            )

        ok = exit_code == 0 and err_msg is None
        return CliRunResult(
            ok=ok,
            adapter=adapter,
            exit_code=exit_code,
            session_id=parser.session_id,
            final_text=parser.final_text,
            error=err_msg,
            cancelled=False,
            usage=parser.usage,
            tool_events_count=parser.tool_events_count,
            stderr_tail=stderr_tail,
            aborted_followups=aborted_followups,
            overflow_lines_dropped=parser.overflow_lines_dropped,
        )
    finally:
        if prompt_temp_file is not None:
            with contextlib.suppress(OSError):
                prompt_temp_file.unlink(missing_ok=True)


def _resolve_warm_agy_ttl_s(explicit: float | None = None) -> float:
    if explicit is not None:
        return max(0.05, float(explicit))
    raw = os.environ.get("CLEA_AGY_WARM_TTL_S", "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return DEFAULT_WARM_AGY_IDLE_TTL_S


class WarmAgySession:
    """Warm, reusable local ``agy --input-format stream-json --output-format stream-json`` process.

    Keeps the local Antigravity subprocess alive across sequential turns for the same run
    so follow-up ``steer_run`` / ``harness_message_agent`` prompts skip cold-boot startup.
    Automatically tears down the process tree (and Windows Job Object) on idle TTL expiry,
    cancel, error, or explicit ``close()``.
    """

    def __init__(
        self,
        *,
        workspace_dir: str | Path | None = None,
        permission_mode: str = "supervised",
        interaction_mode: str = "execute",
        resume_session_id: str | None = None,
        effort: str | None = None,
        model: str | None = None,
        json_schema: dict[str, Any] | str | None = None,
        idle_ttl_s: float | None = None,
        inactivity_timeout_s: float | None = DEFAULT_CLI_INACTIVITY_TIMEOUT_S,
        env: Mapping[str, str] | None = None,
        spawn_process: SpawnProcessFn | None = None,
        which: WhichFn | None = None,
        platform: str | None = None,
        terminate_grace_s: float = DEFAULT_TERMINATE_GRACE_S,
        on_close: Callable[[WarmAgySession], Any] | None = None,
    ) -> None:
        self.workspace_dir = workspace_dir
        self.permission_mode = permission_mode
        self.interaction_mode = interaction_mode
        self.session_id: str | None = _sanitize_session_id(resume_session_id)
        self.effort = effort
        self.model = model
        self.json_schema = json_schema
        self.idle_ttl_s = _resolve_warm_agy_ttl_s(idle_ttl_s)
        self.inactivity_timeout_s = inactivity_timeout_s
        self._env = env
        self._spawn_process = spawn_process
        self._which = which
        self._platform = platform
        self._terminate_grace_s = terminate_grace_s
        self._on_close = on_close

        self._proc: asyncio.subprocess.Process | None = None
        self._job_object: WindowsJobObject | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._idle_timer_task: asyncio.Task[None] | None = None
        self._turn_lock = asyncio.Lock()
        self._active_parser: CliStreamParser | None = None
        self._active_callbacks: CliRunCallbacks | None = None
        self._turn_result_event = asyncio.Event()
        self._last_activity = time.monotonic()
        self._prev_cum_usage = CliUsage()
        self._stderr_chunks: list[str] = []
        self._stderr_len = 0
        self._closed = False
        self._started = False
        self.turns_executed = 0

    @property
    def is_alive(self) -> bool:
        return (
            self._started
            and not self._closed
            and self._proc is not None
            and self._proc.returncode is None
            and (self._stdout_task is None or not self._stdout_task.done())
        )

    def matches_config(
        self,
        *,
        permission_mode: str,
        interaction_mode: str,
        effort: str | None,
        model: str | None,
        json_schema: dict[str, Any] | str | None,
    ) -> bool:
        return (
            self.permission_mode == permission_mode
            and self.interaction_mode == interaction_mode
            and self.effort == effort
            and self.model == model
            and self.json_schema == json_schema
        )

    def _cancel_idle_timer(self) -> None:
        task = self._idle_timer_task
        self._idle_timer_task = None
        if task is not None and not task.done():
            try:
                if task is asyncio.current_task():
                    return
            except RuntimeError:
                pass
            task.cancel()

    def _arm_idle_timer(self) -> None:
        self._cancel_idle_timer()
        if self._closed or self.idle_ttl_s <= 0:
            return

        async def _expire() -> None:
            try:
                await asyncio.sleep(self.idle_ttl_s)
                if not self._turn_lock.locked() and not self._closed:
                    await self.close()
            except asyncio.CancelledError:
                pass

        self._idle_timer_task = asyncio.create_task(_expire(), name="warm-agy-idle-ttl")

    async def start(self) -> str | None:
        """Spawn the warm local ``agy`` subprocess. Returns an error string on failure."""
        if self.is_alive:
            return None
        if self._closed:
            return "Warm Antigravity session is already closed."

        # If respawning after a prior subprocess exited unexpectedly, clean up old
        # reader tasks, close the old Win32 Job Object handle, and reset cumulative
        # token counters (the replacement process starts its usage counters at 0).
        old_job = self._job_object
        self._job_object = None
        if old_job is not None:
            with contextlib.suppress(Exception):
                old_job.close()
        old_readers = [t for t in (self._stdout_task, self._stderr_task) if t is not None]
        for reader in old_readers:
            if not reader.done():
                reader.cancel()
        if old_readers:
            await asyncio.gather(*old_readers, return_exceptions=True)
        self._stdout_task = None
        self._stderr_task = None
        self._proc = None
        self._started = False
        self._prev_cum_usage = CliUsage()

        argv = build_adapter_command(
            "antigravity",
            "",
            workspace_dir=self.workspace_dir,
            permission_mode=self.permission_mode,
            interaction_mode=self.interaction_mode,
            resume_session_id=self.session_id,
            effort=self.effort,
            model=self.model,
            json_schema=self.json_schema,
        )
        env_override = _get_adapter_env_override("antigravity")
        if env_override is not None:
            resolved_override = _resolve_adapter_executable(
                "antigravity", argv[0], which=self._which, platform=self._platform
            )
            if resolved_override is None:
                return _sanitize_audit_string(
                    f"adapter_unavailable: Configured executable '{env_override}' was not found."
                )
            argv = [resolved_override, *argv[1:]]

        try:
            program, args = resolve_spawn_command(argv, which=self._which, platform=self._platform)
        except FileNotFoundError as exc:
            return _sanitize_audit_string(f"adapter_unavailable: {exc}")

        spawner = (
            self._spawn_process if self._spawn_process is not None else create_subprocess_hidden
        )
        cwd_path = (
            Path(self.workspace_dir).expanduser().resolve()
            if self.workspace_dir is not None
            else None
        )
        cwd_str = str(cwd_path) if (cwd_path is not None and cwd_path.is_dir()) else None
        sanitized_env = _build_antigravity_env(self._env)

        proc = await spawner(
            program,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE,
            cwd=cwd_str,
            env=sanitized_env,
        )
        self._proc = proc
        self._started = True
        self._last_activity = time.monotonic()

        if (
            self._spawn_process is None
            and (self._platform is None or self._platform == "win32")
            and sys.platform == "win32"
            and isinstance(getattr(proc, "pid", None), int)
            and int(proc.pid) > 0
        ):
            job = WindowsJobObject()
            if job.active:
                job.attach_pid(int(proc.pid))
                self._job_object = job

        async def _read_stdout() -> None:
            if proc.stdout is None:
                return
            async for line in iter_stream_lines(proc.stdout):
                self._last_activity = time.monotonic()
                parser = self._active_parser
                if parser is not None:
                    await parser.feed_line(line)

        async def _read_stderr() -> None:
            if proc.stderr is None:
                return
            async for line in iter_stream_lines(proc.stderr):
                self._last_activity = time.monotonic()
                safe_line = _sanitize_audit_string(line)
                chunk = f"{safe_line}\n"
                cb = self._active_callbacks
                if cb is not None and cb.on_command_output is not None:
                    res = cb.on_command_output("stderr", chunk)
                    if inspect.isawaitable(res):
                        await res
                self._stderr_chunks.append(chunk)
                self._stderr_len += len(chunk)
                while self._stderr_len > DEFAULT_STDERR_TAIL_CHARS and len(self._stderr_chunks) > 1:
                    removed = self._stderr_chunks.pop(0)
                    self._stderr_len -= len(removed)

        self._stdout_task = asyncio.create_task(_read_stdout(), name="warm-agy-stdout")
        self._stderr_task = asyncio.create_task(_read_stderr(), name="warm-agy-stderr")
        return None

    async def run_turn(
        self,
        *,
        prompt: str,
        attachments: Sequence[Any] | None = None,
        callbacks: CliRunCallbacks | None = None,
        cancel_event: asyncio.Event | None = None,
        inactivity_timeout_s: float | None = None,
    ) -> CliRunResult:
        """Execute one turn on this warm ``agy`` process, keeping it alive on success."""
        if cancel_event is not None and cancel_event.is_set():
            await self.close()
            return CliRunResult(
                ok=False,
                adapter="antigravity",
                exit_code=-1,
                session_id=self.session_id,
                error="Cancelled by user.",
                cancelled=True,
            )

        async with self._turn_lock:
            self._cancel_idle_timer()
            if not self.is_alive:
                start_err = await self.start()
                if start_err is not None:
                    await self.close()
                    return CliRunResult(
                        ok=False,
                        adapter="antigravity",
                        exit_code=-1,
                        session_id=self.session_id,
                        error=start_err,
                    )

            assert self._proc is not None
            proc = self._proc
            stdin = getattr(proc, "stdin", None)
            if stdin is None:
                await self.close()
                return CliRunResult(
                    ok=False,
                    adapter="antigravity",
                    exit_code=-1,
                    session_id=self.session_id,
                    error="Antigravity warm session stdin pipe is unavailable.",
                )

            self._turn_result_event.clear()
            self._stderr_chunks.clear()
            self._stderr_len = 0

            def _on_turn_result(_turn_idx: int, _status: str) -> None:
                self._turn_result_event.set()

            parser = CliStreamParser(
                "antigravity",
                callbacks=callbacks,
                on_turn_result=_on_turn_result,
            )
            if self.session_id:
                parser.session_id = self.session_id
            parser._agy_prev_cum_usage = CliUsage(
                input_tokens=self._prev_cum_usage.input_tokens,
                output_tokens=self._prev_cum_usage.output_tokens,
                cache_read_tokens=self._prev_cum_usage.cache_read_tokens,
            )
            self._active_parser = parser
            self._active_callbacks = callbacks

            effective_prompt = format_prompt_with_attachments(prompt, attachments)
            frame = (
                json.dumps(
                    {"event": "user", "message": {"content": effective_prompt}},
                    ensure_ascii=False,
                )
                + "\n"
            )
            self._last_activity = time.monotonic()

            try:
                stdin.write(frame.encode("utf-8"))
                drain = getattr(stdin, "drain", None)
                if callable(drain):
                    await drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                self._active_parser = None
                self._active_callbacks = None
                await self.close()
                return CliRunResult(
                    ok=False,
                    adapter="antigravity",
                    exit_code=int(proc.returncode) if proc.returncode is not None else -1,
                    session_id=self.session_id,
                    error=f"Antigravity stdin closed unexpectedly: {exc}",
                )

            eff_timeout = (
                float(inactivity_timeout_s)
                if inactivity_timeout_s is not None
                else self.inactivity_timeout_s
            )
            inactivity_timed_out = False

            async def _watch_inactivity() -> None:
                nonlocal inactivity_timed_out
                assert eff_timeout is not None
                poll_s = min(0.5, max(0.01, eff_timeout / 4.0))
                while not self._turn_result_event.is_set() and proc.returncode is None:
                    remaining = eff_timeout - (time.monotonic() - self._last_activity)
                    if remaining <= 0:
                        inactivity_timed_out = True
                        return
                    await asyncio.sleep(min(poll_s, remaining))

            wait_result = asyncio.create_task(self._turn_result_event.wait())
            wait_exit = asyncio.create_task(proc.wait())
            waiters: set[asyncio.Task[Any]] = {wait_result, wait_exit}
            if self._stdout_task is not None:
                waiters.add(self._stdout_task)
            wait_cancel: asyncio.Task[Any] | None = None
            if cancel_event is not None:
                wait_cancel = asyncio.create_task(cancel_event.wait())
                waiters.add(wait_cancel)
            wait_inactivity: asyncio.Task[Any] | None = None
            if eff_timeout is not None and eff_timeout > 0:
                wait_inactivity = asyncio.create_task(_watch_inactivity())
                waiters.add(wait_inactivity)

            cancelled = False
            try:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                # If the subprocess exited right after writing the final result frame,
                # allow the stdout reader to finish draining BEFORE detaching the parser.
                if (
                    not cancelled
                    and not inactivity_timed_out
                    and not self._turn_result_event.is_set()
                    and self._stdout_task is not None
                    and not self._stdout_task.done()
                ):
                    with contextlib.suppress(TimeoutError, Exception):
                        await asyncio.wait_for(asyncio.shield(self._stdout_task), timeout=0.25)
            except asyncio.CancelledError:
                cancelled = True
                self._active_parser = None
                self._active_callbacks = None
                await self.close()
                raise
            finally:
                for w in (wait_result, wait_exit, wait_cancel, wait_inactivity):
                    if w is not None and not w.done():
                        w.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await w
                self._active_parser = None
                self._active_callbacks = None

            await parser.finalize()
            if parser.session_id:
                self.session_id = parser.session_id
            self._prev_cum_usage = CliUsage(
                input_tokens=parser._agy_prev_cum_usage.input_tokens,
                output_tokens=parser._agy_prev_cum_usage.output_tokens,
                cache_read_tokens=parser._agy_prev_cum_usage.cache_read_tokens,
            )
            stderr_tail = _sanitize_audit_string(
                "".join(self._stderr_chunks)[-DEFAULT_STDERR_TAIL_CHARS:]
            ).strip()

            if cancelled:
                await self.close()
                return CliRunResult(
                    ok=False,
                    adapter="antigravity",
                    exit_code=int(proc.returncode) if proc.returncode is not None else -1,
                    session_id=self.session_id,
                    final_text=parser.final_text,
                    error="Cancelled by user.",
                    cancelled=True,
                    usage=parser.usage,
                    tool_events_count=parser.tool_events_count,
                    stderr_tail=stderr_tail,
                    overflow_lines_dropped=parser.overflow_lines_dropped,
                )

            if inactivity_timed_out:
                await self.close()
                return CliRunResult(
                    ok=False,
                    adapter="antigravity",
                    exit_code=int(proc.returncode) if proc.returncode is not None else -1,
                    session_id=self.session_id,
                    final_text=parser.final_text,
                    error=(
                        f"CLI adapter 'antigravity' timed out after {eff_timeout:g}s of inactivity."
                    ),
                    cancelled=False,
                    usage=parser.usage,
                    tool_events_count=parser.tool_events_count,
                    stderr_tail=stderr_tail,
                    overflow_lines_dropped=parser.overflow_lines_dropped,
                )

            exit_code = int(proc.returncode) if proc.returncode is not None else 0
            err_msg = _format_adapter_error(
                "antigravity",
                parser.error,
                exit_code=exit_code,
                stderr_tail=stderr_tail,
                had_parsed_result=parser.turns_completed > 0,
            )
            ok = (
                self._turn_result_event.is_set()
                and err_msg is None
                and (proc.returncode is None or proc.returncode == 0)
            )
            if not ok and err_msg is None:
                err_msg = _sanitize_audit_string(
                    stderr_tail or f"antigravity exited before completing turn (code={exit_code})."
                )

            self.turns_executed += 1
            if ok and self.is_alive:
                self._arm_idle_timer()
            else:
                await self.close()

            return CliRunResult(
                ok=ok,
                adapter="antigravity",
                exit_code=exit_code if not ok else 0,
                session_id=self.session_id,
                final_text=parser.final_text,
                error=err_msg,
                cancelled=False,
                usage=parser.usage,
                tool_events_count=parser.tool_events_count,
                stderr_tail=stderr_tail,
                overflow_lines_dropped=parser.overflow_lines_dropped,
            )

    async def close(self) -> None:
        """Close stdin, terminate the process tree & Job Object, and reap reader tasks."""
        if self._closed:
            return
        self._closed = True
        self._cancel_idle_timer()
        proc = self._proc
        job = self._job_object
        self._job_object = None
        if proc is not None:
            _close_proc_stdin(proc)
            if proc.returncode is None:
                await terminate_process_tree(
                    proc,
                    grace_seconds=self._terminate_grace_s,
                    platform=self._platform,
                    spawn_process=self._spawn_process,
                    job_object=job,
                )
            elif job is not None:
                job.close()
        elif job is not None:
            job.close()

        for reader in (self._stdout_task, self._stderr_task):
            if reader is not None and not reader.done():
                reader.cancel()
        readers = [t for t in (self._stdout_task, self._stderr_task) if t is not None]
        if readers:
            await asyncio.gather(*readers, return_exceptions=True)
        self._stdout_task = None
        self._stderr_task = None
        if self._on_close is not None:
            with contextlib.suppress(Exception):
                res = self._on_close(self)
                if inspect.isawaitable(res):
                    await res


__all__ = [
    "ADAPTER_DESCRIPTORS",
    "ANTIGRAVITY_CLI_ADAPTERS",
    "ANTIGRAVITY_STRIPPED_ENV_KEYS",
    "DEFAULT_CLI_INACTIVITY_TIMEOUT_S",
    "DEFAULT_WARM_AGY_IDLE_TTL_S",
    "NDJSON_LINE_OVERFLOW_SENTINEL",
    "SAFE_ARGV_PROMPT_MAX_BYTES",
    "CliAdapterDescriptor",
    "CliAdapterId",
    "CliRunCallbacks",
    "CliRunResult",
    "CliStreamParser",
    "CliToolEvent",
    "CliUsage",
    "EXTERNAL_CLI_ADAPTERS",
    "ExternalCliAdapterId",
    "WarmAgySession",
    "build_adapter_command",
    "build_antigravity_flags",
    "discover_cli_adapters",
    "format_prompt_with_attachments",
    "format_ssh_workspace_uri",
    "get_adapter_descriptor",
    "is_external_cli_adapter",
    "is_ssh_workspace_uri",
    "iter_stream_lines",
    "map_claude_permission_mode",
    "map_codex_sandbox_mode",
    "map_gemini_approval_mode",
    "map_opencode_mode",
    "parse_ssh_config_hosts",
    "parse_ssh_workspace_uri",
    "resolve_cli_executable",
    "resolve_spawn_command",
    "run_cli_adapter",
    "terminate_process_tree",
]
