"""Persistent background asyncio event-loop worker for WinRT async operations.

Eliminates the 15-50 ms per-call overhead of spawning a fresh ``threading.Thread``
and creating/destroying a Windows ``ProactorEventLoop`` via ``asyncio.run()`` on
every WinRT call (GSMTC media verification, WinRT OCR, AppUriHandlers lookup).

Callers pass a zero-argument factory so WinRT objects and ``IAsyncOperation``
handles are created and awaited strictly on the same persistent worker thread.
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextlib
import inspect
import logging
import threading
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)


class _WinRTLoopWorker:
    """Single lazily-started daemon thread running a persistent asyncio event loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            finally:
                with contextlib.suppress(Exception):
                    loop.close()

    def _ensure_started(self) -> asyncio.AbstractEventLoop:
        loop = self._loop
        thread = self._thread
        if loop is not None and not loop.is_closed() and thread is not None and thread.is_alive():
            return loop

        with self._lock:
            loop = self._loop
            thread = self._thread
            if (
                loop is not None
                and not loop.is_closed()
                and thread is not None
                and thread.is_alive()
            ):
                return loop

            self._ready.clear()
            self._loop = None
            thread = threading.Thread(
                target=self._thread_main,
                name="clea-winrt-loop",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            self._ready.wait(timeout=2.0)
            if self._loop is None or self._loop.is_closed():
                raise RuntimeError("Failed to start persistent WinRT asyncio worker loop.")
            return self._loop

    def run[T](
        self,
        op_factory: Callable[[], Awaitable[T] | T],
        *,
        timeout_s: float,
    ) -> T:
        """Invoke *op_factory* on the persistent worker loop and await its result."""
        if self._thread is not None and threading.current_thread() is self._thread:
            raise RuntimeError(
                "run_on_winrt_loop() cannot be called recursively from the WinRT worker thread."
            )
        bounded_timeout = max(0.05, float(timeout_s))
        loop = self._ensure_started()

        async def _runner() -> Any:
            val = op_factory()
            if inspect.isawaitable(val):
                return await asyncio.wait_for(val, timeout=bounded_timeout)
            return val

        fut: concurrent.futures.Future[Any] = asyncio.run_coroutine_threadsafe(_runner(), loop)
        try:
            return fut.result(timeout=bounded_timeout + 0.25)
        except concurrent.futures.TimeoutError as exc:
            fut.cancel()
            raise TimeoutError(
                f"WinRT async operation timed out after {bounded_timeout:.2f}s"
            ) from exc

    def shutdown(self, *, join_timeout_s: float = 1.0) -> None:
        """Stop the persistent worker loop cleanly."""
        with self._lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None

        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=join_timeout_s)


_DEFAULT_WORKER = _WinRTLoopWorker()
atexit.register(_DEFAULT_WORKER.shutdown)


def run_on_winrt_loop[T](
    op_factory: Callable[[], Awaitable[T] | T],
    *,
    timeout_s: float = 3.0,
) -> T:
    """Execute *op_factory* (creating & awaiting WinRT async ops) on the persistent WinRT loop."""
    return _DEFAULT_WORKER.run(op_factory, timeout_s=timeout_s)


def shutdown_winrt_loop() -> None:
    """Explicitly shut down the persistent WinRT asyncio worker loop."""
    _DEFAULT_WORKER.shutdown()


__all__ = ["run_on_winrt_loop", "shutdown_winrt_loop"]
