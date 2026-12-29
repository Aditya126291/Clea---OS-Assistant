"""Comprehensive mocked unit tests for Antigravity local & SSH CLI adapters."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from clea.harness.cli_runner import (
    CliRunCallbacks,
    CliStreamParser,
    CliToolEvent,
    CliUsage,
    build_adapter_command,
    build_antigravity_flags,
    discover_cli_adapters,
    format_ssh_workspace_uri,
    is_external_cli_adapter,
    is_ssh_workspace_uri,
    parse_ssh_config_hosts,
    parse_ssh_workspace_uri,
    run_cli_adapter,
)
from clea.harness.store import HarnessEventStore
from clea.tools.subprocess_utils import CREATE_NO_WINDOW, hidden_subprocess_kwargs


class _FakeStdin:
    """Async mock stdin writer recording written NDJSON frames and close events."""

    def __init__(self, on_write: Any = None, on_close: Any = None) -> None:
        self.frames: list[str] = []
        self.closed = False
        self.eof_written = False
        self._buf = bytearray()
        self._on_write = on_write
        self._on_close = on_close

    def write(self, data: bytes) -> None:
        self._buf.extend(data)
        while b"\n" in self._buf:
            idx = self._buf.index(b"\n")
            line = bytes(self._buf[:idx]).decode("utf-8")
            del self._buf[: idx + 1]
            self.frames.append(line)
            if self._on_write is not None:
                self._on_write(line)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def can_write_eof(self) -> bool:
        return True

    def write_eof(self) -> None:
        self.eof_written = True

    def close(self) -> None:
        self.closed = True
        if self._on_close is not None:
            self._on_close()


class _FakeSubprocess:
    """Deterministic async mock of ``asyncio.subprocess.Process`` with optional stdin."""

    def __init__(
        self,
        *,
        stdout_chunks: list[bytes] | None = None,
        stderr_chunks: list[bytes] | None = None,
        returncode: int = 0,
        pid: int = 51515,
        hang: bool = False,
        ignore_terminate: bool = False,
        stdin: _FakeStdin | None = None,
    ) -> None:
        self.pid = pid
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdin = stdin
        self.returncode: int | None = None
        self._target_rc = returncode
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

    def finish(self, returncode: int = 0) -> None:
        if self.returncode is not None:
            return
        self.returncode = returncode
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self._done_event.set()

    def terminate(self) -> None:
        self.terminated = True
        if not self._ignore_terminate:
            self.finish(-15)

    def kill(self) -> None:
        self.killed = True
        self.finish(-9)

    async def wait(self) -> int:
        await self._done_event.wait()
        return int(self.returncode or 0)


# ------------------------------------------------------------------ SSH URI helpers


def test_ssh_workspace_uri_parse_and_format() -> None:
    assert is_ssh_workspace_uri("ssh://devbox/home/dev/repo") is True
    assert is_ssh_workspace_uri("  ssh://devbox  ") is True
    assert is_ssh_workspace_uri(r"C:\Projects\Clea") is False
    assert is_ssh_workspace_uri(None) is False

    assert parse_ssh_workspace_uri("ssh://devbox/home/dev/app") == ("devbox", "/home/dev/app")
    assert parse_ssh_workspace_uri("ssh://devbox//srv/app") == ("devbox", "/srv/app")
    assert parse_ssh_workspace_uri("ssh://devbox/~/app") == ("devbox", "~/app")
    assert parse_ssh_workspace_uri("ssh://devbox/~") == ("devbox", "~")
    assert parse_ssh_workspace_uri("ssh://devbox") == ("devbox", "")
    assert parse_ssh_workspace_uri("ssh://devbox/") == ("devbox", "")

    assert format_ssh_workspace_uri("devbox") == "ssh://devbox"
    assert format_ssh_workspace_uri("devbox", "") == "ssh://devbox"
    assert format_ssh_workspace_uri("devbox", "~/app") == "ssh://devbox/~/app"
    assert format_ssh_workspace_uri("devbox", "/home/dev/app") == "ssh://devbox/home/dev/app"
    assert format_ssh_workspace_uri("devbox", "home/dev/app") == "ssh://devbox/home/dev/app"


@pytest.mark.parametrize(
    "bad_uri",
    [
        "",
        "http://devbox/app",
        "ssh://-oProxyCommand=calc/app",
        "ssh://host;whoami/app",
        "ssh://host`id`/app",
        "ssh://user@host/app",
        "ssh://bad host/app",
        'ssh://host"/app',
        "ssh://devbox/home/dev\nrm -rf /",
        "ssh://devbox/home/dev\x00evil",
    ],
)
def test_ssh_workspace_uri_rejects_injection_and_invalid_inputs(bad_uri: str) -> None:
    with pytest.raises(ValueError):
        parse_ssh_workspace_uri(bad_uri)


def test_format_ssh_workspace_uri_rejects_invalid_host() -> None:
    with pytest.raises(ValueError):
        format_ssh_workspace_uri("-oBatchMode=no", "/tmp/repo")
    with pytest.raises(ValueError):
        format_ssh_workspace_uri("devbox", "/tmp/repo\nwhoami")


# ------------------------------------------------------------------ ~/.ssh/config parser


def test_parse_ssh_config_hosts_safe_fields_includes_and_secret_isolation(tmp_path: Path) -> None:
    ssh_dir = tmp_path / ".ssh"
    conf_d = ssh_dir / "conf.d"
    conf_d.mkdir(parents=True)

    nested = ssh_dir / "nested"
    nested.mkdir(parents=True)

    # Create a fake private key that MUST NEVER be read or exposed
    secret_key = ssh_dir / "id_ed25519"
    secret_key.write_text("PRIVATE-KEY-SUPER-SECRET-BODY", encoding="utf-8")

    # Nested include chain (depth 1 -> depth 2 -> depth 3 -> depth 4 ignored)
    (nested / "depth4.conf").write_text(
        "Host too-deep\n  HostName 10.0.0.99\n",
        encoding="utf-8",
    )
    (nested / "depth3.conf").write_text(
        f"Include {(nested / 'depth4.conf').as_posix()}\nHost d3-host\n  HostName 10.0.0.3\n",
        encoding="utf-8",
    )
    (nested / "depth2.conf").write_text(
        "Include depth3.conf\nHost d2-host\n  HostName 10.0.0.2\n",
        encoding="utf-8",
    )
    (conf_d / "extra.conf").write_text(
        f"Include {(nested / 'depth2.conf').as_posix()}\n"
        "Host staging staging-alt\n"
        "  HostName staging.example.internal\n"
        "  User deployer\n"
        "  Port 2222\n"
        f"  IdentityFile {secret_key}\n",
        encoding="utf-8",
    )

    main_cfg = ssh_dir / "config"
    main_cfg.write_text(
        "# Main config\n"
        "Include conf.d/*.conf\n"
        "Include missing-dir/*.conf\n"
        f"Include {secret_key}\n"
        "Host * !blocked ?temp\n"
        "  ServerAliveInterval 60\n"
        "Host devbox devbox-alias\n"
        "  HostName=dev.example.internal\n"
        "  User coder\n"
        "  Port 2200\n"
        f"  IdentityFile {secret_key}\n"
        "  ProxyCommand nc %h %p\n"
        "Match host *.internal\n"
        "  Port 9999\n"
        "Host devbox\n"
        "  HostName duplicate-ignored.internal\n"
        "Host bad-port\n"
        "  Port 99999\n",
        encoding="utf-8",
    )

    hosts = parse_ssh_config_hosts(main_cfg)
    by_alias = {h["alias"]: h for h in hosts}

    assert list(by_alias) == [
        "d3-host",
        "d2-host",
        "staging",
        "staging-alt",
        "devbox",
        "devbox-alias",
        "bad-port",
    ]
    assert "too-deep" not in by_alias
    assert by_alias["devbox"] == {
        "alias": "devbox",
        "hostname": "dev.example.internal",
        "user": "coder",
        "port": 2200,
    }
    assert by_alias["staging"] == {
        "alias": "staging",
        "hostname": "staging.example.internal",
        "user": "deployer",
        "port": 2222,
    }
    assert by_alias["bad-port"]["port"] is None

    serialized = json.dumps(hosts)
    assert "PRIVATE-KEY-SUPER-SECRET-BODY" not in serialized
    assert "id_ed25519" not in serialized
    assert "ProxyCommand" not in serialized
    assert "identity" not in serialized.lower()

    assert parse_ssh_config_hosts(tmp_path / "does-not-exist") == []


# ------------------------------------------------------------------ discovery & env overrides


def test_discover_antigravity_and_ssh_adapters_and_env_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "ssh_config"
    cfg.write_text("Host remote-dev\n  HostName 192.0.2.10\n  User alice\n", encoding="utf-8")

    # 1. Standard PATH discovery (.cmd/.exe on Windows)
    monkeypatch.delenv("ANTIGRAVITY_BIN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_SSH_BIN", raising=False)
    discovered = discover_cli_adapters(
        which=lambda name: {
            "agy.cmd": r"C:\tools\agy.cmd",
            "ssh.exe": r"C:\Windows\System32\OpenSSH\ssh.exe",
        }.get(name),
        platform="win32",
        ssh_config_path=cfg,
    )
    by_id = {d["adapter"]: d for d in discovered}
    assert by_id["antigravity"]["available"] is True
    assert by_id["antigravity"]["command"] == "agy"
    assert by_id["antigravity"]["ssh_hosts"] == []
    assert by_id["antigravity_ssh"]["available"] is True
    assert by_id["antigravity_ssh"]["command"] == "ssh"
    assert by_id["antigravity_ssh"]["ssh_hosts"] == [
        {"alias": "remote-dev", "hostname": "192.0.2.10", "user": "alice", "port": None}
    ]
    assert is_external_cli_adapter("antigravity") is True
    assert is_external_cli_adapter("antigravity_ssh") is True

    # 2. ANTIGRAVITY_BIN / ANTIGRAVITY_SSH_BIN overrides pointing to files on disk
    fake_agy = tmp_path / "custom-agy.exe"
    fake_ssh = tmp_path / "custom-ssh.exe"
    fake_agy.write_bytes(b"")
    fake_ssh.write_bytes(b"")
    monkeypatch.setenv("ANTIGRAVITY_BIN", str(fake_agy))
    monkeypatch.setenv("ANTIGRAVITY_SSH_BIN", str(fake_ssh))

    discovered_env = discover_cli_adapters(
        which=lambda _: None,
        platform="win32",
        ssh_config_path=cfg,
    )
    by_id_env = {d["adapter"]: d for d in discovered_env}
    assert by_id_env["antigravity"]["available"] is True
    assert by_id_env["antigravity_ssh"]["available"] is True


# ------------------------------------------------------------------ permission flags & commands


def test_build_antigravity_flags_permission_mapping() -> None:
    assert build_antigravity_flags("supervised", "execute") == ["--sandbox"]
    assert build_antigravity_flags("auto_workspace_edits", "execute") == [
        "--mode",
        "accept-edits",
        "--sandbox",
    ]
    assert build_antigravity_flags("auto_safe", "execute") == ["--mode", "auto", "--sandbox"]
    assert build_antigravity_flags("full_access", "execute") == [
        "--mode",
        "auto",
        "--dangerously-skip-permissions",
    ]
    # Plan mode never passes --dangerously-skip-permissions even if full_access is requested
    assert build_antigravity_flags("full_access", "plan") == ["--mode", "plan", "--sandbox"]
    assert build_antigravity_flags("auto_safe", "execute", "conv-42") == [
        "--mode",
        "auto",
        "--sandbox",
        "--conversation",
        "conv-42",
    ]

    for pmode in ("supervised", "auto_workspace_edits", "auto_safe", "plan"):
        assert "--dangerously-skip-permissions" not in build_antigravity_flags(pmode, "execute")


def test_build_adapter_command_antigravity_local_and_ssh() -> None:
    local_stream = build_adapter_command(
        "antigravity",
        "Fix tests",
        permission_mode="auto_safe",
        resume_session_id="conv-1",
    )
    assert local_stream == [
        "agy",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--mode",
        "auto",
        "--sandbox",
        "--conversation",
        "conv-1",
    ]
    assert "-p" not in local_stream

    local_single = build_adapter_command(
        "antigravity",
        "One-shot summary",
        permission_mode="supervised",
        single_turn=True,
    )
    assert local_single == [
        "agy",
        "-p",
        "One-shot summary",
        "--output-format",
        "stream-json",
        "--sandbox",
    ]

    ssh_abs = build_adapter_command(
        "antigravity_ssh",
        "Run pytest",
        workspace_dir="ssh://devbox/home/dev/my project",
        permission_mode="auto_workspace_edits",
    )
    assert ssh_abs[:12] == [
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
        "devbox",
    ]
    assert ssh_abs[12].startswith("cd '/home/dev/my project' && agy --input-format stream-json")
    assert "--mode accept-edits --sandbox" in ssh_abs[12]
    assert "--dangerously-skip-permissions" not in ssh_abs[12]

    ssh_tilde = build_adapter_command(
        "antigravity_ssh",
        "Check git status",
        ssh_host="remote-1",
        remote_path="~/work/repo",
        permission_mode="supervised",
    )
    assert ssh_tilde[11] == "remote-1"
    assert ssh_tilde[12].startswith('cd "$HOME"/work/repo && agy ')

    with pytest.raises(ValueError, match="ssh_host"):
        build_adapter_command("antigravity_ssh", "hi", workspace_dir=r"C:\local\repo")


# ------------------------------------------------------------------ NDJSON stream parser


def test_parse_antigravity_ndjson_deltas_tools_and_cumulative_usage() -> None:
    sessions: list[str] = []
    deltas: list[str] = []
    tools: list[CliToolEvent] = []
    usages: list[CliUsage] = []
    turns: list[tuple[int, str]] = []

    parser = CliStreamParser(
        "antigravity",
        CliRunCallbacks(
            on_session_id=sessions.append,
            on_text_delta=deltas.append,
            on_tool_event=tools.append,
            on_usage=usages.append,
        ),
        on_turn_result=lambda idx, status: turns.append((idx, status)),
    )

    lines = [
        json.dumps(
            {
                "event": "init",
                "conversation_id": "conv-abc",
                "init": {"cwd": "/repo", "permission_mode": "auto"},
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-abc",
                    "step_index": 1,
                    "state": "ACTIVE",
                    "step_type": "agent_response",
                    "text_delta": "Hello ",
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-abc",
                    "step_index": 2,
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "run_shell",
                    "tool_info": {"name": "run_shell", "parameters": {"cmd": "pytest"}},
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-abc",
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_shell",
                    "tool_info": {
                        "name": "run_shell",
                        "parameters": {"cmd": "pytest"},
                        "output": "12 passed",
                    },
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-abc",
                    "step_index": 3,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "world!",
                },
            }
        ),
        # Turn 1 result repeats full response text -> MUST NOT duplicate already-streamed deltas!
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-abc",
                    "status": "SUCCESS",
                    "response": "Hello world!",
                    "num_turns": 1,
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 40,
                        "cache_read_tokens": 20,
                        "total_tokens": 160,
                    },
                },
            }
        ),
        # Turn 2 has NO text_delta, only result.response -> MUST emit response!
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-abc",
                    "status": "SUCCESS",
                    "response": " Turn 2 reply.",
                    "num_turns": 2,
                    "usage": {
                        "input_tokens": 250,
                        "output_tokens": 90,
                        "cache_read_tokens": 50,
                        "total_tokens": 390,
                    },
                },
            }
        ),
    ]

    async def _run() -> None:
        for line in lines:
            await parser.feed_line(line)
        await parser.finalize()

    asyncio.run(_run())

    assert sessions == ["conv-abc"]
    assert "".join(deltas) == "Hello world! Turn 2 reply."
    assert parser.final_text == "Hello world! Turn 2 reply."
    assert [t.phase for t in tools] == ["started", "completed"]
    assert tools[0].call_id == "t1-step-2"
    assert tools[1].output == "12 passed"
    assert turns == [(1, "SUCCESS"), (2, "SUCCESS")]
    # Cumulative deltas: turn 1 (100, 40, 20), turn 2 (150, 50, 30)
    assert [(u.input_tokens, u.output_tokens, u.cache_read_tokens) for u in usages] == [
        (100, 40, 20),
        (150, 50, 30),
    ]
    assert (parser.usage.input_tokens, parser.usage.output_tokens) == (250, 90)


# ------------------------------------------------------------------ multi-turn stdin steering


def test_multiturn_stdin_waits_for_turn1_result_before_sending_turn2() -> None:
    timeline: list[str] = []

    async def _run() -> Any:
        proc_holder: list[_FakeSubprocess] = []

        def _on_write(line: str) -> None:
            obj = json.loads(line)
            content = obj["message"]["content"]
            timeline.append(f"write:{content}")
            proc = proc_holder[0]
            if content == "Turn one prompt":

                async def _emit_turn1() -> None:
                    await asyncio.sleep(0.05)
                    timeline.append("result:1")
                    proc.stdout.feed_data(
                        (
                            json.dumps(
                                {
                                    "event": "result",
                                    "result": {
                                        "conversation_id": "conv-mt-1",
                                        "status": "SUCCESS",
                                        "response": "Answer 1.",
                                        "usage": {"input_tokens": 10, "output_tokens": 5},
                                    },
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )

                asyncio.create_task(_emit_turn1())
            elif content == "Turn two prompt":

                async def _emit_turn2() -> None:
                    await asyncio.sleep(0.02)
                    timeline.append("result:2")
                    proc.stdout.feed_data(
                        (
                            json.dumps(
                                {
                                    "event": "result",
                                    "result": {
                                        "conversation_id": "conv-mt-1",
                                        "status": "SUCCESS",
                                        "response": " Answer 2.",
                                        "usage": {"input_tokens": 25, "output_tokens": 12},
                                    },
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )

                asyncio.create_task(_emit_turn2())

        def _on_close() -> None:
            timeline.append("stdin:close")
            if proc_holder:
                proc_holder[0].finish(0)

        fake_stdin = _FakeStdin(on_write=_on_write, on_close=_on_close)
        fake_proc = _FakeSubprocess(hang=True, stdin=fake_stdin)
        proc_holder.append(fake_proc)

        async def _fake_spawn(*args: Any, **kwargs: Any) -> Any:
            assert kwargs.get("stdin") == asyncio.subprocess.PIPE
            return fake_proc

        return (
            await run_cli_adapter(
                adapter="antigravity",
                prompt="Turn one prompt",
                follow_up_prompts=["Turn two prompt"],
                spawn_process=_fake_spawn,
                which=lambda c: "/usr/bin/agy" if c == "agy" else None,
                platform="linux",
            ),
            fake_stdin,
        )

    result, fake_stdin = asyncio.run(_run())
    assert result.ok is True
    assert result.session_id == "conv-mt-1"
    assert result.final_text == "Answer 1. Answer 2."
    assert (result.usage.input_tokens, result.usage.output_tokens) == (25, 12)
    assert timeline == [
        "write:Turn one prompt",
        "result:1",
        "write:Turn two prompt",
        "result:2",
        "stdin:close",
    ]
    assert [json.loads(f) for f in fake_stdin.frames] == [
        {"event": "user", "message": {"content": "Turn one prompt"}},
        {"event": "user", "message": {"content": "Turn two prompt"}},
    ]
    assert fake_stdin.closed is True
    assert fake_stdin.eof_written is True


# ------------------------------------------------------------------ error messages & cleanup


def test_friendly_error_messages_and_missing_local_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTIGRAVITY_BIN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_SSH_BIN", raising=False)

    # 1. Missing local binary prefixes adapter_unavailable:
    missing = asyncio.run(
        run_cli_adapter(
            adapter="antigravity",
            prompt="hello",
            which=lambda _: None,
            platform="win32",
        )
    )
    assert missing.ok is False
    assert (missing.error or "").startswith("adapter_unavailable:")

    # 2. Local auth failure mentions `agy login`
    async def _run_with_stderr(adapter: Any, stderr_line: str, rc: int, **extra: Any) -> Any:
        proc = _FakeSubprocess(
            stderr_chunks=[stderr_line.encode("utf-8")],
            returncode=rc,
            stdin=_FakeStdin(),
        )

        async def _fake_spawn(*args: Any, **kwargs: Any) -> Any:
            return proc

        return await run_cli_adapter(
            adapter=adapter,
            prompt="hi",
            spawn_process=_fake_spawn,
            which=lambda c: f"/usr/bin/{c}",
            platform="linux",
            **extra,
        )

    local_auth = asyncio.run(_run_with_stderr("antigravity", "Error: authentication required\n", 1))
    assert local_auth.ok is False
    assert "agy login" in (local_auth.error or "")

    # 3. SSH auth failure mentions `agy login --no-browser`
    ssh_auth = asyncio.run(
        _run_with_stderr(
            "antigravity_ssh",
            "Not logged in on remote\n",
            1,
            ssh_host="devbox",
        )
    )
    assert "agy login --no-browser" in (ssh_auth.error or "")
    assert "devbox" in (ssh_auth.error or "")

    # 4. SSH connection failure (exit 255) mentions ssh-agent & ~/.ssh/config
    ssh_conn = asyncio.run(
        _run_with_stderr(
            "antigravity_ssh",
            "Permission denied (publickey).\n",
            255,
            ssh_host="devbox",
        )
    )
    assert "ssh-agent" in (ssh_conn.error or "")
    assert "~/.ssh/config" in (ssh_conn.error or "")

    # 5. Remote agy missing (exit 127)
    ssh_missing = asyncio.run(
        _run_with_stderr(
            "antigravity_ssh",
            "bash: agy: command not found\n",
            127,
            ssh_host="devbox",
        )
    )
    assert "was not found on SSH host 'devbox'" in (ssh_missing.error or "")
    assert "agy login --no-browser" in (ssh_missing.error or "")


def test_cancel_closes_stdin_terminates_and_windows_hidden_flag() -> None:
    import sys

    if sys.platform == "win32":
        hk = hidden_subprocess_kwargs()
        assert hk.get("creationflags", 0) & CREATE_NO_WINDOW

    spawned_cmds: list[tuple[Any, ...]] = []

    async def _run() -> tuple[Any, _FakeSubprocess, _FakeStdin]:
        fake_stdin = _FakeStdin()
        hanging = _FakeSubprocess(hang=True, ignore_terminate=True, pid=77777, stdin=fake_stdin)
        killer = _FakeSubprocess(returncode=0, pid=11112)

        async def _fake_spawn(program: str, *args: str, **kwargs: Any) -> Any:
            spawned_cmds.append((program, *args))
            if program == "taskkill":
                return killer
            return hanging

        cancel_ev = asyncio.Event()
        task = asyncio.create_task(
            run_cli_adapter(
                adapter="antigravity_ssh",
                prompt="watch logs",
                workspace_dir="ssh://devbox/srv/app",
                cancel_event=cancel_ev,
                spawn_process=_fake_spawn,
                which=lambda c: r"C:\Windows\System32\OpenSSH\ssh.exe" if c == "ssh" else None,
                platform="win32",
                terminate_grace_s=0.02,
            )
        )
        await asyncio.sleep(0.03)
        cancel_ev.set()
        return (await task, hanging, fake_stdin)

    res, hanging, fake_stdin = asyncio.run(_run())
    assert res.ok is False
    assert res.cancelled is True
    assert fake_stdin.closed is True
    assert hanging.terminated is True
    assert hanging.killed is True
    assert any(cmd == ("taskkill", "/PID", "77777", "/T", "/F") for cmd in spawned_cmds)


# ------------------------------------------------------------------ store integration


def test_store_ssh_project_and_paused_reconcile_and_unlimited_steps(tmp_path: Path) -> None:
    store = HarnessEventStore(tmp_path / "harness.db")
    try:
        proj = store.upsert_project("ssh://devbox/home/dev/service")
        assert proj["path"] == "ssh://devbox/home/dev/service"
        assert proj["name"] == "devbox:service"

        # Case-sensitive exact match for SSH URIs even on Windows
        proj2 = store.upsert_project("ssh://devbox/home/dev/Service")
        assert proj2["project_id"] != proj["project_id"]

        paused = store.create_run(goal="Hit step limit", status="paused")
        unlimited = store.create_run(goal="CLI run", adapter="antigravity", max_steps=0)
        assert unlimited["max_steps"] == 0

        reconciled = store.reconcile_orphaned_running(reason="Restart")
        assert paused["run_id"] not in reconciled
        assert store.get_run(paused["run_id"])["status"] == "paused"
    finally:
        store.close()
