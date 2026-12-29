"""Unit tests for the headless external CLI subprocess runner and stream parsers."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from clea.harness.cli_runner import (
    CliRunCallbacks,
    CliStreamParser,
    CliToolEvent,
    CliUsage,
    build_adapter_command,
    discover_cli_adapters,
    format_prompt_with_attachments,
    is_external_cli_adapter,
    iter_stream_lines,
    map_codex_sandbox_mode,
    resolve_cli_executable,
    resolve_spawn_command,
    run_cli_adapter,
    terminate_process_tree,
)


class _FakeSubprocess:
    """Deterministic async mock of ``asyncio.subprocess.Process``."""

    def __init__(
        self,
        *,
        stdout_chunks: list[bytes] | None = None,
        stderr_chunks: list[bytes] | None = None,
        returncode: int = 0,
        pid: int = 42424,
        hang: bool = False,
        ignore_terminate: bool = False,
    ) -> None:
        self.pid = pid
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self._target_rc = returncode
        self.returncode: int | None = None
        self._hang = hang
        self._ignore_terminate = ignore_terminate
        self._done_event = asyncio.Event()
        self.terminated = False
        self.killed = False

        if not hang:
            for chunk in stdout_chunks or []:
                self.stdout.feed_data(chunk)
            self.stdout.feed_eof()
            for chunk in stderr_chunks or []:
                self.stderr.feed_data(chunk)
            self.stderr.feed_eof()
            self.returncode = returncode
            self._done_event.set()
        else:
            for chunk in stdout_chunks or []:
                self.stdout.feed_data(chunk)

    def terminate(self) -> None:
        self.terminated = True
        if not self._ignore_terminate:
            self.returncode = -15
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self._done_event.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self._done_event.set()

    async def wait(self) -> int:
        await self._done_event.wait()
        return int(self.returncode or 0)


# ------------------------------------------------------------------ discovery & commands


def test_discover_cli_adapters_with_mocked_which() -> None:
    mapping = {
        "agy.cmd": r"C:\Users\dev\AppData\Local\Programs\Antigravity\agy.cmd",
        "ssh.exe": r"C:\Windows\System32\OpenSSH\ssh.exe",
        "claude": r"C:\Users\dev\AppData\Roaming\npm\claude.cmd",
        "codex.exe": r"C:\tools\codex.exe",
        "gemini": None,
        "opencode": "/usr/local/bin/opencode",
    }

    def _fake_which(name: str) -> str | None:
        return mapping.get(name)

    discovered = discover_cli_adapters(which=_fake_which, platform="win32")
    by_id = {d["adapter"]: d for d in discovered}

    assert set(by_id) == {
        "clea_local",
        "antigravity",
        "antigravity_ssh",
        "claude_code",
        "codex",
        "gemini_cli",
        "opencode",
    }
    assert by_id["clea_local"]["available"] is True
    assert by_id["antigravity"]["available"] is True
    assert by_id["antigravity_ssh"]["available"] is True
    assert by_id["claude_code"]["available"] is True
    assert by_id["claude_code"]["label"] == "Claude Code"
    assert by_id["codex"]["available"] is True
    assert by_id["gemini_cli"]["available"] is False
    assert by_id["opencode"]["available"] is True

    for entry in discovered:
        assert set(entry) == {
            "adapter",
            "label",
            "command",
            "available",
            "version",
            "description",
            "ssh_hosts",
        }

    assert is_external_cli_adapter("claude_code") is True
    assert is_external_cli_adapter("clea_local") is False
    assert (
        resolve_cli_executable("codex", which=_fake_which, platform="win32")
        == r"C:\tools\codex.exe"
    )


def test_build_adapter_commands_all_adapters() -> None:
    claude_cmd = build_adapter_command("claude_code", "Fix failing tests")
    assert claude_cmd == [
        "claude",
        "-p",
        "Fix failing tests",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        "default",
    ]

    claude_resume = build_adapter_command(
        "claude_code",
        "Now run lint",
        resume_session_id="sess-1234",
    )
    assert claude_resume[-2:] == ["--resume", "sess-1234"]
    assert claude_resume[1:3] == ["-p", "Now run lint"]

    codex_ro = build_adapter_command(
        "codex",
        "Inspect code",
        workspace_dir="/repo/app",
        permission_mode="supervised",
    )
    assert codex_ro == [
        "codex",
        "exec",
        "--json",
        "-C",
        "/repo/app",
        "--sandbox",
        "read-only",
        "Inspect code",
    ]

    codex_rw = build_adapter_command(
        "codex",
        "Patch bug",
        workspace_dir="/repo/app",
        permission_mode="auto_workspace_edits",
    )
    assert codex_rw[5:7] == ["--sandbox", "workspace-write"]

    codex_plan = build_adapter_command(
        "codex",
        "Plan changes",
        workspace_dir="/repo/app",
        permission_mode="full_access",
        interaction_mode="plan",
    )
    assert codex_plan[5:7] == ["--sandbox", "read-only"]

    codex_resume = build_adapter_command(
        "codex",
        "Continue",
        workspace_dir="/repo/app",
        permission_mode="auto_safe",
        resume_session_id="thread-99",
    )
    assert codex_resume == [
        "codex",
        "exec",
        "resume",
        "thread-99",
        "--json",
        "-C",
        "/repo/app",
        "--sandbox",
        "workspace-write",
        "Continue",
    ]

    gemini_cmd = build_adapter_command("gemini_cli", "Explain module")
    assert gemini_cmd == [
        "gemini",
        "--approval-mode",
        "default",
        "-p",
        "Explain module",
        "--output-format",
        "stream-json",
    ]

    gemini_resume = build_adapter_command(
        "gemini_cli",
        "Follow up",
        resume_session_id="gem-uuid-1",
    )
    assert gemini_resume == [
        "gemini",
        "--resume",
        "gem-uuid-1",
        "--approval-mode",
        "default",
        "-p",
        "Follow up",
        "--output-format",
        "stream-json",
    ]

    opencode_cmd = build_adapter_command("opencode", "Summarize repo")
    assert opencode_cmd == [
        "opencode",
        "run",
        "--format",
        "json",
        "--agent",
        "build",
        "Summarize repo",
    ]

    opencode_resume = build_adapter_command(
        "opencode",
        "Next step",
        resume_session_id="ses_abc",
    )
    assert opencode_resume == [
        "opencode",
        "run",
        "--format",
        "json",
        "--agent",
        "build",
        "--session",
        "ses_abc",
        "Next step",
    ]

    assert map_codex_sandbox_mode("full_access") == "workspace-write"
    assert map_codex_sandbox_mode("auto_safe") == "workspace-write"
    assert map_codex_sandbox_mode("supervised") == "read-only"
    assert map_codex_sandbox_mode("plan") == "read-only"

    with pytest.raises(ValueError, match="Unsupported external CLI adapter"):
        build_adapter_command("clea_local", "hello")  # type: ignore[arg-type]


def test_format_prompt_with_attachments_bounds_previews() -> None:
    huge = "x" * 10_000
    formatted = format_prompt_with_attachments(
        "Review these files",
        [
            {
                "name": "main.py",
                "path": r"C:\repo\main.py",
                "mime_type": "text/x-python",
                "content_preview": "print('ok')\n",
            },
            {
                "name": "large.log",
                "path": None,
                "mime_type": "text/plain",
                "content_preview": huge,
            },
        ],
        max_total_chars=1200,
        max_preview_chars=300,
    )
    assert "[Attached Files]" in formatted
    assert "main.py (text/x-python)" in formatted
    assert r"Path: C:\repo\main.py" in formatted
    assert "print('ok')" in formatted
    assert "[preview truncated]" in formatted
    assert "[User Request]\nReview these files" in formatted
    assert len(formatted) < 1600


def test_resolve_spawn_command_windows_exe_npm_shim_and_batch_fallback(tmp_path: Path) -> None:
    # 1. Direct .exe runs without cmd.exe
    prog, args = resolve_spawn_command(
        ["codex", "exec", "--json", "hello & world"],
        which=lambda c: r"C:\bin\codex.exe" if c == "codex" else None,
        platform="win32",
    )
    assert prog == r"C:\bin\codex.exe"
    assert args == ["exec", "--json", "hello & world"]

    # 2. Real npm .cmd shim on disk resolves directly to node.exe + cli.js (no cmd.exe!)
    npm_dir = tmp_path / "npm"
    cli_js = npm_dir / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    cli_js.parent.mkdir(parents=True)
    cli_js.write_text("console.log('ok');\n", encoding="utf-8")
    shim = npm_dir / "claude.cmd"
    shim.write_text(
        '@ECHO off\r\n"%_prog%" "%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\r\n',
        encoding="utf-8",
    )
    node_exe = npm_dir / "node.exe"
    node_exe.write_bytes(b"")

    prog2, args2 = resolve_spawn_command(
        ["claude", "-p", 'hello " & echo pwned\nnext line'],
        which=lambda c: str(shim) if c == "claude" else None,
        platform="win32",
    )
    assert prog2 == str(node_exe)
    assert args2[0] == str(cli_js.resolve())
    assert args2[1:] == ["-p", 'hello " & echo pwned\nnext line']

    # 3. Generic .cmd fallback uses cmd.exe /d /s /c with sanitized args
    prog3, args3 = resolve_spawn_command(
        ["gemini", "-p", "foo&calc"],
        which=lambda c: r"C:\tools\gemini.cmd" if c == "gemini" else None,
        platform="win32",
    )
    assert prog3.lower().endswith("cmd.exe")
    assert args3[:4] == ["/d", "/s", "/c", r"C:\tools\gemini.cmd"]
    assert args3[4] == "-p"
    assert "^^^&" in args3[5]

    # 4. Missing executable raises FileNotFoundError
    with pytest.raises(FileNotFoundError):
        resolve_spawn_command(["claude", "-p", "hi"], which=lambda _: None, platform="win32")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows cmd.exe injection test")
def test_windows_generic_cmd_fallback_blocks_shell_injection(tmp_path: Path) -> None:
    shim = tmp_path / "echo_args.cmd"
    marker = tmp_path / "pwned.txt"
    shim_script = (
        f'@echo off\r\n"{sys.executable}" -c '
        '"import sys, json; print(json.dumps(sys.argv[1:]))" %*\r\n'
    )
    shim.write_text(shim_script, encoding="utf-8")

    async def _run() -> None:
        payload = f'hello " & echo PWNED > "{marker}"'
        prog, args = resolve_spawn_command(
            ["gemini", "-p", payload],
            which=lambda c: str(shim) if c == "gemini" else None,
            platform="win32",
        )
        proc = await asyncio.create_subprocess_exec(
            prog,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        assert proc.returncode == 0
        assert not marker.exists()
        parsed = json.loads(out.decode("utf-8").strip())
        assert parsed[0] == "-p"
        assert "PWNED" in parsed[1]

    asyncio.run(_run())


# ------------------------------------------------------------------ NDJSON / JSONL parsers


def test_parse_claude_code_ndjson_stream() -> None:
    sessions: list[str] = []
    deltas: list[str] = []
    tools: list[CliToolEvent] = []
    usages: list[CliUsage] = []

    parser = CliStreamParser(
        "claude_code",
        CliRunCallbacks(
            on_session_id=sessions.append,
            on_text_delta=deltas.append,
            on_tool_event=tools.append,
            on_usage=usages.append,
        ),
    )

    lines = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "claude-sess-42"}),
        json.dumps(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "Hello "},
                },
            }
        ),
        json.dumps(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "world!"},
                },
            }
        ),
        # Final assistant message repeats already-streamed text -> must NOT duplicate text,
        # but MUST emit the tool_use block!
        json.dumps(
            {
                "type": "assistant",
                "session_id": "claude-sess-42",
                "message": {
                    "content": [
                        {"type": "text", "text": "Hello world!"},
                        {
                            "type": "tool_use",
                            "id": "toolu_01",
                            "name": "Read",
                            "input": {"file_path": "README.md"},
                        },
                    ]
                },
            }
        ),
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_01",
                            "content": "File contents ok",
                            "is_error": False,
                        }
                    ]
                },
            }
        ),
        json.dumps(
            {
                "type": "result",
                "session_id": "claude-sess-42",
                "is_error": False,
                "result": "Hello world!",
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 45,
                    "cache_read_input_tokens": 30,
                },
                "total_cost_usd": 0.0025,
            }
        ),
    ]

    async def _run() -> None:
        for line in lines:
            await parser.feed_line(line)
        await parser.finalize()

    asyncio.run(_run())

    assert sessions == ["claude-sess-42"]
    assert "".join(deltas) == "Hello world!"
    assert parser.final_text == "Hello world!"
    assert len(tools) == 2
    assert tools[0].phase == "started" and tools[0].tool_name == "Read"
    assert tools[1].phase == "completed" and tools[1].tool_name == "Read"
    assert tools[1].output == "File contents ok"
    assert len(usages) == 1
    assert usages[0].input_tokens == 120
    assert usages[0].output_tokens == 45
    assert usages[0].cache_read_tokens == 30
    assert usages[0].total_cost_usd == pytest.approx(0.0025)


def test_parse_codex_jsonl_stream() -> None:
    sessions: list[str] = []
    deltas: list[str] = []
    tools: list[CliToolEvent] = []
    cmd_outs: list[tuple[str, str]] = []
    usages: list[CliUsage] = []

    parser = CliStreamParser(
        "codex",
        CliRunCallbacks(
            on_session_id=sessions.append,
            on_text_delta=deltas.append,
            on_tool_event=tools.append,
            on_command_output=lambda s, c: cmd_outs.append((s, c)),
            on_usage=usages.append,
        ),
    )

    lines = [
        json.dumps({"type": "thread.started", "thread_id": "thr_abc123"}),
        json.dumps(
            {
                "type": "item.started",
                "item": {"id": "cmd_1", "type": "command_execution", "command": "pytest -q"},
            }
        ),
        json.dumps(
            {
                "type": "item.updated",
                "item": {
                    "id": "cmd_1",
                    "type": "command_execution",
                    "command": "pytest -q",
                    "aggregated_output": "1 passed\n",
                },
            }
        ),
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "id": "cmd_1",
                    "type": "command_execution",
                    "command": "pytest -q",
                    "aggregated_output": "1 passed\n2 passed\n",
                    "exit_code": 0,
                },
            }
        ),
        json.dumps(
            {
                "type": "item.updated",
                "item": {"id": "msg_1", "type": "agent_message", "text": "All tests "},
            }
        ),
        json.dumps(
            {
                "type": "item.completed",
                "item": {"id": "msg_1", "type": "agent_message", "text": "All tests pass."},
            }
        ),
        json.dumps(
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 500, "cached_input_tokens": 100, "output_tokens": 80},
            }
        ),
    ]

    async def _run() -> None:
        for line in lines:
            await parser.feed_line(line)
        await parser.finalize()

    asyncio.run(_run())

    assert sessions == ["thr_abc123"]
    assert deltas == ["All tests ", "pass."]
    assert parser.final_text == "All tests pass."
    assert cmd_outs == [("stdout", "1 passed\n"), ("stdout", "2 passed\n")]
    assert [t.phase for t in tools] == ["started", "updated", "completed"]
    assert usages[0].input_tokens == 500
    assert usages[0].output_tokens == 80
    assert usages[0].cache_read_tokens == 100


def test_parse_gemini_cli_ndjson_stream() -> None:
    sessions: list[str] = []
    deltas: list[str] = []
    tools: list[CliToolEvent] = []
    usages: list[CliUsage] = []

    parser = CliStreamParser(
        "gemini_cli",
        CliRunCallbacks(
            on_session_id=sessions.append,
            on_text_delta=deltas.append,
            on_tool_event=tools.append,
            on_usage=usages.append,
        ),
    )

    lines = [
        json.dumps({"type": "init", "session_id": "gem-777", "model": "gemini-2.5-pro"}),
        json.dumps({"type": "message", "role": "user", "content": "ignored user echo"}),
        json.dumps(
            {
                "type": "tool_use",
                "tool_name": "read_file",
                "tool_id": "t1",
                "parameters": {"path": "a.py"},
            }
        ),
        json.dumps({"type": "tool_result", "tool_id": "t1", "status": "success", "output": "ok"}),
        json.dumps({"type": "message", "role": "assistant", "content": "Part 1 ", "delta": True}),
        json.dumps({"type": "message", "role": "assistant", "content": "Part 2", "delta": True}),
        json.dumps(
            {"type": "message", "role": "assistant", "content": "Part 1 Part 2", "delta": False}
        ),
        json.dumps(
            {
                "type": "result",
                "status": "success",
                "stats": {
                    "models": {
                        "gemini-2.5-pro": {
                            "tokens": {"prompt": 300, "candidates": 60, "cached": 10}
                        }
                    }
                },
            }
        ),
    ]

    async def _run() -> None:
        for line in lines:
            await parser.feed_line(line)
        await parser.finalize()

    asyncio.run(_run())

    assert sessions == ["gem-777"]
    assert deltas == ["Part 1 ", "Part 2"]
    assert parser.final_text == "Part 1 Part 2"
    assert len(tools) == 2
    assert tools[0].tool_name == "read_file" and tools[0].phase == "started"
    assert tools[1].tool_name == "read_file" and tools[1].phase == "completed"
    assert usages[0].input_tokens == 300
    assert usages[0].output_tokens == 60
    assert usages[0].cache_read_tokens == 10


def test_parse_opencode_jsonl_and_plain_text_fallback() -> None:
    sessions: list[str] = []
    deltas: list[str] = []
    tools: list[CliToolEvent] = []
    usages: list[CliUsage] = []
    cmd_outs: list[tuple[str, str]] = []

    parser = CliStreamParser(
        "opencode",
        CliRunCallbacks(
            on_session_id=sessions.append,
            on_text_delta=deltas.append,
            on_tool_event=tools.append,
            on_command_output=lambda s, c: cmd_outs.append((s, c)),
            on_usage=usages.append,
        ),
    )

    lines = [
        json.dumps(
            {"type": "text", "sessionID": "ses_oc_1", "part": {"id": "p1", "text": "Checking "}}
        ),
        json.dumps(
            {
                "type": "text",
                "sessionID": "ses_oc_1",
                "part": {"id": "p1", "text": "Checking files..."},
            }
        ),
        json.dumps(
            {
                "type": "tool_use",
                "sessionID": "ses_oc_1",
                "part": {
                    "callID": "call_9",
                    "tool": "bash",
                    "state": {
                        "status": "completed",
                        "input": {"command": "ls"},
                        "output": "a.py\n",
                    },
                },
            }
        ),
        "Plain non-JSON diagnostic line",
        json.dumps(
            {
                "type": "step_finish",
                "sessionID": "ses_oc_1",
                "part": {
                    "cost": 0.01,
                    "tokens": {"input": 210, "output": 90, "cache": {"read": 15, "write": 5}},
                },
            }
        ),
    ]

    async def _run() -> None:
        for line in lines:
            await parser.feed_line(line)
        await parser.finalize()

    asyncio.run(_run())

    assert sessions == ["ses_oc_1"]
    assert deltas == ["Checking ", "files...", "Plain non-JSON diagnostic line\n"]
    assert cmd_outs == [("stdout", "Plain non-JSON diagnostic line\n")]
    assert len(tools) == 1 and tools[0].tool_name == "bash" and tools[0].phase == "completed"
    assert usages[0].input_tokens == 210
    assert usages[0].output_tokens == 90
    assert usages[0].cache_read_tokens == 15
    assert usages[0].cache_write_tokens == 5
    assert usages[0].total_cost_usd == pytest.approx(0.01)


# ------------------------------------------------------------------ safety & lifecycle


def test_secret_redaction_across_all_callbacks_and_stderr() -> None:
    secret_openai = "sk-proj1234567890abcdefghijklmnop"
    secret_google = "AIzaSyD1234567890abcdefghijklmnopqrstuvwxyz"
    deltas: list[str] = []
    tools: list[CliToolEvent] = []
    outputs: list[tuple[str, str]] = []

    stdout_lines = [
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "text", "text": f"Found key {secret_openai} in config"},
                        {
                            "type": "tool_use",
                            "id": "t1",
                            "name": "bash",
                            "input": {
                                "api_key": "supersecret",
                                "cmd": f"curl -H 'Authorization: Bearer {secret_openai}'",
                            },
                        },
                    ]
                },
            }
        )
        + "\n",
    ]
    stderr_lines = [f"Warning: leaked {secret_google} and password=mysecretpw\n"]

    async def _run() -> Any:
        fake_proc = _FakeSubprocess(
            stdout_chunks=[line.encode("utf-8") for line in stdout_lines],
            stderr_chunks=[line.encode("utf-8") for line in stderr_lines],
            returncode=0,
        )

        async def _fake_spawn(*args: Any, **kwargs: Any) -> Any:
            return fake_proc

        return await run_cli_adapter(
            adapter="claude_code",
            prompt="audit",
            callbacks=CliRunCallbacks(
                on_text_delta=deltas.append,
                on_tool_event=tools.append,
                on_command_output=lambda s, c: outputs.append((s, c)),
            ),
            spawn_process=_fake_spawn,
            which=lambda c: "/usr/bin/claude",
            platform="linux",
        )

    result = asyncio.run(_run())

    assert result.ok is True
    assert secret_openai not in result.final_text
    assert secret_openai not in "".join(deltas)
    assert "[REDACTED]" in result.final_text
    assert tools[0].arguments["api_key"] == "[REDACTED]"
    assert secret_openai not in str(tools[0].arguments)
    assert secret_google not in result.stderr_tail
    assert "mysecretpw" not in result.stderr_tail
    assert all(secret_google not in chunk for _, chunk in outputs)


def test_iter_stream_lines_handles_lines_exceeding_asyncio_limit() -> None:
    """Lines far exceeding asyncio StreamReader's 64 KiB readline() cap must parse cleanly."""
    payload_text = "A" * (220 * 1024)
    huge_event = json.dumps(
        {
            "type": "result",
            "session_id": "long-line-sess",
            "is_error": False,
            "result": payload_text,
        }
    )
    raw = (huge_event + "\n").encode("utf-8")

    async def _run() -> list[str]:
        reader = asyncio.StreamReader(limit=64 * 1024)
        # Feed in 17 KiB chunks to exercise multi-chunk accumulation
        for idx in range(0, len(raw), 17 * 1024):
            reader.feed_data(raw[idx : idx + 17 * 1024])
        reader.feed_eof()
        return [line async for line in iter_stream_lines(reader)]

    lines = asyncio.run(_run())
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["session_id"] == "long-line-sess"
    assert len(parsed["result"]) == 220 * 1024


def test_run_cli_adapter_nonzero_exit_and_missing_binary() -> None:
    async def _run_nonzero() -> Any:
        fake_proc = _FakeSubprocess(
            stdout_chunks=[
                (json.dumps({"type": "thread.started", "thread_id": "thr_err"}) + "\n").encode(
                    "utf-8"
                )
            ],
            stderr_chunks=[b"fatal: auth expired token=secret12345\n"],
            returncode=2,
        )

        async def _fake_spawn(*args: Any, **kwargs: Any) -> Any:
            return fake_proc

        return await run_cli_adapter(
            adapter="codex",
            prompt="do work",
            spawn_process=_fake_spawn,
            which=lambda c: "/usr/bin/codex",
            platform="linux",
        )

    res = asyncio.run(_run_nonzero())
    assert res.ok is False
    assert res.exit_code == 2
    assert res.session_id == "thr_err"
    assert res.error is not None
    assert "secret12345" not in res.error
    assert "[REDACTED]" in res.error

    missing = asyncio.run(
        run_cli_adapter(
            adapter="claude_code",
            prompt="hello",
            which=lambda _: None,
            platform="win32",
        )
    )
    assert missing.ok is False
    assert missing.exit_code == -1
    assert "not found" in (missing.error or "").lower()


def test_cancellation_triggers_windows_taskkill_tree_cleanup() -> None:
    spawned_cmds: list[tuple[Any, ...]] = []

    async def _run() -> tuple[Any, _FakeSubprocess]:
        hanging_proc = _FakeSubprocess(hang=True, ignore_terminate=True, pid=98765)
        killer_proc = _FakeSubprocess(returncode=0, pid=11111)

        async def _fake_spawn(program: str, *args: str, **kwargs: Any) -> Any:
            spawned_cmds.append((program, *args))
            if program == "taskkill":
                return killer_proc
            return hanging_proc

        cancel_ev = asyncio.Event()
        task = asyncio.create_task(
            run_cli_adapter(
                adapter="claude_code",
                prompt="long task",
                cancel_event=cancel_ev,
                spawn_process=_fake_spawn,
                which=lambda c: r"C:\bin\claude.exe",
                platform="win32",
                terminate_grace_s=0.02,
            )
        )
        await asyncio.sleep(0.03)
        cancel_ev.set()
        return (await task, hanging_proc)

    res, hanging_proc = asyncio.run(_run())
    assert res.ok is False
    assert res.cancelled is True
    assert hanging_proc.terminated is True
    assert hanging_proc.killed is True
    assert any(cmd == ("taskkill", "/PID", "98765", "/T", "/F") for cmd in spawned_cmds)


def test_task_cancellation_terminates_process_and_reraises() -> None:
    async def _run() -> _FakeSubprocess:
        hanging_proc = _FakeSubprocess(hang=True, ignore_terminate=False, pid=55555)

        async def _fake_spawn(*args: Any, **kwargs: Any) -> Any:
            return hanging_proc

        task = asyncio.create_task(
            run_cli_adapter(
                adapter="gemini_cli",
                prompt="stream forever",
                spawn_process=_fake_spawn,
                which=lambda c: "/usr/bin/gemini",
                platform="linux",
                terminate_grace_s=0.05,
            )
        )
        await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return hanging_proc

    hanging_proc = asyncio.run(_run())
    assert hanging_proc.terminated is True


def test_terminate_process_tree_noop_when_already_exited() -> None:
    async def _run() -> _FakeSubprocess:
        exited = _FakeSubprocess(returncode=0, pid=1234)
        await terminate_process_tree(exited, grace_seconds=0.01)  # type: ignore[arg-type]
        return exited

    exited = asyncio.run(_run())
    assert exited.terminated is False
    assert exited.killed is False


# ------------------------------------------------------------------ Phase 2: HarnessEngine & RPCs


def _make_test_engine(
    tmp_path: Path,
    *,
    events: list[Any],
    spawn_process: Any,
    which: Any,
    platform: str = "linux",
) -> Any:
    from clea.harness.engine import HarnessEngine
    from clea.harness.store import HarnessEventStore
    from clea.tools.registry import AuditLogger, ToolRegistry

    store = HarnessEventStore(db_path=tmp_path / "harness.db")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit.jsonl"))
    return HarnessEngine(
        store=store,
        registry=registry,
        on_event=events.append,
        delta_flush_interval_s=0.01,
        cli_spawn_process=spawn_process,
        cli_which=which,
        cli_platform=platform,
    )


def test_engine_external_cli_spawn_stream_and_followup_resume(tmp_path: Path) -> None:
    from clea.core.protocol import HarnessAttachment, HarnessRunCreateParams

    spawned_calls: list[tuple[str, tuple[str, ...]]] = []
    events: list[Any] = []

    async def _run() -> None:
        turn_idx = 0

        async def _fake_spawn(program: str, *args: str, **kwargs: Any) -> Any:
            nonlocal turn_idx
            turn_idx += 1
            spawned_calls.append((program, args))
            if turn_idx == 1:
                stdout_lines = [
                    json.dumps(
                        {"type": "system", "subtype": "init", "session_id": "claude-live-1"}
                    ),
                    json.dumps(
                        {
                            "type": "stream_event",
                            "event": {
                                "type": "content_block_delta",
                                "delta": {"type": "text_delta", "text": "Inspecting "},
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "stream_event",
                            "event": {
                                "type": "content_block_delta",
                                "delta": {"type": "text_delta", "text": "repo..."},
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "session_id": "claude-live-1",
                            "message": {
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "id": "call_1",
                                        "name": "Read",
                                        "input": {"path": "app.py"},
                                    }
                                ]
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "user",
                            "message": {
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "call_1",
                                        "content": "def main(): pass",
                                        "is_error": False,
                                    }
                                ]
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "result",
                            "session_id": "claude-live-1",
                            "is_error": False,
                            "result": "Inspecting repo...",
                            "usage": {"input_tokens": 111, "output_tokens": 22},
                        }
                    ),
                ]
                return _FakeSubprocess(
                    stdout_chunks=[(line + "\n").encode("utf-8") for line in stdout_lines],
                    stderr_chunks=[b"cli debug note\n"],
                    returncode=0,
                )

            stdout_lines = [
                json.dumps(
                    {
                        "type": "result",
                        "session_id": "claude-live-1",
                        "is_error": False,
                        "result": "Added unit tests.",
                        "usage": {"input_tokens": 50, "output_tokens": 15},
                    }
                )
            ]
            return _FakeSubprocess(
                stdout_chunks=[(line + "\n").encode("utf-8") for line in stdout_lines],
                returncode=0,
            )

        engine = _make_test_engine(
            tmp_path,
            events=events,
            spawn_process=_fake_spawn,
            which=lambda c: "/usr/bin/claude" if c == "claude" else None,
        )
        try:
            att1 = HarnessAttachment(
                name="spec.md",
                path=str(tmp_path / "spec.md"),
                mime_type="text/markdown",
                size_bytes=12,
                content_preview="# Spec v1",
            )
            summary = await engine.create_run(
                HarnessRunCreateParams(
                    goal="Inspect repository",
                    adapter="claude_code",
                    workspace_path=str(tmp_path),
                    attachments=[att1],
                )
            )
            assert summary.adapter == "claude_code"
            rid = summary.run_id

            # Wait for turn 1 completion
            for _ in range(100):
                snap = engine.run_snapshot(rid)
                assert snap is not None
                if snap.run.status in ("succeeded", "failed"):
                    break
                await asyncio.sleep(0.02)

            snap1 = engine.run_snapshot(rid)
            assert snap1 is not None
            assert snap1.run.status == "succeeded"
            assert snap1.run.adapter == "claude_code"
            assert snap1.run.cli_session_id == "claude-live-1"
            assert snap1.run.input_tokens == 111
            assert snap1.run.output_tokens == 22
            assert snap1.run.steps_taken == 1
            assert len(snap1.run.attachments) == 1
            assert any(e.event == "harness.item_delta" for e in events)
            assert any(e.event == "harness.command_output" for e in events)
            assert any(
                e.event == "harness.run_updated"
                and e.data.cli_session_id == "claude-live-1"
                and e.data.adapter == "claude_code"
                for e in events
            )

            # Follow-up turn via steer_run on the SAME run_id resumes claude-live-1!
            att2 = HarnessAttachment(
                name="test_plan.txt",
                mime_type="text/plain",
                size_bytes=10,
                content_preview="Add pytest",
            )
            steer_res = await engine.steer_run(
                rid,
                "Now write unit tests",
                attachments=[att2],
            )
            assert steer_res["ok"] is True
            assert steer_res["accepted"] is True

            for _ in range(100):
                snap2 = engine.run_snapshot(rid)
                assert snap2 is not None
                if snap2.run.status in ("succeeded", "failed") and len(spawned_calls) >= 2:
                    if any("Added unit tests." in it.text for it in snap2.items):
                        break
                await asyncio.sleep(0.02)

            snap2 = engine.run_snapshot(rid)
            assert snap2 is not None
            assert snap2.run.status == "succeeded"
            assert snap2.run.input_tokens == 161
            assert snap2.run.output_tokens == 37
            assert [a.name for a in snap2.run.attachments] == ["spec.md", "test_plan.txt"]
            assert any(
                it.kind == "steering" and it.text == "Now write unit tests" for it in snap2.items
            )
            assert any("Added unit tests." in it.text for it in snap2.items)

            # Verify turn 2 used --resume claude-live-1 and included att2 in prompt
            assert len(spawned_calls) == 2
            _, turn2_args = spawned_calls[1]
            assert "--resume" in turn2_args
            resume_pos = turn2_args.index("--resume")
            assert turn2_args[resume_pos + 1] == "claude-live-1"
            p_pos = turn2_args.index("-p")
            assert "test_plan.txt" in turn2_args[p_pos + 1]
            assert "Now write unit tests" in turn2_args[p_pos + 1]
        finally:
            await engine.close()

    asyncio.run(_run())


def test_engine_external_cli_midflight_steer_queues_and_resumes(tmp_path: Path) -> None:
    from clea.core.protocol import HarnessRunCreateParams

    events: list[Any] = []
    spawned_calls: list[tuple[str, tuple[str, ...]]] = []

    async def _run() -> None:
        release_turn1 = asyncio.Event()
        turn_count = 0

        async def _fake_spawn(program: str, *args: str, **kwargs: Any) -> Any:
            nonlocal turn_count
            turn_count += 1
            spawned_calls.append((program, args))
            if turn_count == 1:
                proc = _FakeSubprocess(hang=True, pid=20001)
                proc.stdout.feed_data(
                    (
                        json.dumps({"type": "thread.started", "thread_id": "thr-mid-1"}) + "\n"
                    ).encode("utf-8")
                )

                async def _finish_later() -> None:
                    await release_turn1.wait()
                    proc.stdout.feed_data(
                        (
                            json.dumps(
                                {
                                    "type": "item.completed",
                                    "item": {
                                        "id": "m1",
                                        "type": "agent_message",
                                        "text": "Turn 1 done.",
                                    },
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                    proc.stdout.feed_eof()
                    proc.stderr.feed_eof()
                    proc.returncode = 0
                    proc._done_event.set()

                asyncio.create_task(_finish_later())
                return proc

            return _FakeSubprocess(
                stdout_chunks=[
                    (
                        json.dumps(
                            {
                                "type": "item.completed",
                                "item": {
                                    "id": "m2",
                                    "type": "agent_message",
                                    "text": "Queued turn 2 done.",
                                },
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                ],
                returncode=0,
            )

        engine = _make_test_engine(
            tmp_path,
            events=events,
            spawn_process=_fake_spawn,
            which=lambda c: "/usr/bin/codex" if c == "codex" else None,
        )
        try:
            summary = await engine.create_run(
                HarnessRunCreateParams(
                    goal="Start turn 1",
                    adapter="codex",
                    workspace_path=str(tmp_path),
                    permission_mode="auto_workspace_edits",
                )
            )
            rid = summary.run_id
            await asyncio.sleep(0.05)

            steer_out = await engine.steer_run(rid, "Queued follow-up")
            assert steer_out["ok"] is True
            assert "queued" in steer_out["message"].lower()

            release_turn1.set()
            for _ in range(100):
                snap = engine.run_snapshot(rid)
                assert snap is not None
                if snap.run.status in ("succeeded", "failed"):
                    break
                await asyncio.sleep(0.02)

            snap = engine.run_snapshot(rid)
            assert snap is not None
            assert snap.run.status == "succeeded"
            assert len(spawned_calls) == 2
            assert spawned_calls[1][1][:3] == ("exec", "resume", "thr-mid-1")
            assert any("Queued turn 2 done." in it.text for it in snap.items)
        finally:
            await engine.close()

    asyncio.run(_run())


def test_engine_external_cli_cancel_terminates_process(tmp_path: Path) -> None:
    from clea.core.protocol import HarnessRunCreateParams

    events: list[Any] = []

    async def _run() -> None:
        proc_holder: list[_FakeSubprocess] = []

        async def _fake_spawn(program: str, *args: str, **kwargs: Any) -> Any:
            proc = _FakeSubprocess(hang=True, ignore_terminate=False, pid=30001)
            proc_holder.append(proc)
            return proc

        engine = _make_test_engine(
            tmp_path,
            events=events,
            spawn_process=_fake_spawn,
            which=lambda c: "/usr/bin/gemini" if c == "gemini" else None,
        )
        try:
            summary = await engine.create_run(
                HarnessRunCreateParams(goal="Run indefinitely", adapter="gemini_cli")
            )
            rid = summary.run_id
            await asyncio.sleep(0.05)

            cancel_res = await engine.cancel_run(rid, reason="user_stopped")
            assert cancel_res["ok"] is True
            assert cancel_res["cancelled"] is True
            assert cancel_res["status"] == "cancelled"
            assert proc_holder and proc_holder[0].terminated is True
            assert rid not in engine.active_run_ids()

            snap = engine.run_snapshot(rid)
            assert snap is not None
            assert snap.run.status == "cancelled"
        finally:
            await engine.close()

    asyncio.run(_run())


def test_projects_and_adapters_rpcs_and_shell_snapshot(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from clea.core.protocol import (
        HarnessAdaptersListRequest,
        HarnessProjectAddParams,
        HarnessProjectAddRequest,
        HarnessProjectRemoveParams,
        HarnessProjectRemoveRequest,
        HarnessProjectsListRequest,
        HarnessShellSnapshotRequest,
    )
    from clea.harness.rpc import dispatch_harness_request

    events: list[Any] = []
    responses: list[tuple[Any, Any]] = []
    audit_events: list[tuple[str, dict[str, Any]]] = []

    proj_dir = tmp_path / "my-project"
    proj_dir.mkdir()
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("hi", encoding="utf-8")

    async def _run() -> None:
        engine = _make_test_engine(
            tmp_path,
            events=events,
            spawn_process=None,
            which=lambda c: "/usr/bin/claude" if c == "claude" else None,
        )

        class _FakeDaemon:
            def __init__(self) -> None:
                self.harness_engine = engine

            async def _respond(
                self, ws: Any, req: Any, result: Any = None, error: str | None = None
            ) -> None:
                responses.append((result, error))

            def _audit_log(self, action: str, **kwargs: Any) -> None:
                audit_events.append((action, kwargs))

        daemon = _FakeDaemon()
        conn = SimpleNamespace(ws=None)

        try:
            # 1. adapters_list
            assert (
                await dispatch_harness_request(daemon, conn, HarnessAdaptersListRequest()) is True
            )
            res_adapters, err = responses.pop()
            assert err is None
            by_id = {a.adapter: a for a in res_adapters.adapters}
            assert by_id["clea_local"].available is True
            assert by_id["claude_code"].available is True
            assert by_id["codex"].available is False

            # 2. project_add rejects non-existent directory and regular file
            assert (
                await dispatch_harness_request(
                    daemon,
                    conn,
                    HarnessProjectAddRequest(
                        params=HarnessProjectAddParams(path=str(tmp_path / "missing"))
                    ),
                )
                is True
            )
            _, err_missing = responses.pop()
            assert err_missing is not None and "does not exist" in err_missing

            assert (
                await dispatch_harness_request(
                    daemon,
                    conn,
                    HarnessProjectAddRequest(params=HarnessProjectAddParams(path=str(not_a_dir))),
                )
                is True
            )
            _, err_file = responses.pop()
            assert err_file is not None and "not a directory" in err_file

            # 3. project_add succeeds for valid directory
            assert (
                await dispatch_harness_request(
                    daemon,
                    conn,
                    HarnessProjectAddRequest(
                        params=HarnessProjectAddParams(path=str(proj_dir), name="My App")
                    ),
                )
                is True
            )
            res_add, err_add = responses.pop()
            assert err_add is None
            assert res_add.project.name == "My App"
            assert res_add.project.path == str(proj_dir.resolve())
            pid = res_add.project.project_id

            # 4. projects_list + shell_snapshot include persisted project and adapters
            assert (
                await dispatch_harness_request(daemon, conn, HarnessProjectsListRequest()) is True
            )
            res_list, err_list = responses.pop()
            assert err_list is None
            assert len(res_list.projects) == 1
            assert res_list.projects[0].project_id == pid

            assert (
                await dispatch_harness_request(daemon, conn, HarnessShellSnapshotRequest()) is True
            )
            res_snap, err_snap = responses.pop()
            assert err_snap is None
            assert len(res_snap.projects) == 1
            assert res_snap.projects[0].project_id == pid
            assert len(res_snap.adapters) == 7

            # 5. project_remove deletes it cleanly
            assert (
                await dispatch_harness_request(
                    daemon,
                    conn,
                    HarnessProjectRemoveRequest(params=HarnessProjectRemoveParams(project_id=pid)),
                )
                is True
            )
            res_rm, err_rm = responses.pop()
            assert err_rm is None
            assert res_rm.removed is True

            assert (
                await dispatch_harness_request(
                    daemon,
                    conn,
                    HarnessProjectRemoveRequest(params=HarnessProjectRemoveParams(project_id=pid)),
                )
                is True
            )
            res_rm2, _ = responses.pop()
            assert res_rm2.removed is False
        finally:
            await engine.close()

    asyncio.run(_run())
