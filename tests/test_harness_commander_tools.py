"""Unit tests for Harness Commander orchestration tools and CleaDaemon registration."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from clea.core.agent import AgentLoop
from clea.core.daemon import CleaDaemon
from clea.core.hooks import HookContext, HookPipeline, RuntimePolicyApprovalHook
from clea.core.policy import InteractionMode, RuntimePermissionMode, RuntimePolicyEngine
from clea.core.protocol import (
    HarnessAttachment,
    HarnessRunCreateParams,
    HarnessRunSnapshotResult,
    HarnessRunSummary,
    HarnessTimelineItem,
)
from clea.core.sessions import Session
from clea.harness.commander_tools import register_harness_commander_tools
from clea.harness.output_hub import CommandOutputHub
from clea.harness.store import HarnessEventStore
from clea.memory.store import MemoryStore
from clea.providers.base import LLMProvider, Message, StreamChunk
from clea.tools.registry import AuditLogger, RiskLevel, ToolDefinition, ToolRegistry


class _StubEngine:
    """Minimal mocked HarnessEngine implementing Commander tool entry points."""

    def __init__(self, *, support_steer_attachments: bool = True) -> None:
        self.output_hub = CommandOutputHub()
        self.created_params: list[HarnessRunCreateParams] = []
        self.steered_calls: list[tuple[str, str, list[HarnessAttachment] | None]] = []
        self.cancelled_calls: list[tuple[str, str]] = []
        self.runs: dict[str, HarnessRunSummary] = {}
        self.items_by_run: dict[str, list[HarnessTimelineItem]] = {}
        self.raise_on_create: Exception | None = None
        self.raise_on_steer: Exception | None = None
        self.raise_on_cancel: Exception | None = None
        self.store = self
        if not support_steer_attachments:
            self.steer_run = self._legacy_steer_run  # type: ignore[method-assign]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        run = self.runs.get(run_id)
        return run.model_dump() if run is not None else None

    async def create_run(self, params: HarnessRunCreateParams) -> HarnessRunSummary:
        if self.raise_on_create is not None:
            raise self.raise_on_create
        self.created_params.append(params)
        summary = HarnessRunSummary(
            run_id=params.run_id or f"run-{len(self.created_params)}",
            title=params.title or params.goal[:40],
            status="running",
            adapter=params.adapter,
            attachments=params.attachments,
            workspace_path=params.workspace_path,
            interaction_mode=params.interaction_mode,
            permission_mode=params.permission_mode,
            model_route=params.model_route,
            goal=params.goal,
            summary="Started agent",
        )
        self.runs[summary.run_id] = summary
        self.items_by_run.setdefault(summary.run_id, [])
        return summary

    async def steer_run(
        self,
        run_id: str,
        instruction: str,
        *,
        attachments: list[HarnessAttachment] | None = None,
    ) -> dict[str, Any]:
        if self.raise_on_steer is not None:
            raise self.raise_on_steer
        self.steered_calls.append((run_id, instruction, attachments))
        if run_id not in self.runs:
            return {
                "ok": False,
                "run_id": run_id,
                "accepted": False,
                "message": f"No active Harness run found with run_id '{run_id}'.",
            }
        return {
            "ok": True,
            "run_id": run_id,
            "accepted": True,
            "message": "Steering instruction queued.",
        }

    async def _legacy_steer_run(self, run_id: str, instruction: str) -> dict[str, Any]:
        self.steered_calls.append((run_id, instruction, None))
        return {
            "ok": True,
            "run_id": run_id,
            "accepted": True,
            "message": "Legacy steer accepted.",
        }

    def run_snapshot(self, run_id: str, *, limit: int = 80) -> HarnessRunSnapshotResult | None:
        run = self.runs.get(run_id)
        if run is None:
            return None
        items = self.items_by_run.get(run_id, [])[-limit:]
        return HarnessRunSnapshotResult(
            ok=True,
            run=run,
            items=items,
            snapshot_seq=len(items),
        )

    async def cancel_run(self, run_id: str, reason: str = "user_cancelled") -> dict[str, Any]:
        if self.raise_on_cancel is not None:
            raise self.raise_on_cancel
        self.cancelled_calls.append((run_id, reason))
        run = self.runs.get(run_id)
        if run is None:
            return {
                "ok": False,
                "run_id": run_id,
                "cancelled": False,
                "status": "not_found",
                "message": f"No Harness run found with run_id '{run_id}'.",
            }
        self.runs[run_id] = run.model_copy(update={"status": "cancelled"})
        return {
            "ok": True,
            "run_id": run_id,
            "cancelled": True,
            "status": "cancelled",
            "message": f"Cancelled ({reason}).",
        }


class _NoopProvider(LLMProvider):
    provider_name = "mock"
    compact_tool_schemas = False

    @property
    def model_name(self) -> str:
        return "mock-model"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
    ) -> AsyncIterator[StreamChunk]:
        yield StreamChunk(type="text_delta", text="ok")
        yield StreamChunk(type="done")


def _make_registry(tmp_path: Path) -> ToolRegistry:
    return ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "logs" / "audit.jsonl"))


class TestHarnessCommanderToolMetadata:
    def test_registers_all_four_tools_idempotently_with_policy_metadata(
        self, tmp_path: Path
    ) -> None:
        registry = _make_registry(tmp_path)
        engine = _StubEngine()
        register_harness_commander_tools(registry, engine)  # type: ignore[arg-type]
        # Second registration must be a safe idempotent no-op.
        register_harness_commander_tools(registry, engine)  # type: ignore[arg-type]

        names = {
            "harness_spawn_agent",
            "harness_message_agent",
            "harness_read_agent",
            "harness_stop_agent",
        }
        for name in names:
            defn = registry.get(name)
            assert defn.policy is not None
            assert defn.policy.compact_description is not None
            assert len(defn.policy.compact_description) <= 150
            assert defn.policy.capability_group == "core"
            mcp = defn.to_mcp_tool()
            assert set(mcp.keys()) == {"name", "description", "inputSchema"}

        read_def = registry.get("harness_read_agent")
        assert read_def.risk_level is RiskLevel.READ_ONLY
        assert read_def.policy is not None
        assert read_def.policy.effect == "read_only"
        assert read_def.policy.parallel_safe is True

        for mut_name in ("harness_spawn_agent", "harness_message_agent", "harness_stop_agent"):
            mut_def = registry.get(mut_name)
            assert mut_def.risk_level is RiskLevel.REVERSIBLE
            assert mut_def.policy is not None
            assert mut_def.policy.effect == "os_mutate"
            assert mut_def.policy.parallel_safe is False

    @pytest.mark.asyncio
    async def test_hook_pipeline_enforces_plan_mode_and_supervised_policy(
        self, tmp_path: Path
    ) -> None:
        registry = _make_registry(tmp_path)
        engine = _StubEngine()
        register_harness_commander_tools(registry, engine)  # type: ignore[arg-type]

        policy_engine = RuntimePolicyEngine()
        pipeline = HookPipeline()
        pipeline.add("before_tool_call", RuntimePolicyApprovalHook(policy_engine))

        # Plan mode allows harness_read_agent and blocks harness_spawn_agent.
        read_ctx = await pipeline.run_before_tool_call(
            HookContext(
                stage="before_tool_call",
                tool_name="harness_read_agent",
                arguments={"run_id": "r1"},
                tool_definition=registry.get("harness_read_agent"),
                interaction_mode=InteractionMode.PLAN,
                permission_mode=RuntimePermissionMode.SUPERVISED,
            )
        )
        assert read_ctx.short_circuit is False
        assert read_ctx.policy_decision is not None
        assert read_ctx.policy_decision.allowed is True
        assert read_ctx.policy_decision.requires_approval is False

        spawn_plan_ctx = await pipeline.run_before_tool_call(
            HookContext(
                stage="before_tool_call",
                tool_name="harness_spawn_agent",
                arguments={"goal": "Run tests"},
                tool_definition=registry.get("harness_spawn_agent"),
                interaction_mode=InteractionMode.PLAN,
                permission_mode=RuntimePermissionMode.SUPERVISED,
            )
        )
        assert spawn_plan_ctx.short_circuit is True
        assert spawn_plan_ctx.blocked_payload is not None
        assert spawn_plan_ctx.blocked_payload["status"] == "blocked_plan_mode"

        # Supervised execute mode marks mutating commander tools as requires_approval.
        spawn_sup_ctx = await pipeline.run_before_tool_call(
            HookContext(
                stage="before_tool_call",
                tool_name="harness_spawn_agent",
                arguments={"goal": "Run tests"},
                tool_definition=registry.get("harness_spawn_agent"),
                interaction_mode=InteractionMode.EXECUTE,
                permission_mode=RuntimePermissionMode.SUPERVISED,
            )
        )
        assert spawn_sup_ctx.policy_decision is not None
        assert spawn_sup_ctx.policy_decision.requires_approval is True


class TestHarnessCommanderToolHandlers:
    @pytest.mark.asyncio
    async def test_spawn_message_read_and_stop_lifecycle_with_redaction(
        self, tmp_path: Path
    ) -> None:
        registry = _make_registry(tmp_path)
        engine = _StubEngine()
        register_harness_commander_tools(registry, engine)  # type: ignore[arg-type]

        workspace = tmp_path / "demo-repo"
        workspace.mkdir()

        spawn_res = await registry.execute(
            "harness_spawn_agent",
            {
                "goal": "Audit auth with api_key=supersecret12345",
                "title": "Auth Auditor",
                "adapter": "claude_code",
                "workspace_path": str(workspace),
                "permission_mode": "auto_workspace_edits",
                "model_route": "local_only",
                "attachments": [
                    {
                        "name": "notes.md",
                        "path": str(workspace / "notes.md"),
                        "mime_type": "text/markdown",
                        "size_bytes": 64,
                        "content_preview": "Authorization: Bearer tok_secret_99999\nCheck flow",
                    }
                ],
            },
        )
        assert spawn_res["ok"] is True
        assert spawn_res["run_id"] == "run-1"
        assert spawn_res["title"] == "Auth Auditor"
        assert spawn_res["adapter"] == "claude_code"
        assert spawn_res["status"] == "running"
        assert spawn_res["workspace_path"] == str(workspace)
        assert len(engine.created_params) == 1
        created = engine.created_params[0]
        assert "supersecret12345" not in created.goal
        assert "[REDACTED]" in created.goal
        assert len(created.attachments) == 1
        assert "tok_secret_99999" not in (created.attachments[0].content_preview or "")
        assert "[REDACTED]" in (created.attachments[0].content_preview or "")

        # Message / steer agent with attachment.
        msg_res = await registry.execute(
            "harness_message_agent",
            {
                "run_id": "run-1",
                "message": "Focus on tests token=secret_steer_777",
                "attachments": [{"name": "extra.py", "content_preview": "print(1)"}],
            },
        )
        assert msg_res == {
            "ok": True,
            "run_id": "run-1",
            "accepted": True,
            "message": "Steering instruction queued.",
            "title": "Auth Auditor",
        }
        assert len(engine.steered_calls) == 1
        s_rid, s_msg, s_atts = engine.steered_calls[0]
        assert s_rid == "run-1"
        assert "secret_steer_777" not in s_msg
        assert "[REDACTED]" in s_msg
        assert s_atts is not None and len(s_atts) == 1 and s_atts[0].name == "extra.py"

        # Populate persisted items + live command output (including a secret) and read agent.
        engine.items_by_run["run-1"] = [
            HarnessTimelineItem(
                item_id="item-1",
                kind="command",
                seq=1,
                status="running",
                title="pytest",
                text="Running suite password=secret_pw_1",
            )
        ]
        engine.output_hub.append_sync(
            "run-1", "item-1", "stdout", "PASS test_a.py\napi_key=live_secret_888\n"
        )
        engine.output_hub.append_sync("run-1", "live-only-cmd", "stderr", "streaming stderr line\n")

        read_res = await registry.execute("harness_read_agent", {"run_id": "run-1", "limit": 5})
        assert read_res["ok"] is True
        assert read_res["run_id"] == "run-1"
        assert read_res["title"] == "Auth Auditor"
        assert read_res["adapter"] == "claude_code"
        assert read_res["status"] == "running"
        assert len(read_res["recent_items"]) == 2
        first_item = read_res["recent_items"][0]
        assert "secret_pw_1" not in first_item["text"]
        assert "[REDACTED]" in first_item["text"]
        assert "live_secret_888" not in first_item["live_output"]
        assert "[REDACTED]" in first_item["live_output"]
        assert "PASS test_a.py" in first_item["live_output"]
        second_item = read_res["recent_items"][1]
        assert second_item["item_id"] == "live-only-cmd"
        assert "streaming stderr line" in second_item["text"]

        # Stop agent cleanly.
        stop_res = await registry.execute(
            "harness_stop_agent",
            {"run_id": "run-1", "reason": "user_done"},
        )
        assert stop_res == {
            "ok": True,
            "run_id": "run-1",
            "cancelled": True,
            "status": "cancelled",
            "message": "Cancelled (user_done).",
        }
        assert engine.cancelled_calls == [("run-1", "user_done")]

    @pytest.mark.asyncio
    async def test_error_cases_protected_paths_and_legacy_steer_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data_dir = tmp_path / "clea_data"
        data_dir.mkdir()
        monkeypatch.setenv("CLEA_DATA_DIR", str(data_dir))

        registry = _make_registry(tmp_path)
        engine = _StubEngine(support_steer_attachments=False)
        register_harness_commander_tools(registry, engine)  # type: ignore[arg-type]

        # Empty goal & unsupported adapter rejected cleanly.
        bad_goal = await registry.execute("harness_spawn_agent", {"goal": "   "})
        assert bad_goal["ok"] is False
        assert "empty" in bad_goal["error"].lower()

        bad_adapter = await registry.execute(
            "harness_spawn_agent", {"goal": "Do work", "adapter": "nonexistent_cli"}
        )
        assert bad_adapter["ok"] is False
        assert "Unsupported adapter" in bad_adapter["error"]

        # Protected workspace_path (.env / CLEA_DATA_DIR) blocked.
        protected_ws = await registry.execute(
            "harness_spawn_agent",
            {"goal": "Inspect secrets", "workspace_path": str(data_dir)},
        )
        assert protected_ws["ok"] is False
        assert "protected" in protected_ws["error"].lower()

        # Protected attachment path (.env) blocked.
        protected_att = await registry.execute(
            "harness_spawn_agent",
            {
                "goal": "Read file",
                "attachments": [{"name": ".env", "path": str(tmp_path / ".env")}],
            },
        )
        assert protected_att["ok"] is False
        assert "protected" in protected_att["error"].lower()

        # Legacy steer_run without attachments kwarg works seamlessly.
        legacy_msg = await registry.execute(
            "harness_message_agent",
            {"run_id": "r-legacy", "message": "Continue"},
        )
        assert legacy_msg["ok"] is True
        assert legacy_msg["accepted"] is True
        assert engine.steered_calls == [("r-legacy", "Continue", None)]

        # Missing run on read & stop.
        missing_read = await registry.execute("harness_read_agent", {"run_id": "missing-id"})
        assert missing_read["ok"] is False
        assert missing_read["status"] == "not_found"

        missing_stop = await registry.execute("harness_stop_agent", {"run_id": "missing-id"})
        assert missing_stop["ok"] is False
        assert missing_stop["cancelled"] is False
        assert missing_stop["status"] == "not_found"

        # Engine exceptions return sanitized error payloads instead of leaking secrets.
        engine.raise_on_create = RuntimeError("Crash with api_key=leak_me_999")
        err_spawn = await registry.execute("harness_spawn_agent", {"goal": "Boom"})
        assert err_spawn["ok"] is False
        assert "leak_me_999" not in err_spawn["error"]
        assert "[REDACTED]" in err_spawn["error"]


class TestDaemonRegistersCommanderTools:
    def test_clea_daemon_registers_commander_tools_automatically(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        memory = MemoryStore(base_dir=tmp_path / "memory")
        registry = _make_registry(tmp_path)
        agent = AgentLoop(
            provider=_NoopProvider(),
            registry=registry,
            memory=memory,
            background_memory_hooks=False,
        )
        daemon = CleaDaemon(
            agent=agent,
            host="127.0.0.1",
            port=0,
            extension_bridge_port=0,
            harness_store=HarnessEventStore(db_path=tmp_path / "harness.db"),
        )
        try:
            registered = {d.name for d in daemon.agent.registry.list_definitions()}
            assert {
                "harness_spawn_agent",
                "harness_message_agent",
                "harness_read_agent",
                "harness_stop_agent",
            }.issubset(registered)
            # Confirm AgentLoop dynamic tool selection includes them for action turns.
            monkeypatch.setenv("CLEA_CHAT_DYNAMIC_TOOLS", "1")
            session_tools = {
                t.name
                for t in daemon.agent.select_tools_for_turn(
                    "Spawn Claude Code to fix failing tests",
                    session=Session(id="sess-commander"),
                )
            }
            assert {
                "harness_spawn_agent",
                "harness_message_agent",
                "harness_read_agent",
                "harness_stop_agent",
            }.issubset(session_tools)
        finally:
            daemon.harness_store.close()
            memory.close()


class _UnreachableLocalProvider(LLMProvider):
    provider_name = "openai_compat"

    @property
    def model_name(self) -> str:
        return "qwen3.5:4b"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
    ) -> AsyncIterator[StreamChunk]:
        from clea.providers.openai_compat import OpenAICompatError

        raise OpenAICompatError(
            "Local planner endpoint unreachable (http://127.0.0.1:11434/v1); "
            "ensure Ollama is running."
        )
        if False:  # pragma: no cover
            yield StreamChunk(type="done")


class _CloudFallbackProvider(LLMProvider):
    provider_name = "gemini"

    def __init__(self) -> None:
        self.calls = 0

    @property
    def model_name(self) -> str:
        return "gemini-cloud-stub"

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolDefinition],
        system_prompt: str,
    ) -> AsyncIterator[StreamChunk]:
        from clea.providers.base import ToolCall

        self.calls += 1
        if self.calls == 1:
            yield StreamChunk(
                type="tool_call",
                tool_call=ToolCall(id="tc-cloud-1", name="search_files", arguments={"query": "x"}),
            )
            yield StreamChunk(type="done")
            return
        yield StreamChunk(type="text_delta", text="Completed via cloud fallback.")
        yield StreamChunk(type="done")


class TestAutoRouteLocalUnreachableFallback:
    @pytest.mark.asyncio
    async def test_auto_route_falls_back_to_cloud_when_local_ollama_unreachable(
        self, tmp_path: Path
    ) -> None:
        import asyncio

        from clea.core.protocol import HarnessRunCreateParams
        from clea.harness.engine import HarnessEngine

        store = HarnessEventStore(db_path=tmp_path / "harness.db")
        registry = _make_registry(tmp_path)
        registry.register(
            name="search_files",
            description="Stub search files tool",
            input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
            risk_level=RiskLevel.READ_ONLY,
            handler=lambda query="": {
                "ok": True,
                "matches": ["index.html"],
                "goal_verified": True,
                "verification_scope": "mcp",
            },
        )
        cloud = _CloudFallbackProvider()
        engine = HarnessEngine(
            store=store,
            registry=registry,
            local_provider=_UnreachableLocalProvider(),
            cloud_provider=cloud,
        )
        try:
            summary = await engine.create_run(
                HarnessRunCreateParams(
                    goal="Search for files in workspace",
                    model_route="auto",
                )
            )
            # Wait for background run task to settle.
            for _ in range(50):
                row = store.get_run(summary.run_id)
                if row and row["status"] in {"succeeded", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.02)

            final_row = store.get_run(summary.run_id)
            assert final_row is not None
            assert cloud.calls >= 2
            assert final_row["provider_route"] == "cloud"
            assert final_row["status"] == "succeeded"
            assert final_row["goal_verified"] is True
        finally:
            await engine.close()

    @pytest.mark.asyncio
    async def test_local_only_route_still_fails_closed_when_ollama_unreachable(
        self, tmp_path: Path
    ) -> None:
        import asyncio

        from clea.core.protocol import HarnessRunCreateParams
        from clea.harness.engine import HarnessEngine

        store = HarnessEventStore(db_path=tmp_path / "harness.db")
        registry = _make_registry(tmp_path)
        cloud = _CloudFallbackProvider()
        engine = HarnessEngine(
            store=store,
            registry=registry,
            local_provider=_UnreachableLocalProvider(),
            cloud_provider=cloud,
        )
        try:
            summary = await engine.create_run(
                HarnessRunCreateParams(
                    goal="Must stay local",
                    model_route="local_only",
                )
            )
            for _ in range(50):
                row = store.get_run(summary.run_id)
                if row and row["status"] in {"succeeded", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.02)

            final_row = store.get_run(summary.run_id)
            assert final_row is not None
            assert cloud.calls == 0
            assert final_row["provider_route"] == "local"
            assert final_row["status"] == "failed"

            # Messaging the finished clea_local run surfaces a clear terminal-status hint.
            register_harness_commander_tools(registry, engine)
            msg_res = await registry.execute(
                "harness_message_agent",
                {"run_id": summary.run_id, "message": "Try again"},
            )
            assert msg_res["ok"] is False
            assert msg_res["accepted"] is False
            assert "terminal status 'failed'" in msg_res["message"]
            assert "Do not retry harness_message_agent" in msg_res["message"]
        finally:
            await engine.close()
