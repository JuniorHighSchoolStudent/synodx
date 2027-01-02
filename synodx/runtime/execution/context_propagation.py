"""Layer 1: ContextVar-propagating thread pool for deterministic replay isolation."""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any


def copy_context_callable(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Bind a callable to a fresh copy of the current ContextVars snapshot."""
    ctx = contextvars.copy_context()

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        return ctx.run(fn, *args, **kwargs)

    return _wrapped


class ContextPropagatingPool(ThreadPoolExecutor):
    """ThreadPoolExecutor subclass that copies active ContextVars per submitted task.

    Each submission captures its own independent ``contextvars.copy_context()``
    snapshot so concurrent worker threads never collide on a shared ``Context``
    instance and always observe active L1 replay seam bindings.
    """

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future:
        ctx = contextvars.copy_context()
        return super().submit(ctx.run, fn, *args, **kwargs)

    def map(self, fn: Callable[..., Any], *iterables: Iterable[Any], timeout=None, chunksize: int = 1):
        # Capture fresh context per item via submit rather than sharing one Context object.
        if timeout is not None:
            import time
            end_time = timeout + time.monotonic()
        else:
            end_time = None
        futures = [self.submit(fn, *args) for args in zip(*iterables)]

        def _result_iterator():
            try:
                futures.reverse()
                while futures:
                    fut = futures.pop()
                    if end_time is None:
                        yield fut.result()
                    else:
                        yield fut.result(max(0.0, end_time - time.monotonic()))
            finally:
                for fut in futures:
                    fut.cancel()

        return _result_iterator()
