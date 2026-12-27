"""Unit tests for step budgets, enhanced RuntimePolicyEngine guards, and workspace tools."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from clea.config import (
    DEFAULT_COMMANDER_MAX_STEPS,
    DEFAULT_HARNESS_MAX_STEPS,
    StepBudgetConfig,
    load_commander_max_steps,
    load_harness_max_steps,
    load_step_budget_config,
)
from clea.core.policy import (
    InteractionMode,
    RuntimePermissionMode,
    RuntimePolicyEngine,
    ToolPolicyMetadata,
    is_path_in_desktop_or_workspace,
    is_protected_path,
    is_secret_key_path,
    is_system_protected_path,
    resolve_user_desktop_dir,
)
from clea.tools import workspace_tools
from clea.tools.registry import AuditLogger, RiskLevel, ToolDefinition, ToolRegistry
from clea.tools.workspace_tools import (
    edit_file,
    list_directory,
    read_file,
    register_workspace_tools,
    run_shell_command,
    write_file,
)


def test_step_budget_defaults_and_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLEA_COMMANDER_MAX_STEPS", raising=False)
    monkeypatch.delenv("CLEA_HARNESS_MAX_STEPS", raising=False)

    assert DEFAULT_COMMANDER_MAX_STEPS == 15
    assert DEFAULT_HARNESS_MAX_STEPS == 35
    assert load_commander_max_steps() == 15
    assert load_harness_max_steps() == 35
    assert load_step_budget_config() == StepBudgetConfig(
        commander_max_steps=15,
        harness_max_steps=35,
    )

    monkeypatch.setenv("CLEA_COMMANDER_MAX_STEPS", "22")
    monkeypatch.setenv("CLEA_HARNESS_MAX_STEPS", "50")
    assert load_commander_max_steps() == 22
    assert load_harness_max_steps() == 50
    assert load_step_budget_config() == StepBudgetConfig(
        commander_max_steps=22,
        harness_max_steps=50,
    )

    # Values <= 0 clamp to >= 1; invalid strings fall back to defaults.
    monkeypatch.setenv("CLEA_COMMANDER_MAX_STEPS", "0")
    monkeypatch.setenv("CLEA_HARNESS_MAX_STEPS", "-10")
    assert load_commander_max_steps() == 1
    assert load_harness_max_steps() == 1

    monkeypatch.setenv("CLEA_COMMANDER_MAX_STEPS", "not-an-int")
    monkeypatch.setenv("CLEA_HARNESS_MAX_STEPS", "")
    assert load_commander_max_steps() == 15
    assert load_harness_max_steps() == 35


def test_protected_secret_key_and_system_path_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "clea_data"
    data_dir.mkdir()
    monkeypatch.setenv("CLEA_DATA_DIR", str(data_dir))

    # Secrets and Clea runtime-state DB/tokens
    assert is_protected_path(tmp_path / ".env") is True
    assert is_protected_path(tmp_path / ".env.local") is True
    assert is_protected_path(tmp_path / ".env.example") is False
    assert is_protected_path(tmp_path / "session_token") is True
    assert is_protected_path(tmp_path / "extension_bridge.token") is True
    assert is_protected_path(data_dir / "memory.db") is True

    # SSH private keys blocked; config and *.pub explicitly allowed
    ssh_dir = tmp_path / ".ssh"
    for key_name in ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "cert.pem", "app.key"):
        assert is_secret_key_path(ssh_dir / key_name) is True
        assert is_protected_path(ssh_dir / key_name) is True
    for pfx in ("bundle.p12", "identity.pfx", "putty.ppk"):
        assert is_secret_key_path(tmp_path / pfx) is True

    assert is_secret_key_path(ssh_dir / "config") is False
    assert is_protected_path(ssh_dir / "config") is False
    assert is_secret_key_path(ssh_dir / "id_ed25519.pub") is False
    assert is_protected_path(ssh_dir / "id_ed25519.pub") is False

    # OS system directories and drive roots blocked
    assert is_system_protected_path(r"C:\Windows") is True
    assert is_system_protected_path(r"C:\Windows\System32\cmd.exe") is True
    assert is_system_protected_path(r"C:\Program Files\App\foo.exe") is True
    assert is_system_protected_path(r"C:\Program Files (x86)\App\foo.exe") is True
    assert is_system_protected_path(r"C:\ProgramData\secret\x.txt") is True
    assert is_system_protected_path(r"C:\System Volume Information\x") is True
    assert is_system_protected_path("C:\\") is True
    assert is_system_protected_path("/etc/passwd") is True
    assert is_system_protected_path("/usr/bin/python") is True

    # Normal workspace path is NOT system protected
    workspace = tmp_path / "project"
    workspace.mkdir()
    assert is_system_protected_path(workspace / "notes.txt") is False
    assert (
        is_path_in_desktop_or_workspace(workspace / "notes.txt", workspace_root=workspace) is True
    )


def test_command_exec_and_desktop_policy_across_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "clea_data"
    fake_desktop = tmp_path / "Desktop"
    outside = tmp_path / "outside"
    workspace = tmp_path / "workspace"
    data_dir.mkdir()
    fake_desktop.mkdir()
    outside.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("CLEA_DATA_DIR", str(data_dir))
    monkeypatch.setattr("clea.core.policy.resolve_user_desktop_dir", lambda: fake_desktop)

    engine = RuntimePolicyEngine()
    cmd_tool = ToolDefinition(
        name="run_shell_command",
        description="Run shell command",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        policy=ToolPolicyMetadata(category="os", effect="command_exec"),
    )
    write_tool = ToolDefinition(
        name="write_file",
        description="Write file",
        risk_level=RiskLevel.REVERSIBLE,
        auto_approve=True,
        policy=ToolPolicyMetadata(category="file", effect="workspace_write"),
    )
    read_tool = ToolDefinition(
        name="read_file",
        description="Read file",
        risk_level=RiskLevel.READ_ONLY,
        policy=ToolPolicyMetadata(category="file", effect="read_only", parallel_safe=True),
    )

    # command_exec requires approval in supervised and auto_workspace_edits
    for mode in (RuntimePermissionMode.SUPERVISED, RuntimePermissionMode.AUTO_WORKSPACE_EDITS):
        dec = engine.evaluate(cmd_tool, {"command": "echo hi"}, permission_mode=mode)
        assert dec.allowed is True
        assert dec.requires_approval is True
        assert dec.effective_effect == "command_exec"

    # command_exec auto-approves in auto_safe and full_access
    for mode in (RuntimePermissionMode.AUTO_SAFE, RuntimePermissionMode.FULL_ACCESS):
        dec = engine.evaluate(cmd_tool, {"command": "echo hi"}, permission_mode=mode)
        assert dec.allowed is True
        assert dec.requires_approval is False

    # command_exec with protected cwd is hard-blocked even in full_access
    dec_sys_cwd = engine.evaluate(
        cmd_tool,
        {"command": "dir", "cwd": r"C:\Windows\System32"},
        permission_mode=RuntimePermissionMode.FULL_ACCESS,
    )
    assert dec_sys_cwd.allowed is False
    assert dec_sys_cwd.hard_blocked is True

    # PLAN mode blocks command_exec
    dec_plan = engine.evaluate(
        cmd_tool,
        {"command": "echo hi"},
        interaction_mode=InteractionMode.PLAN,
        permission_mode=RuntimePermissionMode.FULL_ACCESS,
    )
    assert dec_plan.allowed is False
    assert dec_plan.blocked_by_plan_mode is True

    # AUTO_WORKSPACE_EDITS allows Desktop writes when workspace_root is None
    dec_desktop = engine.evaluate(
        write_tool,
        {"path": str(fake_desktop / "report.txt"), "content": "ok"},
        permission_mode=RuntimePermissionMode.AUTO_WORKSPACE_EDITS,
        workspace_root=None,
    )
    assert dec_desktop.allowed is True
    assert dec_desktop.requires_approval is False

    # Desktop shorthand works too when workspace_root is None
    dec_desktop_short = engine.evaluate(
        write_tool,
        {"path": "Desktop/short.txt", "content": "ok"},
        permission_mode=RuntimePermissionMode.AUTO_WORKSPACE_EDITS,
        workspace_root=None,
    )
    assert dec_desktop_short.allowed is True
    assert dec_desktop_short.requires_approval is False

    # Outside non-Desktop still requires approval when workspace_root is None
    dec_outside = engine.evaluate(
        write_tool,
        {"path": str(outside / "x.txt"), "content": "ok"},
        permission_mode=RuntimePermissionMode.AUTO_WORKSPACE_EDITS,
        workspace_root=None,
    )
    assert dec_outside.requires_approval is True

    # System dir writes hard-blocked even in full_access
    dec_sys_write = engine.evaluate(
        write_tool,
        {"path": r"C:\Windows\evil.txt", "content": "nope"},
        permission_mode=RuntimePermissionMode.FULL_ACCESS,
    )
    assert dec_sys_write.allowed is False
    assert dec_sys_write.hard_blocked is True

    # read_file hard-blocked on protected secret paths, allowed on ~/.ssh/config and *.pub
    for secret in (workspace / ".env", tmp_path / "id_ed25519", data_dir / "memory.db"):
        dec_secret = engine.evaluate(
            read_tool,
            {"path": str(secret)},
            permission_mode=RuntimePermissionMode.FULL_ACCESS,
        )
        assert dec_secret.allowed is False
        assert dec_secret.hard_blocked is True

    dec_cfg = engine.evaluate(
        read_tool,
        {"path": str(tmp_path / ".ssh" / "config")},
        permission_mode=RuntimePermissionMode.SUPERVISED,
    )
    assert dec_cfg.allowed is True
    assert dec_cfg.requires_approval is False

    dec_pub = engine.evaluate(
        read_tool,
        {"path": str(tmp_path / ".ssh" / "id_ed25519.pub")},
        permission_mode=RuntimePermissionMode.SUPERVISED,
    )
    assert dec_pub.allowed is True
    assert dec_pub.requires_approval is False


def test_workspace_file_tools_crud_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "clea_data"
    fake_desktop = tmp_path / "Desktop"
    data_dir.mkdir()
    fake_desktop.mkdir()
    monkeypatch.setenv("CLEA_DATA_DIR", str(data_dir))
    monkeypatch.setattr("clea.tools.workspace_tools.resolve_user_desktop_dir", lambda: fake_desktop)

    # write_file with Desktop/... shorthand creates parents atomically
    res_w = write_file("Desktop/notes/todo.txt", "line1\nfoo\nfoo\nline4\n")
    assert res_w["ok"] is True
    assert res_w["status"] == "written"
    assert res_w["goal_verified"] is True
    assert res_w["bytes_written"] == len(b"line1\nfoo\nfoo\nline4\n")
    target = fake_desktop / "notes" / "todo.txt"
    assert target.read_text(encoding="utf-8") == "line1\nfoo\nfoo\nline4\n"

    # read_file full + line range + truncation
    res_r = read_file(str(target), start_line=2, end_line=3)
    assert res_r["ok"] is True
    assert res_r["content"] == "foo\nfoo\n"
    assert res_r["total_lines"] == 4
    assert res_r["truncated"] is False

    res_trunc = read_file(str(target), max_chars=5)
    assert res_trunc["ok"] is True
    assert res_trunc["content"] == "line1"
    assert res_trunc["truncated"] is True

    # edit_file detects missing text & ambiguous match
    res_missing = edit_file(str(target), "does-not-exist", "bar")
    assert res_missing["ok"] is False
    assert res_missing["error"] == "text_not_found"

    res_ambig = edit_file(str(target), "foo", "bar", replace_all=False)
    assert res_ambig["ok"] is False
    assert res_ambig["error"] == "ambiguous_match"

    res_all = edit_file(str(target), "foo", "bar", replace_all=True)
    assert res_all["ok"] is True
    assert res_all["replacements"] == 2
    assert res_all["goal_verified"] is True
    assert "bar\nbar\n" in target.read_text(encoding="utf-8")

    # list_directory sorts dirs first, hides dotfiles by default
    (fake_desktop / "notes" / "sub").mkdir()
    (fake_desktop / "notes" / ".hidden").write_text("x", encoding="utf-8")
    res_ls = list_directory("Desktop/notes")
    assert res_ls["ok"] is True
    names = [e["name"] for e in res_ls["entries"]]
    assert names == ["sub", "todo.txt"]
    assert res_ls["entries"][0]["type"] == "dir"

    res_ls_hidden = list_directory("Desktop/notes", include_hidden=True)
    assert any(e["name"] == ".hidden" for e in res_ls_hidden["entries"])

    # Protected & system paths blocked in handlers
    for bad in (tmp_path / ".env", data_dir / "memory.db", Path(r"C:\Windows\test.txt")):
        assert write_file(str(bad), "x")["error"] == "protected_path"
        assert edit_file(str(bad), "a", "b")["error"] == "protected_path"
    assert read_file(str(tmp_path / ".env"))["error"] == "protected_path"
    assert read_file(str(tmp_path / "id_rsa"))["error"] == "protected_path"
    assert list_directory(str(data_dir))["error"] == "protected_path"

    # ~/.ssh/config and *.pub readable
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "config").write_text("Host example\n", encoding="utf-8")
    (ssh_dir / "id_ed25519.pub").write_text("ssh-ed25519 AAAA test\n", encoding="utf-8")
    assert read_file(str(ssh_dir / "config"))["ok"] is True
    assert read_file(str(ssh_dir / "id_ed25519.pub"))["ok"] is True


def test_run_shell_command_uses_hidden_helper_and_blocks_dangerous_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def _fake_ps(
        command: str, *, timeout: float = 8.0, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append({"kind": "ps", "command": command, "timeout": timeout, **kwargs})
        return subprocess.CompletedProcess(
            args=["powershell.exe"],
            returncode=0,
            stdout="hello api_key=sk-1234567890abcdefghijklmnop\n" + ("x" * 20_000),
            stderr="",
        )

    def _fake_hidden(
        args: list[str], *, timeout: float | None = None, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append({"kind": "hidden", "args": args, "timeout": timeout, **kwargs})
        return subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stdout="ok\n",
            stderr="",
        )

    monkeypatch.setattr(workspace_tools, "run_powershell_hidden", _fake_ps)
    monkeypatch.setattr(workspace_tools, "run_hidden", _fake_hidden)

    res = run_shell_command("Write-Output ok", cwd=str(tmp_path), timeout_seconds=500.0)
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert res["goal_verified"] is True
    assert len(res["stdout"]) <= 16_000
    assert "sk-1234567890abcdefghijklmnop" not in res["stdout"]
    assert "[REDACTED]" in res["stdout"]
    assert len(calls) == 1
    if sys.platform == "win32":
        assert calls[0]["kind"] == "ps"
        assert calls[0]["timeout"] == 120.0
        assert calls[0]["cwd"] == tmp_path.resolve()
    else:
        assert calls[0]["kind"] == "hidden"
        assert calls[0]["args"] == ["/bin/sh", "-c", "Write-Output ok"]

    # Blocked dangerous / secret-targeting commands never invoke subprocess
    calls.clear()
    for bad_cmd in (
        "cat .env",
        "Get-Content C:\\Users\\x\\memory.db",
        "type session_token",
        "cat ~/.ssh/id_rsa",
        "format D:",
        "rm -rf /",
        "del /s /q C:\\Windows\\Temp",
        "Remove-Item -Recurse C:\\Windows\\System32",
    ):
        r = run_shell_command(bad_cmd)
        assert r["ok"] is False, f"Expected blocked command: {bad_cmd}"
        assert r["error"] == "blocked_command"
        assert r["goal_verified"] is False
    assert calls == []

    # Protected cwd rejected
    assert run_shell_command("echo hi", cwd=r"C:\Windows\System32")["error"] == "protected_path"

    # Idempotent registration on ToolRegistry
    reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
    register_workspace_tools(reg)
    register_workspace_tools(reg)
    names = {d.name for d in reg.list_definitions()}
    assert {
        "write_file",
        "read_file",
        "edit_file",
        "list_directory",
        "run_shell_command",
    }.issubset(names)
    assert reg.get("run_shell_command").effective_policy().effect == "command_exec"
    assert resolve_user_desktop_dir().name.lower() == "desktop"
