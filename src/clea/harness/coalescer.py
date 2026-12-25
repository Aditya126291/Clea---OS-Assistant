"""Server-side delta batching and live event queue coalescing for Harness streaming."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

DEFAULT_DELTA_FLUSH_INTERVAL_S = 0.05  # 50 ms

DeltaFlushCallback = Callable[[str, str, str, str], Awaitable[None] | None]


class DeltaCoalescer:
    """Buffers streaming ``harness.item_delta`` fragments with a 50 ms flush interval.

    Terminal operations (``flush_item``, ``flush_run``, ``flush_all``) drain immediately
    without waiting for the timer window to expire.
    """

    def __init__(
        self,
        on_flush: DeltaFlushCallback,
        *,
        flush_interval_s: float = DEFAULT_DELTA_FLUSH_INTERVAL_S,
    ) -> None:
        self._on_flush = on_flush
        self.flush_interval_s = max(0.0, float(flush_interval_s))
        self._buffers: dict[tuple[str, str, str], list[str]] = {}
        self._timer_task: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def pending_count(self) -> int:
        return len(self._buffers)

    def _schedule_timer(self) -> None:
        if self._closed:
            return
        if self._timer_task is not None and not self._timer_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._timer_task = loop.create_task(self._timer_flush(), name="harness-delta-coalescer")

    async def _timer_flush(self) -> None:
        try:
            await asyncio.sleep(self.flush_interval_s)
            await self.flush_all()
        except asyncio.CancelledError:
            return
        finally:
            self._timer_task = None
            if self._buffers and not self._closed:
                self._schedule_timer()

    def push(self, run_id: str, item_id: str, field: str, delta: str) -> None:
        """Buffer a text delta fragment for ``(run_id, item_id, field)``."""
        if not delta or self._closed:
            return
        key = (run_id, item_id, field)
        parts = self._buffers.get(key)
        if parts is None:
            self._buffers[key] = [delta]
        else:
            parts.append(delta)
        self._schedule_timer()

    async def _emit_one(self, run_id: str, item_id: str, field: str, combined: str) -> None:
        res = self._on_flush(run_id, item_id, field, combined)
        if inspect.isawaitable(res):
            await res

    async def flush_item(self, run_id: str, item_id: str) -> int:
        """Immediately flush all pending delta fields for ``(run_id, item_id)``."""
        matching = [k for k in self._buffers if k[0] == run_id and k[1] == item_id]
        if not matching:
            return 0
        drained: list[tuple[tuple[str, str, str], str]] = []
        for key in matching:
            parts = self._buffers.pop(key, None)
            if parts:
                drained.append((key, "".join(parts)))
        for (rid, iid, field), combined in drained:
            await self._emit_one(rid, iid, field, combined)
        return len(drained)

    async def flush_run(self, run_id: str) -> int:
        """Immediately flush all pending deltas belonging to *run_id*."""
        matching = [k for k in self._buffers if k[0] == run_id]
        if not matching:
            return 0
        drained: list[tuple[tuple[str, str, str], str]] = []
        for key in matching:
            parts = self._buffers.pop(key, None)
            if parts:
                drained.append((key, "".join(parts)))
        for (rid, iid, field), combined in drained:
            await self._emit_one(rid, iid, field, combined)
        return len(drained)

    async def flush_all(self) -> int:
        """Immediately flush all buffered deltas across every run/item."""
        if not self._buffers:
            return 0
        items = list(self._buffers.items())
        self._buffers.clear()
        for (rid, iid, field), parts in items:
            if parts:
                await self._emit_one(rid, iid, field, "".join(parts))
        return len(items)

    async def close(self) -> None:
        """Cancel any scheduled timer and flush remaining buffered deltas."""
        self._closed = True
        task = self._timer_task
        self._timer_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.flush_all()


def _extract_item_updated_key(frame: Any) -> tuple[str, str, int] | None:
    """Return ``(run_id, item_id, seq)`` if *frame* is a ``harness.item_updated`` event."""
    if isinstance(frame, dict):
        if frame.get("event") != "harness.item_updated":
            return None
        data = frame.get("data")
        if not isinstance(data, dict):
            return None
        run_id = data.get("run_id")
        item = data.get("item")
        seq = data.get("seq", 0)
        item_id = item.get("item_id") if isinstance(item, dict) else data.get("item_id")
        if isinstance(run_id, str) and isinstance(item_id, str):
            return (run_id, item_id, int(seq or 0))
        return None
    if getattr(frame, "event", None) != "harness.item_updated":
        return None
    data = getattr(frame, "data", None)
    if data is None:
        return None
    run_id = getattr(data, "run_id", None)
    item = getattr(data, "item", None)
    seq = getattr(data, "seq", 0)
    item_id = getattr(item, "item_id", None) if item is not None else None
    if isinstance(run_id, str) and isinstance(item_id, str):
        return (run_id, item_id, int(seq or 0))
    return None


class LiveEventQueueCoalescer:
    """Queue coalescer collapsing stale ``harness.item_updated`` frames per ``(run_id, item_id)``.

    Non-item frames (``run_updated``, approvals, errors, etc.) are never collapsed.
    When a newer ``harness.item_updated`` supersedes a queued entry for the same
    ``(run_id, item_id)``, the stale entry is removed and the newer entry is appended
    so emitted sequence numbers stay strictly monotonic.
    """

    def __init__(self) -> None:
        self._queue: deque[Any] = deque()
        self._latest_item_entries: dict[tuple[str, str], tuple[int, Any]] = {}
        self.collapsed_count: int = 0

    @property
    def pending_count(self) -> int:
        return len(self._queue)

    def push(self, frame: Any) -> bool:
        """Enqueue *frame*. Returns ``True`` if an older queued frame was collapsed."""
        meta = _extract_item_updated_key(frame)
        if meta is None:
            self._queue.append(frame)
            return False
        run_id, item_id, seq = meta
        key = (run_id, item_id)
        existing = self._latest_item_entries.get(key)
        if existing is not None:
            existing_seq, existing_frame = existing
            if seq < existing_seq:
                # Stale out-of-order frame arriving behind a newer queued snapshot.
                self.collapsed_count += 1
                return True
            self._queue = deque(f for f in self._queue if f is not existing_frame)
            self._latest_item_entries[key] = (seq, frame)
            self._queue.append(frame)
            self.collapsed_count += 1
            return True
        self._latest_item_entries[key] = (seq, frame)
        self._queue.append(frame)
        return False

    def pop_nowait(self) -> Any | None:
        """Pop the oldest queued frame, or return ``None`` if empty."""
        if not self._queue:
            return None
        frame = self._queue.popleft()
        meta = _extract_item_updated_key(frame)
        if meta is not None:
            key = (meta[0], meta[1])
            existing = self._latest_item_entries.get(key)
            if existing is not None and existing[1] is frame:
                self._latest_item_entries.pop(key, None)
        return frame

    def drain(self) -> list[Any]:
        """Drain and return all queued frames in monotonic emit order."""
        frames = list(self._queue)
        self._queue.clear()
        self._latest_item_entries.clear()
        return frames
