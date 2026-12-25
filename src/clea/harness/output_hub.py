"""Ephemeral in-memory command output ring buffer with bounded line-aligned persisted tails."""

from __future__ import annotations

import inspect
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from clea.tools.registry import _sanitize_audit_string

OutputStream = Literal["stdout", "stderr"]

MAX_BUFFER_BYTES = 256 * 1024  # 256 KiB per command item
MAX_BUFFER_LINES = 2_048  # 2,048 lines per command item
PERSISTED_TAIL_BYTES = 64 * 1024  # 64 KiB line-aligned persisted tail

ChunkCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


def _truncate_utf8_tail_bytes(data: bytes, max_bytes: int) -> bytes:
    if len(data) <= max_bytes:
        return data
    return data[-max_bytes:]


def _decode_safe_tail(data: bytes) -> str:
    """Decode a byte suffix without producing leading UTF-8 replacement characters."""
    for start in range(min(4, len(data))):
        try:
            return data[start:].decode("utf-8")
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="ignore")


def extract_line_aligned_tail(
    text: str, *, max_bytes: int = PERSISTED_TAIL_BYTES
) -> tuple[str, bool]:
    """Return ``(tail_text, truncated)`` bounded to *max_bytes* and starting on a line boundary."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return (text, False)
    if max_bytes <= 0:
        return ("", True)
    sliced = _truncate_utf8_tail_bytes(raw, max_bytes)
    decoded = _decode_safe_tail(sliced)
    nl_idx = decoded.find("\n")
    if nl_idx != -1 and nl_idx + 1 < len(decoded):
        decoded = decoded[nl_idx + 1 :]
    # When a single huge line ends right at '\n' (nl_idx + 1 == len(decoded)),
    # keep the valid UTF-8 suffix instead of silently discarding the entire line.
    # Guarantee final encoded byte length never exceeds max_bytes.
    final_raw = decoded.encode("utf-8")
    if len(final_raw) > max_bytes:
        decoded = _decode_safe_tail(_truncate_utf8_tail_bytes(final_raw, max_bytes))
    return (decoded, True)


@dataclass
class _OutputEntry:
    stream: OutputStream
    text: str
    byte_len: int
    line_count: int


@dataclass
class _CommandBuffer:
    entries: deque[_OutputEntry] = field(default_factory=deque)
    total_bytes: int = 0
    total_lines: int = 0
    truncated: bool = False
    last_ended_with_newline: bool = True


class CommandOutputHub:
    """In-memory ring buffer keeping high-volume stdout/stderr out of ``harness.db`` WAL."""

    def __init__(
        self,
        *,
        max_buffer_bytes: int = MAX_BUFFER_BYTES,
        max_buffer_lines: int = MAX_BUFFER_LINES,
        persisted_tail_bytes: int = PERSISTED_TAIL_BYTES,
        on_chunk: ChunkCallback | None = None,
    ) -> None:
        self.max_buffer_bytes = max(1, int(max_buffer_bytes))
        self.max_buffer_lines = max(1, int(max_buffer_lines))
        self.persisted_tail_bytes = max(1, int(persisted_tail_bytes))
        self._on_chunk = on_chunk
        self._lock = threading.RLock()
        self._buffers: dict[tuple[str, str], _CommandBuffer] = {}

    def _evict_locked(self, buf: _CommandBuffer) -> None:
        while buf.entries and (
            buf.total_bytes > self.max_buffer_bytes or buf.total_lines > self.max_buffer_lines
        ):
            oldest = buf.entries.popleft()
            buf.total_bytes -= oldest.byte_len
            buf.total_lines -= oldest.line_count
            buf.truncated = True

    def _clip_single_entry(self, text: str) -> tuple[str, bool]:
        """Clip an individual chunk that by itself exceeds buffer byte/line limits."""
        clipped = False
        encoded = text.encode("utf-8")
        if len(encoded) > self.max_buffer_bytes:
            sliced = _truncate_utf8_tail_bytes(encoded, self.max_buffer_bytes)
            text = _decode_safe_tail(sliced)
            nl_idx = text.find("\n")
            if nl_idx != -1 and nl_idx + 1 < len(text):
                text = text[nl_idx + 1 :]
            clipped = True
        lines = text.splitlines(keepends=True)
        if len(lines) > self.max_buffer_lines:
            text = "".join(lines[-self.max_buffer_lines :])
            clipped = True
        return (text, clipped)

    def append_sync(
        self,
        run_id: str,
        item_id: str,
        stream: OutputStream,
        chunk: str,
    ) -> dict[str, Any]:
        """Redact and append *chunk* synchronously into the in-memory ring buffer."""
        safe_chunk = _sanitize_audit_string(chunk or "")
        key = (run_id, item_id)
        with self._lock:
            buf = self._buffers.get(key)
            if buf is None:
                buf = _CommandBuffer()
                self._buffers[key] = buf
            if safe_chunk:
                clipped_text, was_clipped = self._clip_single_entry(safe_chunk)
                if was_clipped:
                    buf.truncated = True
                entry_bytes = len(clipped_text.encode("utf-8"))
                newline_count = clipped_text.count("\n")
                if buf.last_ended_with_newline:
                    entry_lines = (
                        newline_count if clipped_text.endswith("\n") else newline_count + 1
                    )
                else:
                    entry_lines = (
                        max(0, newline_count - 1) if clipped_text.endswith("\n") else newline_count
                    )
                buf.last_ended_with_newline = clipped_text.endswith("\n")
                buf.entries.append(
                    _OutputEntry(
                        stream=stream,
                        text=clipped_text,
                        byte_len=entry_bytes,
                        line_count=entry_lines,
                    )
                )
                buf.total_bytes += entry_bytes
                buf.total_lines += entry_lines
                self._evict_locked(buf)
                emitted_chunk = clipped_text
            else:
                emitted_chunk = ""
            return {
                "run_id": run_id,
                "item_id": item_id,
                "stream": stream,
                "chunk": emitted_chunk,
                "truncated": buf.truncated,
            }

    async def append(
        self,
        run_id: str,
        item_id: str,
        stream: OutputStream,
        chunk: str,
    ) -> dict[str, Any]:
        """Append *chunk* to the ring buffer and notify ``on_chunk`` for live WS streaming."""
        event_data = self.append_sync(run_id, item_id, stream, chunk)
        if self._on_chunk is not None:
            res = self._on_chunk(event_data)
            if inspect.isawaitable(res):
                await res
        return event_data

    def get_text(self, run_id: str, item_id: str) -> str:
        """Return the currently buffered output text for ``(run_id, item_id)``."""
        with self._lock:
            buf = self._buffers.get((run_id, item_id))
            if buf is None:
                return ""
            return "".join(e.text for e in buf.entries)

    def get_stats(self, run_id: str, item_id: str) -> dict[str, Any]:
        """Return byte, line, and truncation statistics for a buffered command."""
        with self._lock:
            buf = self._buffers.get((run_id, item_id))
            if buf is None:
                return {"bytes": 0, "lines": 0, "truncated": False}
            return {
                "bytes": buf.total_bytes,
                "lines": buf.total_lines,
                "truncated": buf.truncated,
            }

    def finalize_tail(
        self,
        run_id: str,
        item_id: str,
        *,
        max_bytes: int | None = None,
        clear: bool = False,
    ) -> tuple[str, bool]:
        """Return a redacted, line-aligned tail (<= 64 KiB by default) for persistence."""
        cap = self.persisted_tail_bytes if max_bytes is None else max(0, int(max_bytes))
        with self._lock:
            buf = (
                self._buffers.pop((run_id, item_id), None)
                if clear
                else self._buffers.get((run_id, item_id))
            )
            if buf is None:
                return ("", False)
            full_text = "".join(e.text for e in buf.entries)
            prior_truncated = buf.truncated
        safe_full = _sanitize_audit_string(full_text)
        tail_text, tail_truncated = extract_line_aligned_tail(safe_full, max_bytes=cap)
        return (tail_text, prior_truncated or tail_truncated)

    def clear_run(self, run_id: str) -> None:
        """Drop all in-memory command buffers belonging to *run_id*."""
        with self._lock:
            keys = [k for k in self._buffers if k[0] == run_id]
            for k in keys:
                self._buffers.pop(k, None)

    def clear_all(self) -> None:
        """Drop all in-memory command buffers."""
        with self._lock:
            self._buffers.clear()
