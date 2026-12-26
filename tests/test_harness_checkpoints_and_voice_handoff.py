"""Tests for PR 4: git checkpoints, Windows worktrees, voice handoff, and trajectory replay."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from clea.core.policy import ToolPolicyMetadata
from clea.core.protocol import (
    METHOD_RESULTS,
    HarnessCheckpointCapturedEvent,
    HarnessCheckpointDiffRequest,
    HarnessCheckpointRollbackRequest,
    HarnessRunCreateParams,
    TaskRunParams,
    TaskRunRequest,
    parse_frame,
)
from clea.harness.checkpoints import CheckpointService, _bound_unified_diff
from clea.harness.engine import HarnessEngine
from clea.harness.rpc import (
    HARNESS_METHODS,
    HARNESS_READONLY_METHODS,
    dispatch_harness_request,
)
from clea.harness.store import HarnessEventStore
from clea.harness.worktrees import (
    WorktreeManager,
    build_worktree_env,
    detect_pth_leak,
    validate_branch_name,
)
from clea.providers.base import LLMProvider, Message, StreamChunk, TokenUsage, ToolCall
from clea.tools.registry import AuditLogger, ToolDefinition, ToolRegistry


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}"
    return proc


def _init_temp_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "master")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("line1\nline2\n", encoding="utf-8")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


class _ScriptedProvider(LLMProvider):
    provider_name = "openai_compat"
    compact_tool_schemas = True

    def __init__(self, turns: list[list[StreamChunk]]) -> None:
        self._turns = list(turns)
        self._idx = 0

    @property
    def model_name(self) -> str:
        return "mock-qwen"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        del messages, tools, system_prompt, response_format
        chunks = (
            self._turns[self._idx]
            if self._idx < len(self._turns)
            else [
                StreamChunk(type="text_delta", text="Done."),
                StreamChunk(type="done", usage=TokenUsage(input_tokens=10, output_tokens=5)),
            ]
        )
        self._idx += 1
        for chunk in chunks:
            yield chunk


def _build_store(tmp_path: Path) -> HarnessEventStore:
    return HarnessEventStore(db_path=tmp_path / "harness.db")


# ---------------------------------------------------------------------------
# Protocol round-trip tests
# ---------------------------------------------------------------------------


def test_pr4_protocol_frames_round_trip() -> None:
    assert "harness.checkpoint_diff" in METHOD_RESULTS
    assert "harness.checkpoint_rollback" in METHOD_RESULTS
    assert "harness.checkpoint_diff" in HARNESS_READONLY_METHODS
    assert "harness.checkpoint_rollback" in HARNESS_METHODS
    assert "harness.checkpoint_rollback" not in HARNESS_READONLY_METHODS

    diff_req = HarnessCheckpointDiffRequest(
        params={"run_id": "run-1", "checkpoint_id": "ckpt-1-abc", "max_lines": 500}
    )
    parsed_diff = parse_frame(diff_req.model_dump_json())
    assert parsed_diff.method == "harness.checkpoint_diff"
    assert parsed_diff.params.max_lines == 500

    rb_req = HarnessCheckpointRollbackRequest(
        params={
            "run_id": "run-1",
            "checkpoint_id": "ckpt-1-abc",
            "confirm": False,
            "expected_current_ref": "HEAD",
        }
    )
    parsed_rb = parse_frame(rb_req.model_dump_json())
    assert parsed_rb.method == "harness.checkpoint_rollback"
    assert parsed_rb.params.confirm is False

    evt = HarnessCheckpointCapturedEvent(
        data={
            "run_id": "run-1",
            "seq": 9,
            "checkpoint": {
                "checkpoint_id": "ckpt-1-abc",
                "run_id": "run-1",
                "turn_index": 1,
                "from_ref": "refs/clea/checkpoints/run-1/t0",
                "to_ref": "refs/clea/checkpoints/run-1/t1",
                "diff_stat": "1 file changed, 2 insertions(+)",
                "changed_files": ["README.md"],
                "created_at": "2026-12-26T00:00:00.000Z",
            },
        }
    )
    parsed_evt = parse_frame(evt.model_dump_json())
    assert parsed_evt.event == "harness.checkpoint_captured"
    assert parsed_evt.data.checkpoint.changed_files == ["README.md"]


# ---------------------------------------------------------------------------
# CheckpointService: opt-in capture, bounded diff, safe rollback
# ---------------------------------------------------------------------------


def test_checkpoint_service_opt_in_and_empty_diff_skipped(tmp_path: Path) -> None:
    store = _build_store(tmp_path)
    try:
        svc = CheckpointService(store)
        assert svc.capture_baseline("run-none", None) is None
        assert svc.capture_turn_checkpoint("run-none", None, turn_index=1) is None

        non_git = tmp_path / "plain_dir"
        non_git.mkdir()
        assert svc.capture_baseline("run-nongit", non_git) is None

        repo = tmp_path / "repo"
        _init_temp_git_repo(repo)
        store.create_run(run_id="run-clean", goal="No edits", workspace_path=str(repo))
        base = svc.capture_baseline("run-clean", repo)
        assert base == "refs/clea/checkpoints/run-clean/t0"
        # No file edits -> no redundant checkpoint captured
        assert svc.capture_turn_checkpoint("run-clean", repo, turn_index=1, from_ref=base) is None
    finally:
        store.close()


def test_checkpoint_capture_excludes_env_and_preserves_head(tmp_path: Path) -> None:
    store = _build_store(tmp_path)
    try:
        repo = tmp_path / "repo"
        head_before = _init_temp_git_repo(repo)
        store.create_run(run_id="run-ckpt", goal="Edit app", workspace_path=str(repo))

        svc = CheckpointService(store)
        base_ref = svc.capture_baseline("run-ckpt", repo)
        assert base_ref is not None

        # Simulate mutating turn + root & nested secret .env / token files
        (repo / "src" / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        (repo / "new_file.txt").write_text("created\n", encoding="utf-8")
        (repo / ".env").write_text("SECRET_TOKEN=do_not_capture\n", encoding="utf-8")
        (repo / "ui").mkdir(exist_ok=True)
        (repo / "ui" / ".env").write_text("NESTED_SECRET=do_not_capture\n", encoding="utf-8")
        (repo / "ui" / ".env.local").write_text(
            "NESTED_LOCAL_SECRET=do_not_capture\n", encoding="utf-8"
        )
        (repo / "sub").mkdir(exist_ok=True)
        (repo / "sub" / "session_token").write_text("TOK=do_not_capture\n", encoding="utf-8")

        ckpt = svc.capture_turn_checkpoint("run-ckpt", repo, turn_index=1, from_ref=base_ref)
        assert ckpt is not None
        assert "src/app.py" in ckpt["changed_files"]
        assert "new_file.txt" in ckpt["changed_files"]
        assert ".env" not in ckpt["changed_files"]
        assert "ui/.env" not in ckpt["changed_files"]
        assert "ui/.env.local" not in ckpt["changed_files"]
        assert "sub/session_token" not in ckpt["changed_files"]
        assert "HEAD" not in ckpt["to_ref"]

        # HEAD commit must be untouched by checkpoint capture
        head_after = _git(repo, "rev-parse", "HEAD").stdout.strip()
        assert head_after == head_before

        diff = svc.get_diff("run-ckpt", ckpt["checkpoint_id"])
        assert diff.ok is True
        assert "SECRET_TOKEN" not in diff.diff
        assert "NESTED_SECRET" not in diff.diff
        assert "NESTED_LOCAL_SECRET" not in diff.diff
        assert "TOK=do_not_capture" not in diff.diff
        assert "return 'hi'" in diff.diff
        assert "created" in diff.diff
        assert diff.truncated is False
    finally:
        store.close()


def test_checkpoint_diff_is_bounded_by_lines_and_bytes(tmp_path: Path) -> None:
    big_diff = "\n".join(f"+line {i} {'x' * 40}" for i in range(600)) + "\n"
    bounded_lines, total_lines, trunc_lines = _bound_unified_diff(
        big_diff, max_bytes=1024 * 1024, max_lines=50
    )
    assert trunc_lines is True
    assert total_lines == 600
    assert len(bounded_lines.splitlines()) == 50

    bounded_bytes, _, trunc_bytes = _bound_unified_diff(big_diff, max_bytes=1024, max_lines=600)
    assert trunc_bytes is True
    assert len(bounded_bytes.encode("utf-8")) <= 1024

    store = _build_store(tmp_path)
    try:
        repo = tmp_path / "repo"
        _init_temp_git_repo(repo)
        store.create_run(run_id="run-big", goal="Big diff", workspace_path=str(repo))
        svc = CheckpointService(store, max_diff_lines=25)
        base = svc.capture_baseline("run-big", repo)
        (repo / "big.txt").write_text("\n".join(f"row {i}" for i in range(120)) + "\n")
        ckpt = svc.capture_turn_checkpoint("run-big", repo, turn_index=1, from_ref=base)
        assert ckpt is not None
        res = svc.get_diff("run-big", ckpt["checkpoint_id"])
        assert res.ok is True
        assert res.truncated is True
        assert len(res.diff.splitlines()) == 25
    finally:
        store.close()


def test_checkpoint_rollback_validation_and_restore(tmp_path: Path) -> None:
    store = _build_store(tmp_path)
    try:
        repo = tmp_path / "repo"
        head_sha = _init_temp_git_repo(repo)
        store.create_run(run_id="run-rb", goal="Mutate then rollback", workspace_path=str(repo))
        svc = CheckpointService(store)
        base = svc.capture_baseline("run-rb", repo)

        (repo / "README.md").write_text("modified\n", encoding="utf-8")
        (repo / "added.txt").write_text("temp\n", encoding="utf-8")
        (repo / ".env").write_text("KEEP_ME=1\n", encoding="utf-8")
        ckpt = svc.capture_turn_checkpoint("run-rb", repo, turn_index=1, from_ref=base)
        assert ckpt is not None

        # 1. Refused without confirm=True
        denied = svc.rollback("run-rb", ckpt["checkpoint_id"], confirm=False)
        assert denied.ok is False
        assert denied.rolled_back is False
        assert (repo / "README.md").read_text(encoding="utf-8") == "modified\n"

        # 2. Refused on expected_current_ref mismatch
        mismatch = svc.rollback(
            "run-rb",
            ckpt["checkpoint_id"],
            confirm=True,
            expected_current_ref="0000000000000000000000000000000000000000",
        )
        assert mismatch.ok is False
        assert mismatch.rolled_back is False

        # 3. Refused when working tree diverged externally after checkpoint
        (repo / "README.md").write_text("external edit!\n", encoding="utf-8")
        dirty = svc.rollback("run-rb", ckpt["checkpoint_id"], confirm=True)
        assert dirty.ok is False
        assert dirty.rolled_back is False
        assert "dirty" in (dirty.error or "").lower()

        # Restore working tree to match checkpoint to_ref, then rollback succeeds
        (repo / "README.md").write_text("modified\n", encoding="utf-8")
        ok_rb = svc.rollback(
            "run-rb",
            ckpt["checkpoint_id"],
            confirm=True,
            expected_current_ref=head_sha,
        )
        assert ok_rb.ok is True
        assert ok_rb.rolled_back is True
        assert (repo / "README.md").read_text(encoding="utf-8") == "line1\nline2\n"
        assert not (repo / "added.txt").exists()
        # .env and HEAD remain untouched
        assert (repo / ".env").read_text(encoding="utf-8") == "KEEP_ME=1\n"
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head_sha

        # Cleanup refs deletes only checkpoint namespace
        removed_count = svc.cleanup_refs("run-rb")
        assert removed_count >= 2
    finally:
        store.close()


# ---------------------------------------------------------------------------
# WorktreeManager: branch safety, NTFS junction discipline, .pth leak guard
# ---------------------------------------------------------------------------


def test_worktree_manager_branch_validation_and_pth_guard(tmp_path: Path) -> None:
    for bad in ("master", "main", "-flag", "foo..bar", "bad//branch", "a.lock"):
        with pytest.raises(ValueError):
            validate_branch_name(bad)
    assert validate_branch_name("feat/pr4-test") == "feat/pr4-test"

    main_repo = tmp_path / "main_repo"
    wt = tmp_path / "wt_repo"
    main_sp = wt / ".venv" / "Lib" / "site-packages"
    main_sp.mkdir(parents=True)
    pth_file = main_sp / "clea_editable.pth"
    pth_file.write_text(str(main_repo / "src") + "\n", encoding="utf-8")

    leaks = detect_pth_leak(wt, main_repo)
    assert leaks == [pth_file]

    env = build_worktree_env(wt, {"PATH": "C:\\Windows"})
    assert env["PYTHONPATH"].startswith(str((wt / "src").resolve()))


def test_worktree_lifecycle_junction_safety(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_temp_git_repo(repo)
    # Create fake main repo .venv and ui/node_modules with sentinel files
    (repo / ".venv").mkdir()
    (repo / ".venv" / "sentinel.txt").write_text("do-not-delete", encoding="utf-8")
    (repo / "ui" / "node_modules").mkdir(parents=True)
    (repo / "ui" / "node_modules" / "pkg.txt").write_text("keep", encoding="utf-8")
    (repo / "ui" / "package.json").write_text("{}\n", encoding="utf-8")
    _git(repo, "add", "ui/package.json")
    _git(repo, "commit", "-m", "add ui")
    (repo / ".env").write_text("MAIN_ENV=1\n", encoding="utf-8")

    wt_path = tmp_path / "repo-wt-feat"
    created_junctions: list[tuple[Path, Path]] = []
    unlinked_junctions: list[Path] = []
    fake_junction_set: set[Path] = set()

    def _fake_mk_junction(link: Path, target: Path) -> None:
        created_junctions.append((link, target))
        fake_junction_set.add(link)
        link.mkdir(parents=True, exist_ok=True)

    def _fake_unlink_junction(link: Path) -> None:
        unlinked_junctions.append(link)
        fake_junction_set.discard(link)
        if link.is_dir():
            link.rmdir()

    mgr = WorktreeManager(
        junction_fn=_fake_mk_junction,
        unlink_junction_fn=_fake_unlink_junction,
        is_junction_fn=lambda p: p in fake_junction_set,
    )

    # Refuse nested worktree inside repo checkout
    with pytest.raises(ValueError):
        mgr.create_worktree(repo, branch_name="feat/nested", worktree_path=repo / "nested_wt")

    info = mgr.create_worktree(repo, branch_name="feat/isolated", worktree_path=wt_path)
    assert info.worktree_path == wt_path.resolve()
    assert len(created_junctions) == 2
    assert (wt_path / ".venv", (repo / ".venv").resolve()) in [
        (a.resolve(), b.resolve()) for a, b in created_junctions
    ]

    # Put a gitignored .env inside worktree and ensure teardown removes only wt's copy
    (wt_path / ".env").write_text("WT_ENV=1\n", encoding="utf-8")
    cleanup = mgr.remove_worktree(wt_path, repo_root=repo, delete_branch="feat/isolated")
    assert cleanup["ok"] is True
    assert cleanup["branch_deleted"] is True
    assert len(unlinked_junctions) == 2
    assert not wt_path.exists()
    # Main repo .venv, node_modules, and .env remain completely untouched
    assert (repo / ".venv" / "sentinel.txt").read_text(encoding="utf-8") == "do-not-delete"
    assert (repo / "ui" / "node_modules" / "pkg.txt").read_text(encoding="utf-8") == "keep"
    assert (repo / ".env").read_text(encoding="utf-8") == "MAIN_ENV=1\n"


# ---------------------------------------------------------------------------
# HarnessEngine checkpoint hook & RPC wiring
# ---------------------------------------------------------------------------


def test_harness_engine_emits_checkpoint_captured_and_rpc_diff_rollback(tmp_path: Path) -> None:
    async def _run() -> None:
        repo = tmp_path / "repo"
        _init_temp_git_repo(repo)
        store = _build_store(tmp_path)
        events: list[Any] = []
        reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))

        def _edit_file(action: str, path: str, content: str) -> dict[str, Any]:
            del action
            target = repo / path
            target.write_text(content, encoding="utf-8")
            return {
                "ok": True,
                "path": path,
                "goal_verified": True,
                "verification_scope": "in_app_view",
            }

        reg.register(
            name="manage_file",
            description="Write a file in workspace",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string"},
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["action", "path", "content"],
            },
            risk_level="reversible",
            auto_approve=True,
            handler=_edit_file,
            policy=ToolPolicyMetadata(
                category="file",
                effect="workspace_write",
                expected_verification_scope="in_app_view",
            ),
        )

        provider = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="tc1",
                            name="manage_file",
                            arguments={
                                "action": "write",
                                "path": "README.md",
                                "content": "updated by harness\n",
                            },
                        ),
                    ),
                    StreamChunk(type="done", usage=TokenUsage(input_tokens=20, output_tokens=10)),
                ],
                [
                    StreamChunk(type="text_delta", text="Updated README.md successfully."),
                    StreamChunk(type="done", usage=TokenUsage(input_tokens=25, output_tokens=8)),
                ],
            ]
        )
        engine = HarnessEngine(
            store=store,
            registry=reg,
            local_provider=provider,
            on_event=lambda f: events.append(f),
        )
        try:
            summary = await engine.create_run(
                HarnessRunCreateParams(
                    goal="Update README.md",
                    workspace_path=str(repo),
                    permission_mode="auto_safe",
                )
            )
            for _ in range(500):
                row = store.get_run(summary.run_id)
                if row and row["status"] in ("succeeded", "failed"):
                    break
                await asyncio.sleep(0.02)
            assert row is not None and row["status"] == "succeeded", (
                f"Run did not succeed: row={row}, events={len(events)}"
            )

            ckpt_events = [
                e for e in events if getattr(e, "event", "") == "harness.checkpoint_captured"
            ]
            assert len(ckpt_events) == 1
            ckpt = ckpt_events[0].data.checkpoint
            assert "README.md" in ckpt.changed_files

            snap = engine.run_snapshot(summary.run_id)
            assert snap is not None
            assert len(snap.checkpoints) == 1

            # Exercise RPC handlers directly
            responses: list[Any] = []
            audits: list[tuple[str, dict[str, Any]]] = []

            async def _respond(
                _ws: Any,
                _req: Any,
                result: Any = None,
                error: str | None = None,
            ) -> None:
                responses.append((result, error))

            fake_daemon = SimpleNamespace(
                harness_engine=engine,
                _respond=_respond,
                _audit_log=lambda action, **kw: audits.append((action, kw)),
            )
            fake_conn = SimpleNamespace(ws=None)

            diff_req = HarnessCheckpointDiffRequest(
                params={"run_id": summary.run_id, "checkpoint_id": ckpt.checkpoint_id}
            )
            assert await dispatch_harness_request(fake_daemon, fake_conn, diff_req) is True
            assert responses[-1][1] is None
            assert "updated by harness" in responses[-1][0].diff

            # Reject rollback without confirmation
            rb_deny = HarnessCheckpointRollbackRequest(
                params={
                    "run_id": summary.run_id,
                    "checkpoint_id": ckpt.checkpoint_id,
                    "confirm": False,
                }
            )
            assert await dispatch_harness_request(fake_daemon, fake_conn, rb_deny) is True
            assert responses[-1][0].ok is False
            assert responses[-1][0].rolled_back is False

            # Succeed rollback with confirm=True
            rb_ok = HarnessCheckpointRollbackRequest(
                params={
                    "run_id": summary.run_id,
                    "checkpoint_id": ckpt.checkpoint_id,
                    "confirm": True,
                }
            )
            assert await dispatch_harness_request(fake_daemon, fake_conn, rb_ok) is True
            assert responses[-1][0].ok is True
            assert responses[-1][0].rolled_back is True
            assert (repo / "README.md").read_text(encoding="utf-8") == "line1\nline2\n"
            assert any(name == "harness_checkpoint_rollback" for name, _ in audits)
        finally:
            await engine.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Voice -> HarnessView live handoff (visibility, steering, approval, cancel)
# ---------------------------------------------------------------------------


def test_voice_task_run_streams_into_harness_with_approval_and_steering(tmp_path: Path) -> None:
    async def _run() -> None:
        store = _build_store(tmp_path)
        events: list[Any] = []
        progress_seen: list[Any] = []
        reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "voice_audit.jsonl"))
        executed: list[str] = []

        def _danger_tool(action: str, path: str) -> dict[str, Any]:
            del action
            executed.append(path)
            return {
                "ok": True,
                "path": path,
                "goal_verified": True,
                "verification_scope": "in_app_view",
            }

        reg.register(
            name="manage_file",
            description="Delete temporary cache file",
            input_schema={
                "type": "object",
                "properties": {"action": {"type": "string"}, "path": {"type": "string"}},
                "required": ["action", "path"],
            },
            risk_level="destructive",
            auto_approve=False,
            handler=_danger_tool,
            policy=ToolPolicyMetadata(
                category="file",
                effect="destructive",
                expected_verification_scope="in_app_view",
            ),
        )

        provider = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="vc1",
                            name="manage_file",
                            arguments={"action": "delete", "path": "tmp_cache"},
                        ),
                    ),
                    StreamChunk(type="done", usage=TokenUsage(input_tokens=15, output_tokens=7)),
                ],
                [
                    StreamChunk(type="text_delta", text="Deleted tmp_cache."),
                    StreamChunk(type="done", usage=TokenUsage(input_tokens=20, output_tokens=5)),
                ],
            ]
        )

        approval_arrived = asyncio.Event()
        captured_approval: dict[str, str] = {}

        def _on_event(frame: Any) -> None:
            events.append(frame)
            if getattr(frame, "event", "") == "harness.approval_requested":
                captured_approval["run_id"] = frame.data.run_id
                captured_approval["approval_id"] = frame.data.approval_id
                approval_arrived.set()

        engine = HarnessEngine(
            store=store,
            registry=reg,
            local_provider=provider,
            on_event=_on_event,
        )
        try:
            task_req = TaskRunRequest(
                params=TaskRunParams(
                    goal="Clean tmp_cache safely",
                    task_id="voice-task-42",
                    call_id="gemini-call-9",
                    max_steps=6,
                )
            )
            run_task = asyncio.create_task(
                engine.run_task_as_harness(
                    goal=task_req.params.goal,
                    task_id=task_req.params.task_id,
                    max_steps=task_req.params.max_steps,
                    on_progress=lambda p: progress_seen.append(p),
                )
            )

            await asyncio.wait_for(approval_arrived.wait(), timeout=3.0)
            assert captured_approval["run_id"] == "voice-task-42"

            # Steer the live voice run directly via HarnessEngine
            steer_out = await engine.steer_run("voice-task-42", "Proceed carefully")
            assert steer_out["accepted"] is True

            # Approve the destructive action live from HarnessView
            approve_out = await engine.resolve_approval(
                "voice-task-42",
                captured_approval["approval_id"],
                "allow",
            )
            assert approve_out["resolved"] is True

            result = await asyncio.wait_for(run_task, timeout=5.0)
            assert result.task_id == "voice-task-42"
            assert result.ok is True
            assert result.goal_verified is True
            assert executed == ["tmp_cache"]
            assert len(progress_seen) >= 1

            snap = engine.run_snapshot("voice-task-42")
            assert snap is not None
            assert snap.run.title.startswith("Voice:")
            kinds = {item.kind for item in snap.items}
            assert "user_goal" in kinds
            assert "approval" in kinds
            assert "steering" in kinds
            assert "summary" in kinds
        finally:
            await engine.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# eval_local_planner.py --replay-trajectory parsing & mocked execution
# ---------------------------------------------------------------------------


def _load_eval_module():
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "eval_local_planner.py"
    spec = importlib.util.spec_from_file_location("eval_local_planner", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_eval_local_planner_replay_trajectory_mocked(tmp_path: Path) -> None:
    mod = _load_eval_module()
    store = _build_store(tmp_path)
    try:
        store.create_run(run_id="rep-1", goal="Open https://example.com")
        store.append_event(
            "rep-1",
            "item_updated",
            {"item_id": "g1", "kind": "user_goal", "text": "Open https://example.com"},
            item_id="g1",
        )
        store.append_event(
            "rep-1",
            "item_updated",
            {
                "item_id": "t1",
                "kind": "browser_action",
                "status": "completed",
                "tool": "open_url",
                "result": {
                    "ok": True,
                    "url": "https://example.com",
                    "goal_verified": True,
                    "verification_scope": "browser_dom",
                },
            },
            item_id="t1",
        )
        store.append_event(
            "rep-1",
            "item_updated",
            {"item_id": "s1", "kind": "summary", "goal_verified": True, "text": "Opened"},
            item_id="s1",
        )
        jsonl_path = tmp_path / "traj.jsonl"
        jsonl_path.write_text(store.export_trajectory_jsonl("rep-1"), encoding="utf-8")
    finally:
        store.close()

    cases = mod.parse_trajectory_jsonl(jsonl_path)
    assert len(cases) == 1
    assert cases[0].goal == "Open https://example.com"
    assert cases[0].expected_tools == ["open_url"]
    assert cases[0].expected_verified is True

    mock_provider = _ScriptedProvider(
        [
            [
                StreamChunk(
                    type="tool_call",
                    tool_call=ToolCall(
                        id="c1",
                        name="open_url",
                        arguments={"url": "https://example.com"},
                    ),
                ),
                StreamChunk(type="done", usage=TokenUsage(input_tokens=120, output_tokens=20)),
            ],
            [
                StreamChunk(type="text_delta", text="Opened example.com"),
                StreamChunk(type="done", usage=TokenUsage(input_tokens=140, output_tokens=10)),
            ],
        ]
    )

    args = mod._parse_args(["--replay-trajectory", str(jsonl_path)])
    report = asyncio.run(mod._run_replay_trajectory(args, provider_override=mock_provider))
    assert report["mode"] == "replay_trajectory"
    assert report["aggregate"]["runs_passed"] == 1
    assert report["aggregate"]["runs_total"] == 1
    assert report["aggregate"]["avg_tool_recall"] == 1.0
    assert report["aggregate"]["valid_tool_call_rate"] == 1.0


# ---------------------------------------------------------------------------
# PR 4 review regression tests
# ---------------------------------------------------------------------------


def test_worktree_rollback_on_junction_failure_and_dirty_pyproject(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_temp_git_repo(repo)
    (repo / "ui").mkdir(exist_ok=True)
    (repo / "ui" / "package.json").write_text("{}\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    _git(repo, "add", "ui/package.json", "pyproject.toml")
    _git(repo, "commit", "-m", "add manifests")
    (repo / ".venv").mkdir()
    (repo / "ui" / "node_modules").mkdir()

    # 1. Partial failure during junction creation rolls back junction, worktree, and branch.
    wt_fail = tmp_path / "wt-fail"
    created: set[Path] = set()

    def _mk_fail(link: Path, _target: Path) -> None:
        if link.name == "node_modules":
            raise RuntimeError("simulated junction failure")
        link.mkdir(parents=True, exist_ok=True)
        created.add(link)

    def _rm_fail(link: Path) -> None:
        created.discard(link)
        if link.is_dir():
            link.rmdir()

    mgr_fail = WorktreeManager(
        junction_fn=_mk_fail,
        unlink_junction_fn=_rm_fail,
        is_junction_fn=lambda p: p in created,
    )
    with pytest.raises(RuntimeError, match="simulated junction failure"):
        mgr_fail.create_worktree(repo, branch_name="feat/rollback-fail", worktree_path=wt_fail)
    assert not created
    assert not wt_fail.exists()
    branches = _git(repo, "branch", "--list", "feat/rollback-fail").stdout.strip()
    assert branches == ""

    # 2. Uncommitted working-tree changes to pyproject.toml skip .venv junction with warning.
    (repo / "pyproject.toml").write_text('[project]\nname = "changed"\n', encoding="utf-8")
    wt_dirty = tmp_path / "wt-dirty"
    jset: set[Path] = set()
    mgr_dirty = WorktreeManager(
        junction_fn=lambda link, _t: (link.mkdir(parents=True, exist_ok=True), jset.add(link)),
        unlink_junction_fn=lambda link: (jset.discard(link), link.rmdir()),
        is_junction_fn=lambda p: p in jset,
    )
    info = mgr_dirty.create_worktree(repo, branch_name="feat/dirty-deps", worktree_path=wt_dirty)
    assert any("pyproject.toml" in w for w in info.warnings)
    assert (wt_dirty / ".venv") not in jset
    mgr_dirty.remove_worktree(wt_dirty, repo_root=repo, delete_branch="feat/dirty-deps")


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Windows NTFS junctions only")
def test_worktree_real_windows_junctions_with_spaces(tmp_path: Path) -> None:
    repo = tmp_path / "repo with spaces"
    _init_temp_git_repo(repo)
    (repo / "ui").mkdir(exist_ok=True)
    (repo / "ui" / "package.json").write_text("{}\n", encoding="utf-8")
    _git(repo, "add", "ui/package.json")
    _git(repo, "commit", "-m", "add ui")
    (repo / ".venv").mkdir()
    (repo / ".venv" / "keep.txt").write_text("venv-ok", encoding="utf-8")
    (repo / "ui" / "node_modules").mkdir()
    (repo / "ui" / "node_modules" / "nm.txt").write_text("nm-ok", encoding="utf-8")

    wt = tmp_path / "wt with spaces"
    mgr = WorktreeManager()
    info = mgr.create_worktree(repo, branch_name="feat/win-spaces", worktree_path=wt)
    assert len(info.junctions) == 2
    assert (wt / ".venv" / "keep.txt").read_text(encoding="utf-8") == "venv-ok"
    res = mgr.remove_worktree(wt, repo_root=repo, delete_branch="feat/win-spaces")
    assert res["ok"] is True
    assert len(res["unlinked_junctions"]) == 2
    assert not wt.exists()
    assert (repo / ".venv" / "keep.txt").read_text(encoding="utf-8") == "venv-ok"
    assert (repo / "ui" / "node_modules" / "nm.txt").read_text(encoding="utf-8") == "nm-ok"


def test_plan_to_execute_promotion_captures_baseline_ref(tmp_path: Path) -> None:
    async def _run() -> None:
        repo = tmp_path / "repo"
        _init_temp_git_repo(repo)
        # Pre-existing uncommitted user edit before Harness run starts
        (repo / "README.md").write_text("preexisting user edit\n", encoding="utf-8")
        store = _build_store(tmp_path)
        reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))

        def _edit_app(path: str, content: str) -> dict[str, Any]:
            (repo / path).write_text(content, encoding="utf-8")
            return {
                "ok": True,
                "path": path,
                "goal_verified": True,
                "verification_scope": "in_app_view",
            }

        reg.register(
            name="manage_file",
            description="Write a file",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
            risk_level="reversible",
            auto_approve=True,
            handler=_edit_app,
            policy=ToolPolicyMetadata(
                category="file",
                effect="workspace_write",
                expected_verification_scope="in_app_view",
            ),
        )
        provider = _ScriptedProvider(
            [
                [
                    StreamChunk(type="text_delta", text="Plan ready."),
                    StreamChunk(type="done", usage=TokenUsage(input_tokens=5, output_tokens=5)),
                ],
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="tc-plan-exec",
                            name="manage_file",
                            arguments={
                                "path": "src/app.py",
                                "content": "def greet(): return 'v2'\n",
                            },
                        ),
                    ),
                    StreamChunk(type="done", usage=TokenUsage(input_tokens=10, output_tokens=5)),
                ],
                [
                    StreamChunk(type="text_delta", text="Updated src/app.py."),
                    StreamChunk(type="done", usage=TokenUsage(input_tokens=10, output_tokens=5)),
                ],
            ]
        )
        engine = HarnessEngine(store=store, registry=reg, local_provider=provider)
        try:
            summary = await engine.create_run(
                HarnessRunCreateParams(
                    goal="Edit src/app.py",
                    workspace_path=str(repo),
                    interaction_mode="plan",
                    permission_mode="auto_safe",
                )
            )
            for _ in range(200):
                row = store.get_run(summary.run_id)
                if row and row["status"] == "awaiting_plan":
                    break
                await asyncio.sleep(0.02)
            assert row is not None and row["status"] == "awaiting_plan"

            await engine.set_mode(summary.run_id, interaction_mode="execute")
            for _ in range(200):
                row = store.get_run(summary.run_id)
                if row and row["status"] in ("succeeded", "failed"):
                    break
                await asyncio.sleep(0.02)
            assert row is not None and row["status"] == "succeeded"

            ckpts = store.list_checkpoints(summary.run_id)
            assert len(ckpts) == 1
            assert ckpts[0]["from_ref"] == f"refs/clea/checkpoints/{summary.run_id}/t0"
            assert ckpts[0]["changed_files"] == ["src/app.py"]

            # Rollback restores src/app.py while preserving user's preexisting README.md edit.
            rb = await engine.rollback_checkpoint(
                summary.run_id, ckpts[0]["checkpoint_id"], confirm=True
            )
            assert rb.ok is True and rb.rolled_back is True
            assert (repo / "README.md").read_text(encoding="utf-8") == "preexisting user edit\n"
            assert "return 'hello'" in (repo / "src" / "app.py").read_text(encoding="utf-8")
        finally:
            await engine.close()

    asyncio.run(_run())


def test_eval_parse_trajectory_ignores_approval_items(tmp_path: Path) -> None:
    mod = _load_eval_module()
    store = _build_store(tmp_path)
    try:
        store.create_run(run_id="rep-app", goal="Delete tmp_cache")
        store.append_event(
            "rep-app",
            "item_updated",
            {"item_id": "g1", "kind": "user_goal", "text": "Delete tmp_cache"},
            item_id="g1",
        )
        store.append_event(
            "rep-app",
            "item_updated",
            {"item_id": "ap1", "kind": "approval", "status": "completed", "tool": "manage_file"},
            item_id="ap1",
        )
        store.append_event(
            "rep-app",
            "item_updated",
            {
                "item_id": "t1",
                "kind": "tool_call",
                "status": "completed",
                "tool": "manage_file",
                "result": {"ok": True, "goal_verified": True},
            },
            item_id="t1",
        )
        jp = tmp_path / "rep-app.jsonl"
        jp.write_text(store.export_trajectory_jsonl("rep-app"), encoding="utf-8")
    finally:
        store.close()

    cases = mod.parse_trajectory_jsonl(jp)
    assert len(cases) == 1
    assert cases[0].expected_tools == ["manage_file"]
    assert cases[0].recorded_results_by_tool["manage_file"] == [{"ok": True, "goal_verified": True}]


def test_voice_run_cancel_during_pending_approval_returns_cancelled(tmp_path: Path) -> None:
    async def _run() -> None:
        store = _build_store(tmp_path)
        reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "cancel_audit.jsonl"))
        reg.register(
            name="manage_file",
            description="Delete file",
            input_schema={
                "type": "object",
                "properties": {"action": {"type": "string"}, "path": {"type": "string"}},
                "required": ["action", "path"],
            },
            risk_level="destructive",
            auto_approve=False,
            handler=lambda action, path: {"ok": True, "goal_verified": True},
            policy=ToolPolicyMetadata(category="file", effect="destructive"),
        )
        provider = _ScriptedProvider(
            [
                [
                    StreamChunk(
                        type="tool_call",
                        tool_call=ToolCall(
                            id="vc-cancel",
                            name="manage_file",
                            arguments={"action": "delete", "path": "x"},
                        ),
                    ),
                    StreamChunk(type="done", usage=TokenUsage(input_tokens=5, output_tokens=5)),
                ]
            ]
        )
        approval_seen = asyncio.Event()

        def _on_ev(frame: Any) -> None:
            if getattr(frame, "event", "") == "harness.approval_requested":
                approval_seen.set()

        engine = HarnessEngine(
            store=store,
            registry=reg,
            local_provider=provider,
            on_event=_on_ev,
        )
        try:
            task = asyncio.create_task(
                engine.run_task_as_harness(goal="Delete x", task_id="voice-cancel-app")
            )
            await asyncio.wait_for(approval_seen.wait(), timeout=3.0)
            cancel_out = await engine.cancel_run("voice-cancel-app", reason="user_barge_in")
            assert cancel_out["cancelled"] is True
            res = await asyncio.wait_for(task, timeout=3.0)
            assert res.status == "cancelled"
            assert res.abort_reason == "user_barge_in"
            assert res.goal_verified is False
        finally:
            await engine.close()

    asyncio.run(_run())


def test_voice_harness_external_cancel_finalizes_once(tmp_path: Path) -> None:
    class _BlockingProvider(LLMProvider):
        provider_name = "ollama"

        async def stream_turn(self, *args: Any, **kwargs: Any):
            await asyncio.sleep(10)
            if False:  # pragma: no cover
                yield StreamChunk(type="done")

    async def _run() -> None:
        store = HarnessEventStore(db_path=tmp_path / "harness.db")
        reg = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))
        events: list[Any] = []
        engine = HarnessEngine(
            store=store,
            registry=reg,
            local_provider=_BlockingProvider(),
            on_event=lambda ev: events.append(ev),
        )
        try:
            task = asyncio.create_task(
                engine.run_task_as_harness(goal="Wait forever", task_id="voice-ext-cancel")
            )
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            persisted = [
                json.loads(line)
                for line in store.export_trajectory_jsonl("voice-ext-cancel").splitlines()
                if line.strip()
            ]
            persisted_cancels = [
                e
                for e in persisted
                if e.get("event_type") == "run_updated"
                and (e.get("payload") or {}).get("status") == "cancelled"
            ]
            emitted_cancels = [
                e
                for e in events
                if getattr(e, "event", None) == "harness.run_updated"
                and getattr(e.data, "status", None) == "cancelled"
            ]
            assert len(persisted_cancels) == 1
            assert len(emitted_cancels) == 1
        finally:
            await engine.close()

    asyncio.run(_run())


def test_checkpoint_rollback_uses_no_renames_and_unlinks_symlink_target_safely(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_temp_git_repo(repo)
    (repo / "keep.txt").write_text("precious\n" * 20, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add keep")

    store = HarnessEventStore(db_path=tmp_path / "harness.db")
    try:
        store.create_run(run_id="run-norename", goal="copy file", workspace_path=str(repo))
        recorded_cmds: list[list[str]] = []
        orig_run = subprocess.run

        def _spy_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if isinstance(cmd, list) and cmd[:2] == ["git", "diff"] and "--name-status" in cmd:
                recorded_cmds.append(list(cmd))
            return orig_run(cmd, *args, **kwargs)

        svc = CheckpointService(store, run_fn=_spy_run)
        t0 = svc.capture_baseline("run-norename", repo)
        assert t0 is not None
        (repo / "copy.txt").write_text("precious\n" * 20, encoding="utf-8")
        _git(repo, "config", "diff.renames", "copies")

        ckpt = svc.capture_turn_checkpoint("run-norename", repo, turn_index=1, from_ref=t0)
        assert ckpt is not None
        res = svc.rollback("run-norename", ckpt["checkpoint_id"], confirm=True)
        assert res.ok is True
        assert res.rolled_back is True
        assert (repo / "keep.txt").exists()
        assert not (repo / "copy.txt").exists()
        assert any("--no-renames" in cmd for cmd in recorded_cmds)

        # Also test symlink deletion without deleting target file when OS permits symlinks.
        link = repo / "alias.txt"
        try:
            os.symlink(repo / "keep.txt", link)
        except OSError:
            pass
        else:
            ckpt2 = svc.capture_turn_checkpoint("run-norename", repo, turn_index=2, from_ref=t0)
            assert ckpt2 is not None
            res2 = svc.rollback("run-norename", ckpt2["checkpoint_id"], confirm=True)
            assert res2.ok is True
            assert res2.rolled_back is True
            assert (repo / "keep.txt").exists()
            assert not link.is_symlink() and not link.exists()
    finally:
        store.close()
