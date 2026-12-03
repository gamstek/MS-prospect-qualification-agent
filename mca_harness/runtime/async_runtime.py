"""Async runtime bridge and host cancellation token.

The research loop is intentionally synchronous (deterministic ledger writes),
but network/LLM calls must not become an invisible blocking hole.  This module
provides:

* ``CancellationToken`` — thread-safe host cancellation shared by CLI/runner/model;
* ``RunCancelled`` — a typed cancellation exception, distinct from tool errors;
* ``AsyncRuntime`` — a single background asyncio event loop; synchronous callers
  submit coroutines and can poll/cancel them while waiting.

The bridge is deliberately narrow: only the model/HTTP transport layer uses it
now.  Tool connectors remain sync and must advertise ``cancellable=false`` until
they are migrated (see ``BaseConnector`` capability flags).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from typing import Any, Coroutine


class ModelBudgetExceeded(RuntimeError):
    """Raised before a model HTTP call when the per-opportunity budget is spent."""

    def __init__(self, limit: int, used: int) -> None:
        super().__init__(f"model call budget exceeded: {used}/{limit}")
        self.limit = int(limit)
        self.used = int(used)


class RunCancelled(RuntimeError):
    """Raised when the host cancels a run/opportunity."""

    def __init__(self, reason: str = "cancelled by host") -> None:
        super().__init__(reason)
        self.reason = reason


class CancellationToken:
    """Thread-safe cancellation flag shared by CLI, runner and planner."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._reason = ""
        self._lock = threading.Lock()

    def cancel(self, reason: str = "cancelled by host") -> None:
        with self._lock:
            if not self._event.is_set():
                self._reason = str(reason or "cancelled by host")
            self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        return self._reason or "cancelled by host"

    def check(self) -> None:
        if self._event.is_set():
            raise RunCancelled(self.reason)

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(timeout)


class AsyncRuntime:
    """One background event loop; sync callers get a Future and can cancel it."""

    def __init__(self, name: str = "mca-async") -> None:
        self.name = name
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._lock = threading.RLock()

    # -- lifecycle -------------------------------------------------------- #
    def start(self) -> "AsyncRuntime":
        with self._lock:
            if self._thread is not None:
                return self
            self._thread = threading.Thread(target=self._run_loop, name=self.name,
                                            daemon=True)
            self._thread.start()
        if not self._ready.wait(5.0):
            raise RuntimeError("AsyncRuntime 启动超时")
        return self

    def _run_loop(self) -> None:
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
            finally:
                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.close()

    def close(self, *, timeout: float = 3.0) -> None:
        with self._lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(timeout=timeout)

    def __enter__(self) -> "AsyncRuntime":
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    @property
    def started(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # -- submit / run ----------------------------------------------------- #
    def submit(self, coro: Coroutine[Any, Any, Any], *, timeout: float | None = None,
               token: CancellationToken | None = None,
               ) -> concurrent.futures.Future:
        self.start()
        assert self._loop is not None
        self._loop  # local reference kept for readability

        async def guarded():
            if token is not None:
                token.check()
            task = asyncio.current_task()
            watcher = None
            if token is not None:
                async def _watch() -> None:
                    while not task.done():
                        if token.cancelled:
                            task.cancel()
                            return
                        await asyncio.sleep(0.05)

                watcher = asyncio.create_task(_watch())
            try:
                if timeout is not None:
                    return await asyncio.wait_for(coro, timeout=timeout)
                return await coro
            finally:
                if watcher is not None:
                    watcher.cancel()

        return asyncio.run_coroutine_threadsafe(guarded(), self._loop)

    def run(self, coro: Coroutine[Any, Any, Any], *, timeout: float | None = None,
            token: CancellationToken | None = None) -> Any:
        """Run a coroutine and wait in bounded slices so cancellation is visible."""
        future = self.submit(coro, timeout=timeout, token=token)
        started = time.monotonic()
        try:
            while True:
                if token is not None and token.cancelled:
                    future.cancel()
                    raise RunCancelled(token.reason)
                remaining = None
                if timeout is not None:
                    remaining = timeout - (time.monotonic() - started)
                    if remaining <= 0:
                        future.cancel()
                        raise TimeoutError(f"async call exceeded {timeout:.1f}s")
                try:
                    return future.result(timeout=min(0.2, remaining) if remaining else 0.2)
                except concurrent.futures.TimeoutError:
                    if token is not None and token.cancelled:
                        future.cancel()
                        raise RunCancelled(token.reason)
                    if timeout is not None and (time.monotonic() - started) >= timeout:
                        future.cancel()
                        raise TimeoutError(f"async call exceeded {timeout:.1f}s")
                    continue
                except concurrent.futures.CancelledError:
                    if token is not None and token.cancelled:
                        raise RunCancelled(token.reason)
                    raise
        except KeyboardInterrupt:
            if token is not None:
                token.cancel("KeyboardInterrupt")
            future.cancel()
            raise


__all__ = ["AsyncRuntime", "CancellationToken", "ModelBudgetExceeded", "RunCancelled"]
