"""Tests for HarnessEventStore (SQLite WAL), CommandOutputHub, and event coalescers."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

from clea.core.protocol import (
    HarnessApprovalRequestedData,
    HarnessApprovalRequestedEvent,
    HarnessItemUpdatedData,
    HarnessItemUpdatedEvent,
    HarnessRunUpdatedData,
    HarnessRunUpdatedEvent,
    HarnessTimelineItem,
)
from clea.harness.coalescer import DeltaCoalescer, LiveEventQueueCoalescer
from clea.harness.output_hub import (
    MAX_BUFFER_BYTES,
    MAX_BUFFER_LINES,
    PERSISTED_TAIL_BYTES,
    CommandOutputHub,
    extract_line_aligned_tail,
)
from clea.harness.store import HarnessEventStore


class TestHarnessEventStore:
    def test_wal_mode_and_checkpoint_close(self, tmp_path: Path) -> None:
        db_path = tmp_path / "harness.db"
        store = HarnessEventStore(db_path)
        run = store.create_run(goal="Check WAL mode")
        assert run["status"] == "running"

        with sqlite3.connect(str(db_path)) as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(mode).lower() == "wal"

        store.close()
        assert db_path.exists()

        # Reopen cleanly and verify persisted run survives close + checkpoint
        reopened = HarnessEventStore(db_path)
        try:
            loaded = reopened.get_run(run["run_id"])
            assert loaded is not None
            assert loaded["goal"] == "Check WAL mode"
        finally:
            reopened.close()

    def test_secret_redaction_on_persist(self, tmp_path: Path) -> None:
        store = HarnessEventStore(tmp_path / "harness.db")
        try:
            run = store.create_run(goal="Use api_key=supersecretvalue123")
            assert "supersecretvalue123" not in run["goal"]
            assert "[REDACTED]" in run["goal"]

            ev = store.append_event(
                run["run_id"],
                "item_updated",
                {
                    "item_id": "item-1",
                    "kind": "tool_call",
                    "text": "Authorization: Bearer abcdef1234567890",
                    "arguments": {"api_key": "sk-1234567890123456789012345"},
                },
                item_id="item-1",
            )
            serialized = json.dumps(ev["payload"])
            assert "abcdef1234567890" not in serialized
            assert "sk-1234567890123456789012345" not in serialized
            assert "[REDACTED]" in serialized
        finally:
            store.close()

    def test_after_sequence_replay_and_monotonic_global_seq(self, tmp_path: Path) -> None:
        store = HarnessEventStore(tmp_path / "harness.db")
        try:
            r1 = store.create_run(goal="First run")
            r2 = store.create_run(goal="Second run")

            e1 = store.append_event(r1["run_id"], "item_updated", {"n": 1}, item_id="i1")
            e2 = store.append_event(r1["run_id"], "item_updated", {"n": 2}, item_id="i2")
            e3 = store.append_event(r1["run_id"], "item_updated", {"n": 3}, item_id="i3")
            e4 = store.append_event(r2["run_id"], "item_updated", {"n": 4}, item_id="i1")

            assert (e1["seq"], e2["seq"], e3["seq"]) == (1, 2, 3)
            assert e4["seq"] == 1

            replay = store.get_events_after(r1["run_id"], after_sequence=1, limit=10)
            assert [e["seq"] for e in replay] == [2, 3]
            assert [e["payload"]["n"] for e in replay] == [2, 3]

            replay_empty = store.get_events_after(r1["run_id"], after_sequence=3, limit=10)
            assert replay_empty == []

            runs, global_seq = store.list_runs(limit=10)
            assert len(runs) == 2
            assert global_seq >= 6

            jsonl = store.export_trajectory_jsonl(r1["run_id"])
            lines = [json.loads(line) for line in jsonl.strip().splitlines()]
            assert [line["seq"] for line in lines] == [1, 2, 3]
        finally:
            store.close()

    def test_before_seq_item_pagination_preserves_first_seq_without_dupes(
        self, tmp_path: Path
    ) -> None:
        store = HarnessEventStore(tmp_path / "harness.db")
        try:
            run = store.create_run(goal="Paginate items")
            rid = run["run_id"]
            for idx in range(1, 7):
                store.append_event(
                    rid,
                    "item_updated",
                    {"item_id": f"i{idx}", "kind": "tool_call", "title": f"step-{idx}"},
                    item_id=f"i{idx}",
                )
            # Update item i2 at seq=7 — must NOT duplicate i2 or reorder it to the end.
            store.append_event(
                rid,
                "item_updated",
                {"item_id": "i2", "kind": "tool_call", "title": "step-2-updated"},
                item_id="i2",
            )

            win = store.get_items_window(rid, limit=3)
            assert win is not None
            items, snapshot_seq, has_older = win
            assert snapshot_seq == 7
            assert has_older is True
            assert [i["item_id"] for i in items] == ["i4", "i5", "i6"]

            # Page older items before i4 (seq 4)
            page1 = store.get_items_before(rid, before_seq=4, limit=2)
            assert page1 is not None
            p1_items, p1_has_older = page1
            assert p1_has_older is True
            assert [i["item_id"] for i in p1_items] == ["i2", "i3"]
            assert p1_items[0]["title"] == "step-2-updated"
            assert p1_items[0]["seq"] == 7

            # Oldest page
            page2 = store.get_items_before(rid, before_seq=2, limit=2)
            assert page2 is not None
            p2_items, p2_has_older = page2
            assert p2_has_older is False
            assert [i["item_id"] for i in p2_items] == ["i1"]
        finally:
            store.close()

    def test_reconcile_orphaned_running(self, tmp_path: Path) -> None:
        store = HarnessEventStore(tmp_path / "harness.db")
        try:
            r_run = store.create_run(goal="Orphaned running", status="running")
            r_wait = store.create_run(goal="Orphaned approval", status="awaiting_approval")
            r_plan = store.create_run(goal="Paused plan", status="awaiting_plan")
            r_done = store.create_run(goal="Finished", status="succeeded")

            reconciled = store.reconcile_orphaned_running(reason="Daemon restarted")
            assert set(reconciled) == {r_run["run_id"], r_wait["run_id"]}

            for rid in (r_run["run_id"], r_wait["run_id"]):
                row = store.get_run(rid)
                assert row is not None
                assert row["status"] == "failed"
                assert row["goal_verified"] is False
                assert row["error"] == "Daemon restarted"
                assert row["finished_at"] is not None
                events = store.get_events_after(rid, after_sequence=0)
                assert len(events) == 1
                assert events[0]["event_type"] == "run_updated"
                assert events[0]["payload"]["reconciled"] is True

            assert store.get_run(r_plan["run_id"])["status"] == "awaiting_plan"
            assert store.get_run(r_done["run_id"])["status"] == "succeeded"
        finally:
            store.close()


class TestCommandOutputHub:
    def test_ring_buffer_evicts_by_bytes_and_lines(self) -> None:
        hub = CommandOutputHub()
        # Exceed MAX_BUFFER_LINES (2,048)
        for i in range(MAX_BUFFER_LINES + 100):
            hub.append_sync("r1", "cmd1", "stdout", f"line-{i}\n")
        stats = hub.get_stats("r1", "cmd1")
        assert stats["truncated"] is True
        assert stats["lines"] <= MAX_BUFFER_LINES
        text = hub.get_text("r1", "cmd1")
        assert "line-0\n" not in text
        assert f"line-{MAX_BUFFER_LINES + 99}\n" in text

        # Exceed MAX_BUFFER_BYTES (256 KiB)
        big_line = ("x" * 1023) + "\n"
        chunks = (MAX_BUFFER_BYTES // 1024) + 32
        for _ in range(chunks):
            hub.append_sync("r1", "cmd2", "stdout", big_line)
        b_stats = hub.get_stats("r1", "cmd2")
        assert b_stats["truncated"] is True
        assert b_stats["bytes"] <= MAX_BUFFER_BYTES

    def test_persisted_tail_is_64k_line_aligned_and_utf8_safe(self) -> None:
        lines = [f"{i:05d} é {'a' * 90}\n" for i in range(1200)]
        full = "".join(lines)
        assert len(full.encode("utf-8")) > PERSISTED_TAIL_BYTES

        tail, truncated = extract_line_aligned_tail(full, max_bytes=PERSISTED_TAIL_BYTES)
        assert truncated is True
        assert len(tail.encode("utf-8")) <= PERSISTED_TAIL_BYTES
        # First line in tail must start cleanly with a 5-digit index (no mid-line chop)
        first_line = tail.splitlines()[0]
        assert first_line[:5].isdigit()
        assert "\ufffd" not in tail
        assert tail.endswith(lines[-1])

    def test_secret_redaction_and_async_callback(self) -> None:
        seen: list[dict[str, Any]] = []

        async def _on_chunk(payload: dict[str, Any]) -> None:
            seen.append(payload)

        async def _run() -> None:
            hub = CommandOutputHub(on_chunk=_on_chunk)
            await hub.append("r1", "cmd", "stderr", "token=supersecret99999\n")
            assert len(seen) == 1
            assert "supersecret99999" not in seen[0]["chunk"]
            assert "[REDACTED]" in seen[0]["chunk"]

            tail, truncated = hub.finalize_tail("r1", "cmd", clear=True)
            assert truncated is False
            assert "supersecret99999" not in tail
            assert hub.get_text("r1", "cmd") == ""

        asyncio.run(_run())


class TestCoalescers:
    def test_delta_coalescer_batches_within_50ms_and_flushes_immediately(self) -> None:
        emitted: list[tuple[str, str, str, str]] = []

        async def _on_flush(run_id: str, item_id: str, field: str, delta: str) -> None:
            emitted.append((run_id, item_id, field, delta))

        async def _run() -> None:
            c = DeltaCoalescer(_on_flush, flush_interval_s=0.05)
            c.push("r1", "i1", "text", "hel")
            c.push("r1", "i1", "text", "lo ")
            c.push("r1", "i1", "text", "world")
            c.push("r1", "i2", "reasoning", "think")
            # Not flushed yet before timer
            assert emitted == []
            assert c.pending_count == 2

            # Wait past 50 ms window
            await asyncio.sleep(0.09)
            assert ("r1", "i1", "text", "hello world") in emitted
            assert ("r1", "i2", "reasoning", "think") in emitted
            assert c.pending_count == 0

            # Immediate terminal flush bypasses the 50 ms timer
            c.push("r1", "i3", "text", "done!")
            c.push("r1", "i4", "text", "other")
            flushed = await c.flush_item("r1", "i3")
            assert flushed == 1
            assert ("r1", "i3", "text", "done!") in emitted
            assert c.pending_count == 1

            await c.close()
            assert ("r1", "i4", "text", "other") in emitted
            assert c.pending_count == 0

        asyncio.run(_run())

    def test_live_event_queue_coalescer_collapses_stale_item_updated_monotonically(self) -> None:
        q = LiveEventQueueCoalescer()

        def _item_ev(run_id: str, item_id: str, seq: int, text: str) -> HarnessItemUpdatedEvent:
            return HarnessItemUpdatedEvent(
                data=HarnessItemUpdatedData(
                    run_id=run_id,
                    seq=seq,
                    item=HarnessTimelineItem(
                        item_id=item_id,
                        kind="tool_call",
                        seq=seq,
                        text=text,
                    ),
                )
            )

        run_ev = HarnessRunUpdatedEvent(
            data=HarnessRunUpdatedData(run_id="r1", seq=0, status="running")
        )
        app_ev = HarnessApprovalRequestedEvent(
            data=HarnessApprovalRequestedData(
                run_id="r1",
                seq=2,
                approval_id="a1",
                tool="manage_file",
            )
        )

        assert q.push(run_ev) is False
        assert q.push(_item_ev("r1", "item-A", 1, "v1")) is False
        assert q.push(app_ev) is False
        assert q.push(_item_ev("r1", "item-B", 2, "b1")) is False
        # Supersedes item-A(1) and moves latest item-A(3) after item-B(2)
        assert q.push(_item_ev("r1", "item-A", 3, "v3")) is True
        # Stale out-of-order item-A(2) rejected
        assert q.push(_item_ev("r1", "item-A", 2, "v2-stale")) is True
        # Different run with same item_id is NOT collapsed
        assert q.push(_item_ev("r2", "item-A", 1, "r2-v1")) is False

        drained = q.drain()
        assert q.collapsed_count == 2
        assert len(drained) == 5
        assert drained[0].event == "harness.run_updated"
        assert drained[1].event == "harness.approval_requested"
        assert drained[2].data.item.item_id == "item-B"
        assert drained[3].data.item.item_id == "item-A"
        assert drained[3].data.item.text == "v3"
        assert drained[3].data.seq == 3
        assert drained[4].data.run_id == "r2"


class TestReviewRegressionFixes:
    def test_sensitive_tool_inputs_redacted_in_store(self, tmp_path: Path) -> None:
        store = HarnessEventStore(tmp_path / "harness.db")
        try:
            run = store.create_run(goal="Type password")
            ev = store.append_event(
                run["run_id"],
                "item_updated",
                {
                    "item_id": "i1",
                    "kind": "uia_action",
                    "tool": "ui_act",
                    "arguments": {"action": "type", "ref": "e1", "text": "MySuperSecretPass!"},
                },
                item_id="i1",
            )
            assert ev["payload"]["arguments"]["text"] == "[REDACTED]"
            ev2 = store.append_event(
                run["run_id"],
                "item_updated",
                {
                    "item_id": "i2",
                    "kind": "browser_action",
                    "tool": "browser_act",
                    "arguments": {"action": "fill", "ref": "b2", "value": "hunter2"},
                },
                item_id="i2",
            )
            assert ev2["payload"]["arguments"]["value"] == "[REDACTED]"
            ev3 = store.append_event(
                run["run_id"],
                "item_updated",
                {
                    "item_id": "i3",
                    "kind": "tool_call",
                    "tool": "write_clipboard",
                    "arguments": {"text": "bank-pin-9999"},
                },
                item_id="i3",
            )
            assert ev3["payload"]["arguments"]["text"] == "[REDACTED]"
        finally:
            store.close()

    def test_next_before_seq_cursor_avoids_dupes_after_item_update(self, tmp_path: Path) -> None:
        store = HarnessEventStore(tmp_path / "harness.db")
        try:
            rid = store.create_run(goal="Cursor test")["run_id"]
            for idx in range(1, 7):
                store.append_event(
                    rid,
                    "item_updated",
                    {"item_id": f"i{idx}", "kind": "tool_call", "title": f"s{idx}"},
                    item_id=f"i{idx}",
                )
            # Update i4 at seq=7 so i4.seq (7) > i5.seq (5), while i4's first_seq is still 4.
            store.append_event(
                rid,
                "item_updated",
                {"item_id": "i4", "kind": "tool_call", "title": "s4-updated"},
                item_id="i4",
            )
            win = store.get_items_window_cursor(rid, limit=3)
            assert win is not None
            items, snapshot_seq, has_older, next_before_seq = win
            assert snapshot_seq == 7
            assert has_older is True
            assert [i["item_id"] for i in items] == ["i4", "i5", "i6"]
            assert items[0]["seq"] == 7
            assert next_before_seq == 4

            page = store.get_items_before_cursor(rid, before_seq=next_before_seq, limit=3)
            assert page is not None
            p_items, p_has_older, p_next = page
            assert [i["item_id"] for i in p_items] == ["i1", "i2", "i3"]
            assert p_has_older is False
            assert p_next is None
        finally:
            store.close()

    def test_output_hub_huge_single_line_redaction_cap_and_chunked_lines(self) -> None:
        # Single huge line ending in newline must keep a valid UTF-8 suffix instead of "".
        huge = ("x" * 70_000) + "\n"
        tail, truncated = extract_line_aligned_tail(huge, max_bytes=PERSISTED_TAIL_BYTES)
        assert truncated is True
        assert 0 < len(tail.encode("utf-8")) <= PERSISTED_TAIL_BYTES
        assert tail.endswith("x\n")

        # Redaction expansion must never push finalize_tail above max_bytes.
        hub = CommandOutputHub()
        secret_line = ("a" * 50) + " password=z\n"
        hub.append_sync("r1", "cmd", "stdout", secret_line)
        bounded, _ = hub.finalize_tail("r1", "cmd", max_bytes=40, clear=True)
        assert len(bounded.encode("utf-8")) <= 40

        # Many tiny non-newline chunks of the same single line must NOT evict at MAX_BUFFER_LINES.
        hub2 = CommandOutputHub()
        for _ in range(MAX_BUFFER_LINES + 50):
            hub2.append_sync("r2", "cmd", "stdout", "a")
        stats = hub2.get_stats("r2", "cmd")
        assert stats["lines"] == 1
        assert stats["truncated"] is False

        # Chunk ending in '\n' after a non-newline chunk closes the current line.
        hub3 = CommandOutputHub()
        hub3.append_sync("r3", "cmd", "stdout", "hello")
        hub3.append_sync("r3", "cmd", "stdout", "\n")
        assert hub3.get_stats("r3", "cmd")["lines"] == 1
        hub3.append_sync("r3", "cmd", "stdout", "world")
        hub3.append_sync("r3", "cmd", "stdout", "\n")
        assert hub3.get_stats("r3", "cmd")["lines"] == 2
        hub3.append_sync("r3", "cmd", "stdout", "c")
        hub3.append_sync("r3", "cmd", "stdout", "d\ne\n")
        assert hub3.get_stats("r3", "cmd")["lines"] == 4

    def test_delta_coalescer_post_close_and_reschedule_during_flush(self) -> None:
        emitted: list[tuple[str, str, str, str]] = []
        started_flush = asyncio.Event()
        allow_finish = asyncio.Event()

        async def _slow_flush(run_id: str, item_id: str, field: str, delta: str) -> None:
            emitted.append((run_id, item_id, field, delta))
            if delta == "first":
                started_flush.set()
                await allow_finish.wait()

        async def _run() -> None:
            c = DeltaCoalescer(_slow_flush, flush_interval_s=0.02)
            c.push("r1", "i1", "text", "first")
            await asyncio.wait_for(started_flush.wait(), timeout=1.0)
            # Push while _timer_flush is suspended inside _slow_flush.
            c.push("r1", "i1", "text", "second")
            allow_finish.set()
            await asyncio.sleep(0.08)
            assert ("r1", "i1", "text", "first") in emitted
            assert ("r1", "i1", "text", "second") in emitted
            await c.close()
            # Push after close is ignored cleanly.
            c.push("r1", "i1", "text", "after-close")
            assert c.pending_count == 0

        asyncio.run(_run())
