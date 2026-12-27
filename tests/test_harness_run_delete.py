"""Unit tests for Harness run deletion, clearing, event broadcasting, and RPC dispatch."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from clea.core.protocol import (
    METHOD_RESULTS,
    HarnessRunDeletedEvent,
    HarnessRunDeleteRequest,
    HarnessRunDeleteResult,
    HarnessRunsClearRequest,
    HarnessRunsClearResult,
    parse_frame,
)
from clea.harness.engine import HarnessEngine, _ActiveRun
from clea.harness.rpc import HARNESS_METHODS, dispatch_harness_request
from clea.harness.store import HarnessEventStore
from clea.tools.registry import AuditLogger, ToolRegistry


def _make_engine(
    tmp_path: Path,
    events: list[Any],
) -> tuple[HarnessEventStore, HarnessEngine]:
    store = HarnessEventStore(tmp_path / "harness.db")
    registry = ToolRegistry(audit_logger=AuditLogger(log_path=tmp_path / "audit.jsonl"))

    async def _on_event(frame: Any) -> None:
        events.append(frame)

    engine = HarnessEngine(store=store, registry=registry, on_event=_on_event)
    return store, engine


class _FakeDaemon:
    def __init__(self, engine: HarnessEngine) -> None:
        self.harness_engine = engine
        self.responses: list[tuple[Any, Any]] = []
        self.audit_entries: list[tuple[str, dict[str, Any]]] = []

    def _audit_log(self, event: str, **fields: Any) -> None:
        self.audit_entries.append((event, fields))

    async def _respond(
        self, ws: Any, req: Any, result: Any = None, error: str | None = None
    ) -> None:
        self.responses.append((req.method, result if error is None else {"error": error}))


class _FakeConn:
    ws = object()


class TestHarnessStoreDeleteAndClear:
    def test_delete_run_cascades_and_bumps_global_seq(self, tmp_path: Path) -> None:
        store = HarnessEventStore(tmp_path / "harness.db")
        try:
            run = store.create_run(goal="Test delete cascade", run_id="r-del-1", status="succeeded")
            store.append_event(
                run["run_id"],
                "item_updated",
                {"item_id": "item-1", "kind": "summary", "text": "done"},
                item_id="item-1",
            )
            store.save_checkpoint(
                checkpoint_id="cp-1",
                run_id=run["run_id"],
                turn_index=1,
                from_ref="ref-a",
                to_ref="ref-b",
            )

            seq_before = store.get_global_seq()
            assert store.delete_run("r-del-1") is True
            assert store.get_global_seq() == seq_before + 1
            assert store.get_run("r-del-1") is None
            assert store.get_events_after("r-del-1") == []
            assert store.list_checkpoints("r-del-1") == []

            # Verify cascades in raw SQLite rows too.
            with sqlite3.connect(str(store.db_path)) as conn:
                ev_count = conn.execute(
                    "SELECT COUNT(*) FROM harness_events WHERE run_id = ?", ("r-del-1",)
                ).fetchone()[0]
                cp_count = conn.execute(
                    "SELECT COUNT(*) FROM harness_checkpoints WHERE run_id = ?", ("r-del-1",)
                ).fetchone()[0]
            assert ev_count == 0
            assert cp_count == 0

            # Deleting unknown ID returns False and does not bump global_seq.
            seq_after = store.get_global_seq()
            assert store.delete_run("does-not-exist") is False
            assert store.get_global_seq() == seq_after
        finally:
            store.close()

    def test_clear_runs_terminal_vs_include_active(self, tmp_path: Path) -> None:
        store = HarnessEventStore(tmp_path / "harness.db")
        try:
            store.create_run(goal="s", run_id="r-ok", status="succeeded")
            store.create_run(goal="f", run_id="r-fail", status="failed")
            store.create_run(goal="c", run_id="r-cancel", status="cancelled")
            store.create_run(goal="run", run_id="r-running", status="running")
            store.create_run(goal="pause", run_id="r-paused", status="paused")
            store.create_run(goal="plan", run_id="r-plan", status="awaiting_plan")

            seq_before = store.get_global_seq()
            deleted_terminal = store.clear_runs(include_active=False)
            assert set(deleted_terminal) == {"r-ok", "r-fail", "r-cancel"}
            assert store.get_global_seq() == seq_before + 1

            remaining_ids = {r["run_id"] for r in store.list_runs()[0]}
            assert remaining_ids == {"r-running", "r-paused", "r-plan"}

            # Second terminal clear is a no-op and does not bump global_seq.
            seq_mid = store.get_global_seq()
            assert store.clear_runs(include_active=False) == []
            assert store.get_global_seq() == seq_mid

            deleted_all = store.clear_runs(include_active=True)
            assert set(deleted_all) == {"r-running", "r-paused", "r-plan"}
            assert store.get_global_seq() == seq_mid + 1
            assert store.list_runs()[0] == []
        finally:
            store.close()


class TestHarnessEngineDeleteAndClear:
    @pytest.mark.asyncio
    async def test_delete_run_terminal_and_missing(self, tmp_path: Path) -> None:
        events: list[Any] = []
        store, engine = _make_engine(tmp_path, events)
        try:
            store.create_run(goal="done run", run_id="r-term", status="succeeded")
            engine._artifacts_by_run["r-term"] = {"note": "x"}
            engine.output_hub.append_sync("r-term", "cmd-1", "stdout", "hello\n")

            res = await engine.delete_run("r-term")
            assert res == {"ok": True, "run_id": "r-term", "deleted": True}
            assert store.get_run("r-term") is None
            assert "r-term" not in engine._artifacts_by_run
            assert engine.output_hub.get_text("r-term", "cmd-1") == ""

            deleted_events = [e for e in events if isinstance(e, HarnessRunDeletedEvent)]
            assert len(deleted_events) == 1
            assert deleted_events[0].data.run_id == "r-term"

            missing = await engine.delete_run("r-missing")
            assert missing == {"ok": True, "run_id": "r-missing", "deleted": False}
            assert len([e for e in events if isinstance(e, HarnessRunDeletedEvent)]) == 1
        finally:
            await engine.close()

    @pytest.mark.asyncio
    async def test_delete_active_run_cancels_first_and_emits_deleted(self, tmp_path: Path) -> None:
        events: list[Any] = []
        store, engine = _make_engine(tmp_path, events)
        started = asyncio.Event()
        cancelled_flag = asyncio.Event()

        async def _blocking_run() -> None:
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled_flag.set()
                raise

        try:
            store.create_run(goal="active run", run_id="r-active", status="running")
            task = asyncio.create_task(_blocking_run())
            await started.wait()
            engine._runs["r-active"] = _ActiveRun(
                run_id="r-active",
                goal="active run",
                max_steps=10,
                interaction_mode=engine.policy_engine.default_interaction_mode,
                permission_mode=engine.policy_engine.default_permission_mode,
                model_route="auto",
                workspace_root=None,
                task=task,
            )

            res = await engine.delete_run("r-active")
            assert res == {"ok": True, "run_id": "r-active", "deleted": True}
            assert cancelled_flag.is_set()
            assert task.done()
            assert "r-active" not in engine._runs
            assert store.get_run("r-active") is None
            deleted_events = [e for e in events if isinstance(e, HarnessRunDeletedEvent)]
            assert [e.data.run_id for e in deleted_events] == ["r-active"]
        finally:
            await engine.close()

    @pytest.mark.asyncio
    async def test_clear_runs_emits_deleted_for_each_removed_run(self, tmp_path: Path) -> None:
        events: list[Any] = []
        store, engine = _make_engine(tmp_path, events)
        try:
            store.create_run(goal="s1", run_id="r-s1", status="succeeded")
            store.create_run(goal="f1", run_id="r-f1", status="failed")
            store.create_run(goal="active", run_id="r-act", status="running")
            engine._runs["r-act"] = _ActiveRun(
                run_id="r-act",
                goal="active",
                max_steps=5,
                interaction_mode=engine.policy_engine.default_interaction_mode,
                permission_mode=engine.policy_engine.default_permission_mode,
                model_route="auto",
                workspace_root=None,
            )

            res_term = await engine.clear_runs(include_active=False)
            assert res_term["ok"] is True
            assert res_term["deleted_count"] == 2
            assert set(res_term["deleted_ids"]) == {"r-s1", "r-f1"}
            assert "r-act" in engine._runs

            deleted_after_term = [
                e.data.run_id for e in events if isinstance(e, HarnessRunDeletedEvent)
            ]
            assert set(deleted_after_term) == {"r-s1", "r-f1"}

            events.clear()
            res_all = await engine.clear_runs(include_active=True)
            assert res_all == {"ok": True, "deleted_ids": ["r-act"], "deleted_count": 1}
            assert "r-act" not in engine._runs
            assert store.list_runs()[0] == []
            assert [e.data.run_id for e in events if isinstance(e, HarnessRunDeletedEvent)] == [
                "r-act"
            ]
        finally:
            await engine.close()


class TestHarnessRunDeleteRpcAndProtocol:
    @pytest.mark.asyncio
    async def test_protocol_roundtrip_and_rpc_dispatch(self, tmp_path: Path) -> None:
        assert "harness.run_delete" in HARNESS_METHODS
        assert "harness.runs_clear" in HARNESS_METHODS
        assert METHOD_RESULTS["harness.run_delete"] is HarnessRunDeleteResult
        assert METHOD_RESULTS["harness.runs_clear"] is HarnessRunsClearResult

        del_req = parse_frame(
            HarnessRunDeleteRequest(params={"run_id": "r-rpc-1"}).model_dump_json()
        )
        clear_req = parse_frame(
            HarnessRunsClearRequest(params={"include_active": False}).model_dump_json()
        )
        ev = parse_frame(HarnessRunDeletedEvent(data={"run_id": "r-rpc-1"}).model_dump_json())
        assert isinstance(ev, HarnessRunDeletedEvent)
        assert ev.data.run_id == "r-rpc-1"

        events: list[Any] = []
        store, engine = _make_engine(tmp_path, events)
        daemon = _FakeDaemon(engine)
        conn = _FakeConn()
        try:
            store.create_run(goal="one", run_id="r-rpc-1", status="succeeded")
            store.create_run(goal="two", run_id="r-rpc-2", status="failed")
            store.create_run(goal="three", run_id="r-rpc-3", status="running")

            assert await dispatch_harness_request(daemon, conn, del_req) is True
            assert await dispatch_harness_request(daemon, conn, clear_req) is True

            assert daemon.responses[0][0] == "harness.run_delete"
            assert isinstance(daemon.responses[0][1], HarnessRunDeleteResult)
            assert daemon.responses[0][1].deleted is True
            assert daemon.responses[0][1].run_id == "r-rpc-1"

            assert daemon.responses[1][0] == "harness.runs_clear"
            assert isinstance(daemon.responses[1][1], HarnessRunsClearResult)
            assert daemon.responses[1][1].deleted_ids == ["r-rpc-2"]
            assert daemon.responses[1][1].deleted_count == 1

            assert [entry[0] for entry in daemon.audit_entries] == [
                "harness_run_delete",
                "harness_runs_clear",
            ]
        finally:
            await engine.close()
