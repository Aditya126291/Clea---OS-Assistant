"""Headless async subprocess runner and NDJSON/JSONL stream parsers for external CLI agents.

Supports:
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
import shutil
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from clea.tools.registry import _sanitize_audit_string, _sanitize_audit_value
from clea.tools.subprocess_utils import create_subprocess_hidden

logger = logging.getLogger(__name__)

CliAdapterId = Literal["clea_local", "claude_code", "codex", "gemini_cli", "opencode"]
ExternalCliAdapterId = Literal["claude_code", "codex", "gemini_cli", "opencode"]
OutputStream = Literal["stdout", "stderr"]

EXTERNAL_CLI_ADAPTERS: frozenset[str] = frozenset(
    {"claude_code", "codex", "gemini_cli", "opencode"}
)

DEFAULT_STREAM_CHUNK_BYTES = 64 * 1024
DEFAULT_MAX_LINE_BYTES = 8 * 1024 * 1024  # 8 MiB per NDJSON line before overflow guard
DEFAULT_STDERR_TAIL_CHARS = 8_192
DEFAULT_ATTACHMENT_TOTAL_CHARS = 24_000
DEFAULT_ATTACHMENT_PREVIEW_CHARS = 8_000
DEFAULT_TERMINATE_GRACE_S = 0.5

_SESSION_ID_CONTROL_RE = re.compile(r"[\r\n\x00]")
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


SpawnProcessFn = Callable[..., Awaitable[asyncio.subprocess.Process]]
WhichFn = Callable[[str], str | None]


def is_external_cli_adapter(adapter: str | None) -> bool:
    """Return True when *adapter* maps to an external headless CLI subprocess."""
    return str(adapter or "").strip() in EXTERNAL_CLI_ADAPTERS


def get_adapter_descriptor(adapter: str) -> CliAdapterDescriptor | None:
    """Look up a ``CliAdapterDescriptor`` by adapter identifier."""
    return _DESCRIPTOR_BY_ID.get(str(adapter or "").strip())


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
) -> list[dict[str, Any]]:
    """Fast, non-blocking CLI discovery returning ``HarnessAdapterInfo``-compatible dicts."""
    adapters: list[dict[str, Any]] = []
    for desc in ADAPTER_DESCRIPTORS:
        if desc.builtin:
            available = True
        else:
            available = (
                resolve_cli_executable(desc.command, which=which, platform=platform) is not None
            )
        adapters.append(
            {
                "adapter": desc.adapter,
                "label": desc.label,
                "command": desc.command,
                "available": available,
                "version": None,
                "description": desc.description,
            }
        )
    return adapters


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


def build_adapter_command(
    adapter: ExternalCliAdapterId,
    prompt: str,
    *,
    workspace_dir: str | Path | None = None,
    permission_mode: str = "supervised",
    interaction_mode: str = "execute",
    resume_session_id: str | None = None,
    attachments: Sequence[Any] | None = None,
) -> list[str]:
    """Build the logical argv list for an external headless CLI adapter."""
    if adapter not in EXTERNAL_CLI_ADAPTERS:
        raise ValueError(f"Unsupported external CLI adapter: {adapter!r}")

    effective_prompt = format_prompt_with_attachments(prompt, attachments)
    safe_resume = _sanitize_session_id(resume_session_id)

    if adapter == "claude_code":
        cmd = [
            "claude",
            "-p",
            effective_prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
        ]
        if safe_resume:
            cmd.extend(["--resume", safe_resume])
        return cmd

    if adapter == "codex":
        sandbox_mode = map_codex_sandbox_mode(
            permission_mode,
            interaction_mode=interaction_mode,
        )
        ws_str = str(workspace_dir) if workspace_dir is not None else str(Path.cwd())
        if safe_resume:
            return [
                "codex",
                "exec",
                "resume",
                safe_resume,
                "--json",
                "--sandbox",
                sandbox_mode,
                effective_prompt,
            ]
        return [
            "codex",
            "exec",
            "--json",
            "-C",
            ws_str,
            "--sandbox",
            sandbox_mode,
            effective_prompt,
        ]

    if adapter == "gemini_cli":
        cmd = ["gemini"]
        if safe_resume:
            cmd.extend(["--resume", safe_resume])
        cmd.extend(["-p", effective_prompt, "--output-format", "stream-json"])
        return cmd

    if adapter == "opencode":
        cmd = ["opencode", "run", "--format", "json"]
        if safe_resume:
            cmd.extend(["--session", safe_resume])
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

    resolved = resolve_cli_executable(raw_prog, which=which, platform=plat)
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
    """Yield decoded lines from *stream* without ``asyncio.LimitOverrunError`` on huge lines."""
    buf = bytearray()
    discarding_overflow = False
    read_size = max(1024, int(chunk_size))
    line_cap = max(4096, int(max_line_bytes))

    while True:
        chunk = await stream.read(read_size)
        if not chunk:
            if buf and not discarding_overflow:
                raw_tail = bytes(buf).rstrip(b"\r")
                yield raw_tail.decode("utf-8", errors="replace")
            break

        start = 0
        while True:
            nl_idx = chunk.find(b"\n", start)
            if nl_idx == -1:
                piece = chunk[start:]
                if not discarding_overflow:
                    if len(buf) + len(piece) > line_cap:
                        allowed = max(0, line_cap - len(buf))
                        if allowed:
                            buf.extend(piece[:allowed])
                        raw_line = bytes(buf).rstrip(b"\r")
                        buf.clear()
                        discarding_overflow = True
                        yield raw_line.decode("utf-8", errors="replace")
                    else:
                        buf.extend(piece)
                break

            piece = chunk[start:nl_idx]
            start = nl_idx + 1
            if discarding_overflow:
                discarding_overflow = False
                buf.clear()
                continue

            if len(buf) + len(piece) > line_cap:
                allowed = max(0, line_cap - len(buf))
                if allowed:
                    buf.extend(piece[:allowed])
                raw_line = bytes(buf).rstrip(b"\r")
                buf.clear()
                yield raw_line.decode("utf-8", errors="replace")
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
) -> None:
    """Terminate *proc* cleanly and kill its entire Windows process tree if needed."""
    if proc.returncode is not None:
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

    plat = platform if platform is not None else sys.platform
    pid = getattr(proc, "pid", None)
    if plat == "win32" and isinstance(pid, int) and pid > 0:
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
    ) -> None:
        self.adapter: ExternalCliAdapterId = adapter
        self._cb = callbacks or CliRunCallbacks()
        self.session_id: str | None = None
        self.error: str | None = None
        self.tool_events_count: int = 0
        self.usage = CliUsage()

        self._text_parts: list[str] = []
        self._claude_turn_streamed: bool = False
        self._claude_started_tool_ids: set[str] = set()
        self._tool_name_by_call_id: dict[str, str] = {}
        self._codex_text_by_item: dict[str, str] = {}
        self._codex_cmd_out_by_item: dict[str, str] = {}
        self._opencode_text_by_part: dict[str, str] = {}
        self._gemini_streamed_deltas: bool = False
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

        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            await self._handle_plain_text_line(line)
            return

        if not isinstance(parsed, dict):
            await self._handle_plain_text_line(line)
            return

        if self.adapter == "claude_code":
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

    argv = build_adapter_command(
        adapter,
        prompt,
        workspace_dir=workspace_dir,
        permission_mode=permission_mode,
        interaction_mode=interaction_mode,
        resume_session_id=resume_session_id,
        attachments=attachments,
    )
    try:
        program, args = resolve_spawn_command(argv, which=which, platform=platform)
    except FileNotFoundError as exc:
        err = _sanitize_audit_string(str(exc))
        return CliRunResult(
            ok=False,
            adapter=adapter,
            exit_code=-1,
            session_id=_sanitize_session_id(resume_session_id),
            error=err,
        )

    spawner = spawn_process if spawn_process is not None else create_subprocess_hidden
    cwd_path = Path(workspace_dir).expanduser().resolve() if workspace_dir is not None else None
    cwd_str = str(cwd_path) if (cwd_path is not None and cwd_path.is_dir()) else None

    proc = await spawner(
        program,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
        cwd=cwd_str,
        env=dict(env) if env is not None else None,
    )

    parser = CliStreamParser(adapter, callbacks=callbacks)
    if resume_session_id:
        parser.session_id = _sanitize_session_id(resume_session_id)

    stderr_chunks: list[str] = []
    stderr_len = 0
    cb = callbacks or CliRunCallbacks()

    async def _read_stdout() -> None:
        if proc.stdout is None:
            return
        async for line in iter_stream_lines(proc.stdout):
            await parser.feed_line(line)

    async def _read_stderr() -> None:
        nonlocal stderr_len
        if proc.stderr is None:
            return
        async for line in iter_stream_lines(proc.stderr):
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
    cancel_watch_task: asyncio.Task[bool] | None = None
    cancelled = False

    try:
        if cancel_event is not None:
            cancel_watch_task = asyncio.create_task(
                cancel_event.wait(), name=f"cli-cancel-{adapter}"
            )
            wait_proc_task = asyncio.create_task(proc.wait(), name=f"cli-wait-{adapter}")
            done, pending = await asyncio.wait(
                {wait_proc_task, cancel_watch_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_watch_task in done and cancel_event.is_set():
                cancelled = True
                wait_proc_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await wait_proc_task
                await terminate_process_tree(
                    proc,
                    grace_seconds=terminate_grace_s,
                    platform=platform,
                    spawn_process=spawn_process,
                )
            else:
                cancel_watch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await cancel_watch_task
                await wait_proc_task
        else:
            await proc.wait()

        if cancelled:
            for reader in (stdout_task, stderr_task):
                if not reader.done():
                    reader.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        else:
            await asyncio.gather(stdout_task, stderr_task)
    except asyncio.CancelledError:
        cancelled = True
        await terminate_process_tree(
            proc,
            grace_seconds=terminate_grace_s,
            platform=platform,
            spawn_process=spawn_process,
        )
        for task in (cancel_watch_task, stdout_task, stderr_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (cancel_watch_task, stdout_task, stderr_task) if t is not None),
            return_exceptions=True,
        )
        raise
    finally:
        if cancel_watch_task is not None and not cancel_watch_task.done():
            cancel_watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await cancel_watch_task
        for reader in (stdout_task, stderr_task):
            if not reader.done():
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await reader
        if proc.returncode is None:
            await terminate_process_tree(
                proc,
                grace_seconds=terminate_grace_s,
                platform=platform,
                spawn_process=spawn_process,
            )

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
        )

    err_msg = parser.error
    if exit_code != 0 and not err_msg:
        err_msg = stderr_tail or f"{adapter} exited with non-zero code {exit_code}."

    ok = exit_code == 0 and err_msg is None
    return CliRunResult(
        ok=ok,
        adapter=adapter,
        exit_code=exit_code,
        session_id=parser.session_id,
        final_text=parser.final_text,
        error=_sanitize_audit_string(err_msg) if err_msg else None,
        cancelled=False,
        usage=parser.usage,
        tool_events_count=parser.tool_events_count,
        stderr_tail=stderr_tail,
    )


__all__ = [
    "ADAPTER_DESCRIPTORS",
    "CliAdapterDescriptor",
    "CliAdapterId",
    "CliRunCallbacks",
    "CliRunResult",
    "CliStreamParser",
    "CliToolEvent",
    "CliUsage",
    "EXTERNAL_CLI_ADAPTERS",
    "ExternalCliAdapterId",
    "build_adapter_command",
    "discover_cli_adapters",
    "format_prompt_with_attachments",
    "get_adapter_descriptor",
    "is_external_cli_adapter",
    "iter_stream_lines",
    "map_codex_sandbox_mode",
    "resolve_cli_executable",
    "resolve_spawn_command",
    "run_cli_adapter",
    "terminate_process_tree",
]
