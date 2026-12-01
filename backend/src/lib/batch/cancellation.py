"""Deliver document cancellation to work outside the flow's asyncio task tree."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from typing import Awaitable, Callable, ParamSpec, TypeVar

from src.lib.openai_agents.extraction_trace_events import ExtractionTraceRun


class DocumentCancellation:
    def __init__(self):
        self.trace_run: ExtractionTraceRun | None = None
        self._lock = Lock()
        self._stopped = False
        self._tasks: set[asyncio.Task] = set()

    @contextmanager
    def track_current_task(self):
        task = asyncio.current_task()
        assert task is not None
        with self._lock:
            if self._stopped:
                raise asyncio.CancelledError
            self._tasks.add(task)
        try:
            yield
        finally:
            with self._lock:
                self._tasks.remove(task)

    def stop(self):
        with self._lock:
            self._stopped = True
            # Validator worker threads own separate loops. Schedule while registered
            # so a worker cannot unregister and close its loop before notification.
            for task in self._tasks:
                task.get_loop().call_soon_threadsafe(task.cancel)


current_document: ContextVar[DocumentCancellation | None] = ContextVar(
    "batch_document_cancellation", default=None
)


@contextmanager
def document_cancellation_scope():
    document = DocumentCancellation()
    token = current_document.set(document)
    try:
        yield document
    finally:
        current_document.reset(token)


P = ParamSpec("P")
T = TypeVar("T")


async def run_document_child(call: Callable[P, Awaitable[T]], *args: P.args, **kwargs: P.kwargs) -> T:
    """Register an independently scheduled call before it can start any work."""
    document = current_document.get()
    if document is None:
        return await call(*args, **kwargs)
    with document.track_current_task():
        return await call(*args, **kwargs)
