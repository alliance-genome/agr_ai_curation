"""Batch processing background task implementation.

Processes batch documents through a single bounded, process-wide parallel paper
engine (controlled by ``BATCH_MAX_PARALLEL_PAPERS``), persisting state via
short-lived per-paper database sessions at checkpoints for crash recovery.
Supports batch-level lease heartbeating and cancellation fan-out across all
in-flight papers.

Architecture:
    Each active batch runs in a tracked detached batch coordinator thread
    (or startup recovery task). Each coordinator submits pending papers into
    the shared process-wide bounded paper pool so concurrent batches never
    exceed ``BATCH_MAX_PARALLEL_PAPERS`` total active papers. Each paper runs
    in its own worker thread with its own ``asyncio.run()`` event loop and
    opens short-lived SQLAlchemy sessions only at DB checkpoints (never held
    across ``asyncio.run()`` and never shared across threads).

    Events from the flow executor are published to the BatchEventBroadcaster,
    which allows the SSE endpoint to stream them to the frontend in real-time.
"""
import asyncio
import concurrent.futures
import copy
import logging
import threading
import time
from collections.abc import Callable
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Optional
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.models.sql.database import SessionLocal
from src.models.sql.batch import Batch, BatchDocument, BatchStatus, BatchDocumentStatus
from src.models.sql.curation_flow import CurationFlow
from src.models.sql.user import User
from src.models.sql.file_output import FileOutput
from src.models.sql.pdf_document import (
    DOCUMENT_KIND_LIBRARY,
    FILE_STATUS_READY,
    FILE_STATUS_REMOVED,
    PDFDocument,
    PDFDocumentFile,
)
from src.lib.document_files.files_read import files_read_for_result
from src.lib.document_files.readable import SelectedFilesScope, reading_scope
from src.lib.observability.background_tasks import (
    observed_background_task,
    report_background_task_exception,
)
from src.lib.observability.loop_monitor import PeakThreadTracker, get_thread_count_with_source
from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
from src.lib.flows.outcome import FlowRunOutcome
from src.lib.agent_studio.agent_service import inaccessible_flow_agent_keys
from src.lib.openai_agents.config import (
    get_batch_cancel_poll_interval_seconds,
    get_batch_max_parallel_papers,
    get_batch_worker_heartbeat_seconds,
    get_batch_worker_lease_seconds,
)
from src.lib.openai_agents.extraction_trace_events import get_current_extraction_trace_run, use_extraction_trace_run
from .cancellation import DocumentCancellation, current_document, document_cancellation_scope
from .curation_handoff import prepare_batch_curation_sessions_sync
from .events import get_batch_broadcaster
from .service import BatchService
from .status import require_batch_document_status_transition
from .validation import flow_has_curation_handoff

from src.lib.openai_agents.curator_errors import classify_failure
from src.lib.openai_agents.paper_run_budget import (
    paper_run_budget_error,
    paper_run_budget_scope,
    report_paper_run_budget_exceeded,
)

logger = logging.getLogger(__name__)
_BACKEND_ONLY_EVENT_FIELDS = {"internal"}

# Process-wide bounded paper worker pool shared by all active batches so total
# concurrent papers across the entire backend process never exceed
# BATCH_MAX_PARALLEL_PAPERS. Threads start lazily on first submission.
_BATCH_PAPER_POOL_LOCK = threading.Lock()
_BATCH_PAPER_POOL: Optional[concurrent.futures.ThreadPoolExecutor] = None
_BATCH_PAPER_POOL_MAX_WORKERS: Optional[int] = None
_BATCH_PAPER_POOL_IN_FLIGHT = 0
_BATCH_PAPER_POOL_SHUTTING_DOWN = False
_ACTIVE_BATCH_COORDINATORS: dict[int, tuple["_BatchStopSignal", threading.Event]] = {}


def _release_batch_paper_pool_slot(_future: concurrent.futures.Future[Any]) -> None:
    global _BATCH_PAPER_POOL_IN_FLIGHT
    with _BATCH_PAPER_POOL_LOCK:
        _BATCH_PAPER_POOL_IN_FLIGHT = max(0, _BATCH_PAPER_POOL_IN_FLIGHT - 1)


def _register_batch_coordinator(
    stop_signal: "_BatchStopSignal",
    done_event: threading.Event,
) -> Optional[int]:
    """Register an active batch coordinator unless process shutdown is underway."""
    with _BATCH_PAPER_POOL_LOCK:
        if _BATCH_PAPER_POOL_SHUTTING_DOWN:
            return None
        key = id(done_event)
        _ACTIVE_BATCH_COORDINATORS[key] = (stop_signal, done_event)
        return key


def _unregister_batch_coordinator(
    key: Optional[int],
    done_event: threading.Event,
) -> None:
    if key is not None:
        with _BATCH_PAPER_POOL_LOCK:
            _ACTIVE_BATCH_COORDINATORS.pop(key, None)
    done_event.set()


def _submit_batch_paper(
    fn: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> concurrent.futures.Future[Any]:
    """Submit one paper task to the shared process-wide bounded paper pool."""
    global _BATCH_PAPER_POOL
    global _BATCH_PAPER_POOL_MAX_WORKERS
    global _BATCH_PAPER_POOL_IN_FLIGHT

    configured_workers = get_batch_max_parallel_papers()
    stale_pool: Optional[concurrent.futures.ThreadPoolExecutor] = None

    with _BATCH_PAPER_POOL_LOCK:
        if _BATCH_PAPER_POOL_SHUTTING_DOWN:
            raise BatchProcessingStopped("Batch paper pool is shutting down")
        if _BATCH_PAPER_POOL is None:
            _BATCH_PAPER_POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=configured_workers,
                thread_name_prefix="batch-paper",
            )
            _BATCH_PAPER_POOL_MAX_WORKERS = configured_workers
        elif (
            _BATCH_PAPER_POOL_MAX_WORKERS != configured_workers
            and _BATCH_PAPER_POOL_IN_FLIGHT == 0
        ):
            stale_pool = _BATCH_PAPER_POOL
            _BATCH_PAPER_POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=configured_workers,
                thread_name_prefix="batch-paper",
            )
            _BATCH_PAPER_POOL_MAX_WORKERS = configured_workers

        executor = _BATCH_PAPER_POOL
        _BATCH_PAPER_POOL_IN_FLIGHT += 1
        try:
            future = executor.submit(fn, *args, **kwargs)
        except BaseException:
            _BATCH_PAPER_POOL_IN_FLIGHT = max(0, _BATCH_PAPER_POOL_IN_FLIGHT - 1)
            raise

    future.add_done_callback(_release_batch_paper_pool_slot)
    if stale_pool is not None:
        stale_pool.shutdown(wait=True)
    return future


def reopen_batch_paper_pool() -> None:
    """Allow batch paper pool creation again (used on app startup and test resets)."""
    global _BATCH_PAPER_POOL_SHUTTING_DOWN
    with _BATCH_PAPER_POOL_LOCK:
        _BATCH_PAPER_POOL_SHUTTING_DOWN = False


def shutdown_batch_paper_pool(
    *,
    wait: bool = True,
    allow_restart: bool = False,
) -> None:
    """Stop active batches, cancel queued work, shut down the pool, and join coordinators."""
    global _BATCH_PAPER_POOL
    global _BATCH_PAPER_POOL_MAX_WORKERS
    global _BATCH_PAPER_POOL_SHUTTING_DOWN

    with _BATCH_PAPER_POOL_LOCK:
        _BATCH_PAPER_POOL_SHUTTING_DOWN = True
        active_coordinators = list(_ACTIVE_BATCH_COORDINATORS.values())
        pool = _BATCH_PAPER_POOL
        _BATCH_PAPER_POOL = None
        _BATCH_PAPER_POOL_MAX_WORKERS = None

    for stop_signal, _done_event in active_coordinators:
        stop_signal.trigger_shutdown()

    if pool is not None:
        pool.shutdown(wait=wait, cancel_futures=True)

    if wait:
        for _stop_signal, done_event in active_coordinators:
            done_event.wait()

    if allow_restart:
        reopen_batch_paper_pool()


def reset_batch_paper_pool() -> None:
    """Shut down and re-enable the shared batch paper pool (for test isolation)."""
    shutdown_batch_paper_pool(wait=True, allow_restart=True)


class _BatchThreadObserver:
    """Samples OS thread count once per tick and fans it out to batch and active paper trackers."""

    def __init__(self, batch_tracker: PeakThreadTracker) -> None:
        self.batch_tracker = batch_tracker
        self._lock = threading.Lock()
        self._active_papers: set[PeakThreadTracker] = set()

    def register_paper(self, tracker: PeakThreadTracker) -> None:
        with self._lock:
            self._active_papers.add(tracker)

    def unregister_paper(self, tracker: PeakThreadTracker) -> None:
        with self._lock:
            self._active_papers.discard(tracker)

    def sample_all(self) -> int:
        count, source = get_thread_count_with_source()
        self.batch_tracker.record(count, source=source)
        with self._lock:
            papers = list(self._active_papers)
        for paper_tracker in papers:
            paper_tracker.record(count, source=source)
        return count


@dataclass(frozen=True)
class _PendingBatchDocument:
    """Immutable descriptor for one pending paper queued for isolated execution."""

    batch_doc_id: UUID
    document_id: UUID
    position: int


@dataclass(frozen=True)
class _ClaimedBatchPlan:
    """Detached snapshot of claimed batch metadata; holds no SQLAlchemy Session."""

    batch_id: UUID
    lease_owner: UUID
    user_id: int
    cognito_sub: str
    active_group_ids: tuple[str, ...]
    flow_id: UUID
    flow_user_id: int
    flow_name: str
    flow_definition: dict[str, Any]
    total_documents: int
    pending_documents: tuple[_PendingBatchDocument, ...]
    send_to_curation: bool = False
    pending_handoff_documents: tuple[_PendingBatchDocument, ...] = ()


def _has_completed_empty_output(output_status: str | None, branches: list[dict[str, Any]]) -> bool:
    """Accept only the executor's completed, explicit empty formatter outcomes.

    A missing file, an assistant explanation, or one empty branch alongside a
    missing branch is not evidence of a successfully finalized empty extraction.
    """
    if output_status != "complete" or not branches:
        return False
    for branch in branches:
        output = branch.get("output")
        if (
            branch.get("status") != "completed"
            or not branch.get("output_node_id")
            or not isinstance(output, dict)
            or output.get("type") != "CHAT_OUTPUT_READY"
            or output.get("extraction_outcome") != "no_results"
            or output.get("formatter_node_id") != branch["output_node_id"]
        ):
            return False
    return True


class BatchReviewOutcome(Exception):
    """Expected saved review outcome; no operational error notification."""
    def __init__(self, status, reason, details, *, trace_id: Optional[str] = None):
        self.status = BatchDocumentStatus(status)
        self.reason = reason
        self.details = details
        self.trace_id = trace_id
        super().__init__(reason)


class BatchFlowExecutionError(RuntimeError):
    """Raised when a flow emits a terminal failure during batch processing."""

    def __init__(
        self,
        message: str,
        *,
        sentry_already_reported: bool = False,
        output_branches: Optional[list[dict[str, Any]]] = None,
        preserve_saved_results: bool = False,
        preserved_result_files: Optional[list[dict[str, Any]]] = None,
        preserved_review_session_ids: Optional[list[str]] = None,
    ) -> None:
        super().__init__(message)
        self.sentry_already_reported = sentry_already_reported
        self.output_branches = list(output_branches or [])
        self.preserve_saved_results = preserve_saved_results
        self.preserved_result_files = (
            list(preserved_result_files) if preserved_result_files else None
        )
        self.preserved_review_session_ids = (
            list(preserved_review_session_ids) if preserved_review_session_ids else None
        )


class BatchSelectedFileUnavailableError(BatchFlowExecutionError):
    """Raised when a batch document's selected file is missing or no longer ready."""


def _batch_failure_message(error: Exception) -> str:
    budget_exc = paper_run_budget_error(error)
    if budget_exc is not None:
        return budget_exc.curator_message[:500]
    if isinstance(error, BatchFlowExecutionError):
        return str(error)[:500]
    failure = classify_failure(error)
    if failure.category == "unknown":
        return "This batch document could not be completed. Review the batch results before submitting a new run later. Report repeated failures using the feedback menu."
    return failure.message


class BatchProcessingStopped(RuntimeError):
    """The worker can no longer write under its running lease."""


class BatchCancelled(BatchProcessingStopped):
    """Raised internally when persisted cancellation wins a checkpoint."""


class _BatchLeaseExpired(BatchProcessingStopped):
    """A checkpoint found an expired lease still held by this worker."""


class _BatchStopSignal:
    """Thread-safe batch stop signal that fans out stop/cancel to all active papers."""

    def __init__(self, batch_id: UUID) -> None:
        self.batch_id = batch_id
        self._lock = threading.Lock()
        self._stop_reason: Optional[str] = None
        self._event = threading.Event()
        self._active_documents: set[DocumentCancellation] = set()
        self._loop_callbacks: set[tuple[asyncio.AbstractEventLoop, Callable[[], None]]] = set()
        self._sync_callbacks: set[Callable[[], None]] = set()

    @property
    def is_stopped(self) -> bool:
        return self._event.is_set()

    @property
    def is_shutdown(self) -> bool:
        return self.stop_reason == "shutdown"

    @property
    def stop_reason(self) -> Optional[str]:
        with self._lock:
            return self._stop_reason

    def _exception_for_reason(self, reason: Optional[str]) -> Optional[BatchProcessingStopped]:
        if reason == "cancelled":
            return BatchCancelled(f"Batch {self.batch_id} was cancelled")
        if reason == "lease_lost":
            return BatchProcessingStopped(
                f"Batch {self.batch_id} worker lease is no longer owned"
            )
        if reason == "shutdown":
            return BatchProcessingStopped(
                f"Batch {self.batch_id} stopped during process shutdown"
            )
        return None

    def stop_exception(self) -> Optional[BatchProcessingStopped]:
        return self._exception_for_reason(self.stop_reason)

    def raise_if_stopped(self) -> None:
        error = self.stop_exception()
        if error is not None:
            raise error

    def register_document(self, document: DocumentCancellation) -> None:
        with self._lock:
            error = self._exception_for_reason(self._stop_reason)
            if error is not None:
                document.stop()
                raise error
            self._active_documents.add(document)

    def unregister_document(self, document: DocumentCancellation) -> None:
        with self._lock:
            self._active_documents.discard(document)

    def register_loop_wakeup(
        self,
        loop: asyncio.AbstractEventLoop,
        callback: Callable[[], None],
    ) -> bool:
        """Register an asyncio callback to run immediately on stop.

        Returns False if the batch is already stopped.
        """
        with self._lock:
            if self._stop_reason is not None:
                return False
            self._loop_callbacks.add((loop, callback))
            return True

    def unregister_loop_wakeup(
        self,
        loop: asyncio.AbstractEventLoop,
        callback: Callable[[], None],
    ) -> None:
        with self._lock:
            self._loop_callbacks.discard((loop, callback))

    def register_sync_wakeup(self, callback: Callable[[], None]) -> bool:
        """Register a synchronous wakeup callback (e.g. coordinator Event.set)."""
        with self._lock:
            if self._stop_reason is not None:
                return False
            self._sync_callbacks.add(callback)
            return True

    def unregister_sync_wakeup(self, callback: Callable[[], None]) -> None:
        with self._lock:
            self._sync_callbacks.discard(callback)

    def trigger_cancelled(self) -> None:
        self._trigger("cancelled")

    def trigger_lease_lost(self, *, expired: bool = False) -> None:
        """Fence immediately. Only the caller that wins the fence reports expiry."""
        if not self._trigger("lease_lost") or not expired:
            return
        logger.warning(
            "Batch local lease deadline expired; fencing active papers: batch_id=%s",
            self.batch_id,
            extra={"sentry_skip_event": True},
        )
        try:
            report_runtime_exception(
                sanitized_runtime_error("Batch lease renewal deadline expired"),
                component="batch",
                operation="renew_batch_lease",
                tags={"failure_category": "local_lease_expired"},
                include_request=False,
            )
        except Exception:
            logger.warning(
                "Failed to report batch lease expiry to Sentry",
                extra={"sentry_skip_event": True},
            )

    def trigger_shutdown(self) -> None:
        self._trigger("shutdown")

    def _trigger(self, reason: str) -> bool:
        with self._lock:
            if self._stop_reason is not None:
                # Cancellation takes precedence if both race simultaneously.
                if reason == "cancelled" and self._stop_reason != "cancelled":
                    self._stop_reason = "cancelled"
                return False
            self._stop_reason = reason
            self._event.set()
            # Notify registered documents and event loops while holding _lock so
            # no worker can unregister and close its event loop mid-dispatch.
            for doc in list(self._active_documents):
                doc.stop()
            for loop, callback in list(self._loop_callbacks):
                if not loop.is_closed():
                    try:
                        loop.call_soon_threadsafe(callback)
                    except RuntimeError:
                        pass
            sync_callbacks = list(self._sync_callbacks)

        for callback in sync_callbacks:
            callback()
        return True


def _require_running_batch(
    db: Session,
    batch: Batch,
    *,
    lock_for_update: bool = False,
    lease_owner: Optional[UUID] = None,
) -> None:
    """Refresh batch state and stop before the next processing side effect.

    Write checkpoints lock the batch row until their immediate commit so a
    concurrent cancellation cannot interleave between the check and counters.
    """
    db.refresh(batch, with_for_update=lock_for_update)
    if batch.status == BatchStatus.CANCELLED:
        raise BatchCancelled(f"Batch {batch.id} was cancelled")
    if batch.status != BatchStatus.RUNNING:
        raise BatchProcessingStopped(f"Batch {batch.id} is no longer running")
    if lease_owner is not None:
        if batch.lease_owner != lease_owner or batch.lease_expires_at is None:
            raise BatchProcessingStopped(f"Batch {batch.id} worker lease is no longer owned")
        if batch.lease_expires_at <= datetime.now(timezone.utc):
            raise _BatchLeaseExpired(f"Batch {batch.id} worker lease expired")


@contextmanager
def _maintain_batch_lease(
    batch_id: UUID,
    lease_owner: UUID,
    *,
    stop_signal: _BatchStopSignal,
    thread_observer: _BatchThreadObserver,
    lease_deadline: Optional[float] = None,
):
    """Run the single batch-level lease heartbeat, cancellation monitor, and independent lease fence."""
    stopped = threading.Event()
    lease_seconds = get_batch_worker_lease_seconds()
    heartbeat_seconds = get_batch_worker_heartbeat_seconds()
    cancel_interval = get_batch_cancel_poll_interval_seconds()
    poll_interval = min(float(heartbeat_seconds), cancel_interval)
    initial_deadline = (
        lease_deadline
        if lease_deadline is not None
        else time.monotonic() + lease_seconds
    )
    timer_lock = threading.Lock()
    active_timer: list[Optional[threading.Timer]] = [None]

    def _on_deadline_expired() -> None:
        if not stopped.is_set():
            stop_signal.trigger_lease_lost(expired=True)

    def _arm_deadline_timer(deadline_mono: float) -> None:
        delay = max(0.0, deadline_mono - time.monotonic())
        with timer_lock:
            old = active_timer[0]
            if old is not None:
                old.cancel()
            if stopped.is_set() or stop_signal.is_stopped:
                active_timer[0] = None
                return
            timer = threading.Timer(delay, _on_deadline_expired)
            timer.daemon = True
            timer.name = f"batch-lease-fence-{batch_id}"
            active_timer[0] = timer
            timer.start()

    def _cancel_deadline_timer() -> None:
        with timer_lock:
            old = active_timer[0]
            active_timer[0] = None
        if old is not None:
            old.cancel()

    _arm_deadline_timer(initial_deadline)

    def monitor() -> None:
        current_deadline = initial_deadline
        next_heartbeat = time.monotonic() + heartbeat_seconds
        while True:
            remaining_to_expiry = current_deadline - time.monotonic()
            if remaining_to_expiry <= 0:
                _on_deadline_expired()
                return
            wait_timeout = min(poll_interval, remaining_to_expiry)
            if stopped.wait(wait_timeout):
                return
            thread_observer.sample_all()
            if stop_signal.is_stopped:
                return
            tick_started = time.monotonic()
            if tick_started >= current_deadline:
                _on_deadline_expired()
                return
            heartbeat_due = tick_started >= next_heartbeat
            try:
                with get_db_session() as monitor_db:
                    service = BatchService(monitor_db)
                    if service.is_batch_cancelled(batch_id):
                        logger.info(
                            "Batch monitor observed cancellation: batch_id=%s",
                            batch_id,
                        )
                        stop_signal.trigger_cancelled()
                        return
                    if heartbeat_due:
                        if not service.heartbeat_batch_lease(
                            batch_id,
                            lease_owner,
                            lease_seconds,
                        ):
                            batch = monitor_db.get(Batch, batch_id)
                            if batch is not None and batch.status == BatchStatus.CANCELLED:
                                logger.info(
                                    "Batch monitor observed cancellation during heartbeat: batch_id=%s",
                                    batch_id,
                                )
                                stop_signal.trigger_cancelled()
                            elif (
                                batch is not None
                                and batch.status == BatchStatus.RUNNING
                                and batch.lease_owner == lease_owner
                                and batch.lease_expires_at is not None
                            ):
                                # For a running row with this owner and a deadline,
                                # expiry is the only remaining heartbeat rejection predicate.
                                stop_signal.trigger_lease_lost(expired=True)
                            else:
                                logger.info(
                                    "Batch lease heartbeat lost ownership: batch_id=%s",
                                    batch_id,
                                )
                                stop_signal.trigger_lease_lost()
                            return
                        current_deadline = tick_started + lease_seconds
                        next_heartbeat = tick_started + heartbeat_seconds
                        _arm_deadline_timer(current_deadline)
            except Exception as exc:
                db_error = _find_sqlalchemy_error(exc)
                logger.warning(
                    "Batch lease/cancel monitor check failed (%s); renewal will retry "
                    "on the next interval: batch_id=%s",
                    type(db_error if db_error is not None else exc).__name__,
                    batch_id,
                    extra={"sentry_skip_event": True},
                )
                if time.monotonic() >= current_deadline:
                    _on_deadline_expired()
                    return

    thread = threading.Thread(
        target=monitor,
        name=f"batch-monitor-{batch_id}",
        daemon=True,
    )
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        _cancel_deadline_timer()
        thread.join()


def _validate_file_ownership(file_id: str, expected_curator_id: str) -> bool:
    """Validate that a file is owned by the expected user.

    This is a defense-in-depth check to prevent cross-user file leakage
    in case of event routing bugs or race conditions.

    RACE CONDITION FIX (2026-01-23, KANBAN-935):
    When multiple batch jobs run concurrently, events could potentially
    leak between batches. This guardrail ensures that even if a FILE_READY
    event from Batch A somehow reaches Batch B's processor, the ownership
    check will reject it.

    Args:
        file_id: UUID of the file to check
        expected_curator_id: Cognito sub of the user who should own the file

    Returns:
        True if file is owned by expected user, False otherwise
    """
    try:
        db = SessionLocal()
        try:
            file_record = db.query(FileOutput).filter(
                FileOutput.id == file_id
            ).first()

            if not file_record:
                logger.warning(
                    "File %s not found in database during ownership check",
                    file_id,
                    extra={"sentry_skip_event": True},
                )
                return False

            if file_record.curator_id != expected_curator_id:
                logger.warning(
                    "File ownership mismatch: file %s owned by %s, expected %s "
                    "(possible race condition or event routing bug)",
                    file_id, file_record.curator_id, expected_curator_id,
                    extra={"sentry_skip_event": True},
                )
                return False

            return True
        finally:
            db.close()
    except Exception as exc:
        error_type = type(exc).__name__
        logger.error(
            "Failed to verify batch file ownership (%s)",
            error_type,
            extra={"sentry_skip_event": True},
        )
        try:
            report_runtime_exception(
                sanitized_runtime_error("Failed to verify batch file ownership"),
                component="batch",
                operation="validate_file_ownership",
                tags={"failure_type": error_type},
                include_request=False,
            )
        except Exception:
            logger.warning(
                "Failed to report batch file ownership check failure to Sentry",
                extra={"sentry_skip_event": True},
            )
        return False


@contextmanager
def get_db_session():
    """Create a database session for background tasks."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def _checkpoint_session(session_factory: Optional[Callable[[], Any]] = None):
    """Open and close one short-lived database session for a single DB checkpoint."""
    if session_factory is None:
        with get_db_session() as fresh_db:
            yield fresh_db
    else:
        db = session_factory()
        try:
            yield db
        finally:
            close = getattr(db, "close", None)
            if callable(close):
                close()


def start_batch_processing_thread(batch_id: UUID) -> Optional[threading.Thread]:
    """Launch ``process_batch_task`` in a tracked detached thread outside FastAPI BackgroundTasks.

    Checking the shutdown gate and registering the coordinator before returning
    ensures Uvicorn can enter lifespan teardown immediately while
    ``shutdown_batch_paper_pool()`` cleanly stops and joins every API-started batch.
    """
    stop_signal = _BatchStopSignal(batch_id)
    done_event = threading.Event()
    coordinator_key = _register_batch_coordinator(stop_signal, done_event)
    if coordinator_key is None:
        logger.info(
            "Skipping batch worker launch because process shutdown is underway: batch_id=%s",
            batch_id,
        )
        done_event.set()
        return None

    observed = observed_background_task(
        process_batch_task,
        task_name="batch.process_batch",
        tags={
            "component": "batch",
            "batch_id": batch_id,
        },
    )

    def _run_tracked() -> None:
        try:
            observed(
                batch_id,
                _stop_signal=stop_signal,
                _coordinator_key=coordinator_key,
                _coordinator_done=done_event,
            )
        except Exception:
            logger.error(
                "Batch worker thread terminated with error: batch_id=%s",
                batch_id,
                extra={"sentry_skip_event": True},
            )
        finally:
            _unregister_batch_coordinator(coordinator_key, done_event)

    thread = threading.Thread(
        target=_run_tracked,
        name=f"batch-worker-{batch_id}",
        daemon=True,
    )
    try:
        thread.start()
    except BaseException:
        _unregister_batch_coordinator(coordinator_key, done_event)
        raise
    return thread


def _release_batch_lease_on_shutdown(batch_id: UUID, lease_owner: UUID) -> None:
    """Expire an owned running lease on graceful shutdown so restart recovery reclaims immediately."""
    try:
        with get_db_session() as db:
            if BatchService(db).release_batch_lease_for_recovery(batch_id, lease_owner):
                logger.info(
                    "Released batch lease for immediate restart recovery: batch_id=%s",
                    batch_id,
                )
    except Exception as exc:
        logger.warning(
            "Failed to release batch lease on shutdown (%s); lease retained until expiry: batch_id=%s",
            type(exc).__name__,
            batch_id,
            extra={"sentry_skip_event": True},
        )
        try:
            report_runtime_exception(
                sanitized_runtime_error("Failed to release batch lease on shutdown"),
                component="batch",
                operation="release_batch_lease_on_shutdown",
                include_request=False,
            )
        except Exception:
            logger.warning(
                "Failed to report shutdown lease release failure to Sentry",
                extra={"sentry_skip_event": True},
            )


def process_batch_task(
    batch_id: UUID,
    *,
    _stop_signal: Optional[_BatchStopSignal] = None,
    _coordinator_key: Optional[int] = None,
    _coordinator_done: Optional[threading.Event] = None,
) -> None:
    """Process all pending documents in a batch across its full tracked lifecycle.

    Registers the coordinator before claiming the batch and keeps it registered
    until after the lease monitor exits so shutdown never returns while DB claim
    or monitor work is still running.
    """
    logger.info("Starting batch processing: batch_id=%s", batch_id)

    owns_registration = _coordinator_key is None
    stop_signal = _stop_signal or _BatchStopSignal(batch_id)
    done_event = _coordinator_done or threading.Event()
    coordinator_key = _coordinator_key

    if owns_registration:
        coordinator_key = _register_batch_coordinator(stop_signal, done_event)
        if coordinator_key is None:
            logger.info(
                "Skipping batch claim because process shutdown is underway: batch_id=%s",
                batch_id,
            )
            done_event.set()
            return

    try:
        if stop_signal.is_stopped:
            return

        lease_owner = uuid4()
        lease_seconds = get_batch_worker_lease_seconds()
        claim_started_monotonic = time.monotonic()
        with get_db_session() as db:
            service = BatchService(db)
            batch = service.claim_recoverable_batch(
                batch_id,
                lease_owner,
                lease_seconds,
            )
            if not batch:
                logger.info(
                    "Batch claim skipped because it is not recoverable or another worker owns it: batch_id=%s",
                    batch_id,
                )
                return
            plan = _prepare_claimed_batch_plan(db, service, batch, lease_owner)

        if plan is None:
            return
        if stop_signal.is_shutdown:
            _release_batch_lease_on_shutdown(plan.batch_id, plan.lease_owner)
            return

        thread_observer = _BatchThreadObserver(PeakThreadTracker())
        with _maintain_batch_lease(
            batch_id,
            lease_owner,
            stop_signal=stop_signal,
            thread_observer=thread_observer,
            lease_deadline=claim_started_monotonic + lease_seconds,
        ):
            _run_claimed_batch_plan(
                plan,
                stop_signal=stop_signal,
                thread_observer=thread_observer,
            )
    finally:
        if owns_registration:
            _unregister_batch_coordinator(coordinator_key, done_event)


def _prepare_claimed_batch_plan(
    db: Session,
    service: BatchService,
    batch: Batch,
    lease_owner: UUID,
) -> Optional[_ClaimedBatchPlan]:
    """Validate flow and user under the claim session and detach a plain plan."""
    batch_id = batch.id
    flow = db.query(CurationFlow).filter(CurationFlow.id == batch.flow_id).first()
    if not flow:
        logger.error("Flow not found: flow_id=%s, batch_id=%s", batch.flow_id, batch_id)
        if not service.cancel_running_batch_for_lease(batch_id, lease_owner):
            logger.info(
                "Skipping missing-flow cancellation after lease loss: batch_id=%s",
                batch_id,
            )
        return None

    user = db.query(User).filter(User.id == batch.user_id).first()
    if not user or not user.auth_sub:
        logger.error("User not found or missing auth_sub: user_id=%s, batch_id=%s", batch.user_id, batch_id)
        if not service.cancel_running_batch_for_lease(batch_id, lease_owner):
            logger.info(
                "Skipping missing-user cancellation after lease loss: batch_id=%s",
                batch_id,
            )
        return None

    pending_documents = tuple(
        _PendingBatchDocument(
            batch_doc_id=batch_doc.id,
            document_id=batch_doc.document_id,
            position=batch_doc.position,
        )
        for batch_doc in batch.documents
        if batch_doc.status == BatchDocumentStatus.PENDING
    )
    batch_send_to_curation = getattr(batch, "send_to_curation", False) is True
    flow_def = copy.deepcopy(getattr(flow, "flow_definition", None) or {})
    pending_handoff_documents: tuple[_PendingBatchDocument, ...] = ()
    # The completion checkpoint already decided on the handoff. The flow may have changed since.
    if batch_send_to_curation:
        pending_handoff_documents = tuple(
            _PendingBatchDocument(
                batch_doc_id=batch_doc.id,
                document_id=batch_doc.document_id,
                position=batch_doc.position,
            )
            for batch_doc in batch.documents
            if batch_doc.status == BatchDocumentStatus.COMPLETED
            and not getattr(batch_doc, "review_session_ids", None)
            and isinstance(getattr(batch_doc, "review_details", None), dict)
            and isinstance(batch_doc.review_details.get("curation_handoff"), dict)
            and batch_doc.review_details["curation_handoff"].get("status") == "pending"
        )
    logger.info(
        "Batch lease acquired: batch_id=%s, flow=%s, pending=%d, pending_handoff=%d, total=%d",
        batch_id,
        flow.name,
        len(pending_documents),
        len(pending_handoff_documents),
        batch.total_documents,
    )
    return _ClaimedBatchPlan(
        batch_id=batch_id,
        lease_owner=lease_owner,
        user_id=batch.user_id,
        cognito_sub=user.auth_sub,
        active_group_ids=tuple(batch.active_group_ids or ()),
        flow_id=getattr(flow, "id", batch.flow_id),
        flow_user_id=getattr(flow, "user_id", batch.user_id),
        flow_name=flow.name,
        flow_definition=flow_def,
        total_documents=batch.total_documents,
        pending_documents=pending_documents,
        send_to_curation=batch_send_to_curation,
        pending_handoff_documents=pending_handoff_documents,
    )


def _execute_batch_document_worker(
    plan: _ClaimedBatchPlan,
    pending_doc: _PendingBatchDocument,
    *,
    stop_signal: _BatchStopSignal,
    thread_observer: _BatchThreadObserver,
) -> tuple[int, str]:
    """Execute one batch document in an isolated worker thread with short-lived sessions."""
    paper_threads = PeakThreadTracker()
    if stop_signal.is_stopped:
        return paper_threads.peak, paper_threads.source

    flow_snapshot = SimpleNamespace(
        id=plan.flow_id,
        user_id=plan.flow_user_id,
        name=plan.flow_name,
        flow_definition=copy.deepcopy(plan.flow_definition),
    )

    thread_observer.register_paper(paper_threads)
    try:
        with document_cancellation_scope() as document:
            try:
                stop_signal.raise_if_stopped()
                _process_claimed_document(
                    batch_id=plan.batch_id,
                    batch_doc_id=pending_doc.batch_doc_id,
                    document_id=pending_doc.document_id,
                    flow=flow_snapshot,
                    cognito_sub=plan.cognito_sub,
                    lease_owner=plan.lease_owner,
                    stop_signal=stop_signal,
                    position=pending_doc.position,
                    total_documents=plan.total_documents,
                    paper_threads=paper_threads,
                )
            except BatchProcessingStopped as stopped:
                if isinstance(stopped, BatchCancelled):
                    stop_signal.trigger_cancelled()
                    # asyncio.run has joined the document loop and executor. Any
                    # in-progress admission committed before reconciliation reads it.
                    from src.lib.validation_review import flow_steps
                    with use_extraction_trace_run(document.trace_run):
                        flow_steps.interrupt_batch_document(
                            run_id=str(plan.batch_id),
                            document_id=str(pending_doc.document_id),
                            owner_id=plan.cognito_sub,
                        )
                elif stop_signal.stop_reason != "shutdown":
                    stop_signal.trigger_lease_lost(expired=isinstance(stopped, _BatchLeaseExpired))
                logger.info("Batch processing stopped: %s", stopped)
    finally:
        thread_observer.unregister_paper(paper_threads)

    return paper_threads.sample(), paper_threads.source


def _run_claimed_batch_plan(
    plan: _ClaimedBatchPlan,
    *,
    stop_signal: _BatchStopSignal,
    thread_observer: _BatchThreadObserver,
) -> None:
    """Run all pending documents in ``plan`` through the bounded parallel paper pool."""
    tracker = thread_observer.batch_tracker
    max_parallel = get_batch_max_parallel_papers()

    pending_iter = iter(plan.pending_documents)
    in_flight: dict[concurrent.futures.Future[tuple[int, str]], _PendingBatchDocument] = {}
    wakeup = threading.Event()

    def _on_future_done(_future: concurrent.futures.Future[tuple[int, str]]) -> None:
        wakeup.set()

    def _submit_next() -> bool:
        if stop_signal.is_stopped:
            return False
        try:
            pending_doc = next(pending_iter)
        except StopIteration:
            return False
        try:
            future = _submit_batch_paper(
                _execute_batch_document_worker,
                plan,
                pending_doc,
                stop_signal=stop_signal,
                thread_observer=thread_observer,
            )
        except BatchProcessingStopped:
            stop_signal.trigger_shutdown()
            return False
        in_flight[future] = pending_doc
        future.add_done_callback(_on_future_done)
        thread_observer.sample_all()
        return True

    registered_wakeup = stop_signal.register_sync_wakeup(wakeup.set)
    try:
        if registered_wakeup:
            for _ in range(max_parallel):
                if not _submit_next():
                    break

        while in_flight:
            wakeup.clear()
            if stop_signal.is_stopped:
                for pending_future in list(in_flight):
                    pending_future.cancel()

            completed = [future for future in list(in_flight) if future.done()]
            if not completed:
                wakeup.wait()
                continue

            for future in completed:
                pending_doc = in_flight.pop(future)
                if future.cancelled():
                    continue
                try:
                    paper_result = future.result()
                    if (
                        isinstance(paper_result, tuple)
                        and len(paper_result) == 2
                        and isinstance(paper_result[0], int)
                    ):
                        tracker.record(paper_result[0], source=paper_result[1])
                except Exception as exc:
                    _report_document_failure(
                        exc,
                        plan.batch_id,
                        pending_doc.batch_doc_id,
                        pending_doc.document_id,
                    )
                if not stop_signal.is_stopped and len(in_flight) < max_parallel:
                    _submit_next()
    finally:
        stop_signal.unregister_sync_wakeup(wakeup.set)
        if in_flight:
            still_running = [
                pending_future
                for pending_future in list(in_flight)
                if not pending_future.cancel()
            ]
            if still_running:
                concurrent.futures.wait(still_running)

    thread_observer.sample_all()
    for pending_handoff in plan.pending_handoff_documents:
        if stop_signal.is_stopped:
            break
        _run_opt_in_handoff_for_completed_document(
            batch_id=plan.batch_id,
            batch_doc_id=pending_handoff.batch_doc_id,
            document_id=pending_handoff.document_id,
            cognito_sub=plan.cognito_sub,
            active_groups=plan.active_group_ids,
            flow_name=plan.flow_name,
        )

    # A stop during even the last replay must go through shutdown cleanup before completion.
    if stop_signal.is_stopped:
        if stop_signal.is_shutdown:
            _release_batch_lease_on_shutdown(plan.batch_id, plan.lease_owner)
        logger.info(
            "Batch stopped: batch_id=%s, reason=%s, max_parallel_papers=%d, "
            "peak_threads=%d, thread_count_source=%s",
            plan.batch_id,
            stop_signal.stop_reason,
            max_parallel,
            tracker.peak,
            tracker.source,
            extra={
                "batch_id": str(plan.batch_id),
                "stop_reason": stop_signal.stop_reason,
                "max_parallel_papers": max_parallel,
                "peak_threads": tracker.peak,
                "thread_count_source": tracker.source,
            },
        )
        return

    with get_db_session() as db:
        service = BatchService(db)
        if service.complete_running_batch(plan.batch_id, plan.lease_owner):
            completed_batch = db.get(Batch, plan.batch_id)
            completed_count = completed_batch.completed_documents if completed_batch else 0
            failed_count = completed_batch.failed_documents if completed_batch else 0
            skipped_count = completed_batch.skipped_documents if completed_batch else 0
            logger.info(
                "Batch completed: batch_id=%s, completed=%d, failed=%d, skipped=%d, "
                "max_parallel_papers=%d, peak_threads=%d, thread_count_source=%s",
                plan.batch_id,
                completed_count,
                failed_count,
                skipped_count,
                max_parallel,
                tracker.peak,
                tracker.source,
                extra={
                    "batch_id": str(plan.batch_id),
                    "completed_documents": completed_count,
                    "failed_documents": failed_count,
                    "skipped_documents": skipped_count,
                    "max_parallel_papers": max_parallel,
                    "peak_threads": tracker.peak,
                    "thread_count_source": tracker.source,
                },
            )


def _find_sqlalchemy_error(error: BaseException) -> Optional[SQLAlchemyError]:
    """Return the first SQLAlchemyError in ``error``'s exception chain, if any."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, SQLAlchemyError):
            return current
        current = current.__cause__ or current.__context__
    return None


def _process_claimed_document(
    batch_id: UUID,
    batch_doc_id: UUID,
    document_id: UUID,
    flow: Any,
    cognito_sub: str,
    lease_owner: Optional[UUID],
    *,
    stop_signal: _BatchStopSignal,
    position: Optional[int] = None,
    total_documents: Optional[int] = None,
    paper_threads: Optional[PeakThreadTracker] = None,
    session_factory: Optional[Callable[[], Any]] = None,
) -> None:
    try:
        _process_single_document(
            batch_id=batch_id,
            batch_doc_id=batch_doc_id,
            flow=flow,
            cognito_sub=cognito_sub,
            lease_owner=lease_owner,
            stop_signal=stop_signal,
            document_id=document_id,
            position=position,
            total_documents=total_documents,
            paper_threads=paper_threads,
            session_factory=session_factory,
        )
    except BatchProcessingStopped:
        raise
    except Exception as error:
        _report_document_failure(
            error,
            batch_id,
            batch_doc_id,
            document_id,
        )
        try:
            with _checkpoint_session(session_factory) as fail_db:
                fail_service = BatchService(fail_db)
                reloaded_batch = fail_db.get(Batch, batch_id)
                if not reloaded_batch:
                    return
                _require_running_batch(
                    fail_db,
                    reloaded_batch,
                    lock_for_update=True,
                    lease_owner=lease_owner,
                )
                reloaded_doc = fail_db.get(BatchDocument, batch_doc_id)
                if not reloaded_doc:
                    return
                if reloaded_doc.status != BatchDocumentStatus.FAILED:
                    require_batch_document_status_transition(
                        reloaded_doc.status, BatchDocumentStatus.FAILED
                    )
                    reloaded_doc.status = BatchDocumentStatus.FAILED
                    reloaded_doc.error_message = _batch_failure_message(error)
                    reloaded_doc.processed_at = datetime.now(timezone.utc)
                    fail_service.recompute_batch_counters(reloaded_batch)
                    fail_db.commit()
        except BatchProcessingStopped:
            raise
        except SQLAlchemyError as db_error:
            _report_document_failure(
                db_error,
                batch_id,
                batch_doc_id,
                document_id,
            )


def _report_document_failure(
    error: Exception,
    batch_id: UUID,
    batch_doc_id: UUID,
    document_id: UUID,
) -> None:
    """Report an unhandled document failure once while preserving loop progress."""
    if isinstance(error, BatchSelectedFileUnavailableError):
        logger.warning(
            "Batch document failed because selected files are unavailable: batch_id=%s, doc_id=%s",
            batch_id,
            document_id,
            extra={"sentry_skip_event": True},
        )
        return
    if (
        getattr(error, "sentry_already_reported", False)
        or getattr(error, "_ai_curation_sentry_captured", False)
        or paper_run_budget_error(error) is not None
    ):
        logger.warning(
            "Batch document failed after upstream Sentry reporting: batch_id=%s, doc_id=%s",
            batch_id,
            document_id,
            extra={"sentry_skip_event": True},
        )
        return
    db_error = _find_sqlalchemy_error(error)
    if db_error is not None:
        error_name = type(db_error).__name__
        safe_error = sanitized_runtime_error(
            f"Batch persistence failed ({error_name})"
        )
        logger.error(
            "Database error processing document (%s): batch_id=%s, doc_id=%s",
            error_name,
            batch_id,
            document_id,
            extra={"sentry_skip_event": True},
        )
        report_background_task_exception(
            safe_error,
            task_name="batch.process_document",
            tags={
                "component": "batch",
                "batch_id": batch_id,
                "document_id": document_id,
                "batch_document_id": batch_doc_id,
            },
        )
        return
    logger.exception(
        "Error processing document: batch_id=%s, doc_id=%s",
        batch_id,
        document_id,
        exc_info=(type(error), error, error.__traceback__),
        extra={"sentry_skip_event": True},
    )
    report_background_task_exception(
        error,
        task_name="batch.process_document",
        tags={
            "component": "batch",
            "batch_id": batch_id,
            "document_id": document_id,
            "batch_document_id": batch_doc_id,
        },
    )


def _capture_document_pending_supplements(
    db: Session,
    document_id: UUID,
) -> tuple[Any, ...]:
    """Capture live pending supplements when locking a batch document's reading scope."""
    from src.lib.document_files.pending_supplements import pending_supplements_for_document

    return tuple(pending_supplements_for_document(db, document_id))


def _resolve_batch_document_reading_scope(
    db: Session,
    batch: Batch,
    batch_doc: BatchDocument,
) -> tuple[Optional[str], SelectedFilesScope]:
    """Validate persisted selected_file_ids against current ready files before execution.

    Never falls back to main-file-only or all-ready-files: if any ticked file was
    removed or became unready before execution, fails cleanly naming that file.
    """
    raw_selected = getattr(batch_doc, "selected_file_ids", None)
    if not isinstance(raw_selected, list) or not raw_selected:
        raise BatchSelectedFileUnavailableError(
            "No selected files were recorded for this batch document. "
            "Start a new batch with explicit file selections."
        )

    parsed_ids: list[UUID] = []
    seen_ids: set[UUID] = set()
    for raw_id in raw_selected:
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise BatchSelectedFileUnavailableError(
                "This batch document has an invalid selected file ID. "
                "Start a new batch with explicit file selections."
            )
        try:
            parsed = UUID(raw_id.strip())
        except ValueError as exc:
            raise BatchSelectedFileUnavailableError(
                "This batch document has an invalid selected file ID. "
                "Start a new batch with explicit file selections."
            ) from exc
        if parsed not in seen_ids:
            seen_ids.add(parsed)
            parsed_ids.append(parsed)

    source_document = db.execute(
        select(PDFDocument.id, PDFDocument.filename).where(
            PDFDocument.id == batch_doc.document_id,
            PDFDocument.user_id == batch.user_id,
            PDFDocument.document_kind == DOCUMENT_KIND_LIBRARY,
        )
    ).first()
    if source_document is None:
        raise BatchSelectedFileUnavailableError(
            "This paper is no longer available in your library."
        )

    file_rows = db.execute(
        select(
            PDFDocumentFile.id,
            PDFDocumentFile.display_name,
            PDFDocumentFile.status,
        ).where(
            PDFDocumentFile.document_id == batch_doc.document_id,
            PDFDocumentFile.id.in_(parsed_ids),
        )
    ).all()
    rows_by_id = {row.id: row for row in file_rows}
    stored_names = getattr(batch_doc, "selected_file_names", None)
    known_names = stored_names if isinstance(stored_names, dict) else {}

    unavailable: list[str] = []
    for file_id in parsed_ids:
        row = rows_by_id.get(file_id)
        if row is None:
            stored_name = known_names.get(str(file_id))
            if isinstance(stored_name, str) and stored_name.strip():
                unavailable.append(f"'{stored_name}' (removed)")
            else:
                unavailable.append(f"file {file_id} (removed)")
            continue
        if row.status != FILE_STATUS_READY:
            state_label = (
                "removed"
                if row.status == FILE_STATUS_REMOVED
                else f"status: {row.status}"
            )
            unavailable.append(f"'{row.display_name}' ({state_label})")

    if unavailable:
        if len(unavailable) == 1:
            detail = (
                f"Selected file {unavailable[0]} is no longer ready for this paper. "
                "Update the paper's files or start a new batch."
            )
        else:
            detail = (
                f"Selected files {', '.join(unavailable)} are no longer ready for this paper. "
                "Update the paper's files or start a new batch."
            )
        raise BatchSelectedFileUnavailableError(detail)

    return (
        source_document.filename,
        SelectedFilesScope(
            str(batch_doc.document_id),
            frozenset(str(file_id) for file_id in parsed_ids),
        ),
    )


def _capture_document_files_read(
    db: Session,
    *,
    owner_id: str,
    trace_id: Optional[str],
    document_id: str,
) -> Optional[list[dict[str, Any]]]:
    """Resolve persisted files_read metadata for a finished or review-stopped batch document.

    Propagates integrity and database errors rather than silently masking missing provenance.
    """
    if not trace_id:
        return None
    return files_read_for_result(
        db,
        owner_id=owner_id,
        run_id=trace_id,
        document_id=document_id,
        invocation_ids=None,
    )


def _run_opt_in_handoff_for_completed_document(
    *,
    batch_id: UUID,
    batch_doc_id: UUID,
    document_id: UUID,
    cognito_sub: str,
    active_groups: tuple[str, ...] | list[str],
    flow_name: str,
    session_factory: Optional[Callable[[], Any]] = None,
) -> None:
    """Run idempotent opt-in Review & Curate handoff for an already-COMPLETED paper."""
    document_id_str = str(document_id)
    session_id = f"batch-{batch_id}-doc-{document_id_str[:8]}"
    try:
        handoff_response = prepare_batch_curation_sessions_sync(
            batch_id=batch_id,
            target_documents=[(batch_doc_id, document_id)],
            runner_user_id=cognito_sub,
            active_groups=tuple(active_groups),
            flow_name=flow_name,
            single_document_request=False,
            session_factory=session_factory or SessionLocal,
            operation="opt_in_curation_handoff",
        )
    except Exception as handoff_exc:
        logger.error(
            "Opt-in Review & Curate handoff failed (%s); preserving completed "
            "file outputs: batch_id=%s, doc_id=%s",
            type(handoff_exc).__name__,
            batch_id,
            document_id_str,
            extra={"sentry_skip_event": True},
        )
        report_runtime_exception(
            sanitized_runtime_error(
                f"Opt-in batch curation handoff failed ({type(handoff_exc).__name__})"
            ),
            component="batch",
            operation="opt_in_curation_handoff",
            context={
                "batch_id": str(batch_id),
                "document_id": document_id_str,
            },
            include_request=False,
        )
        get_batch_broadcaster().publish_sync(
            batch_id,
            _enrich_event_for_batch(
                {
                    "type": "CURATION_HANDOFF_NOTICE",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "details": {
                        "status": "failed",
                        "reason": "Could not prepare a Review & Curate session for this paper.",
                        "document_id": document_id_str,
                    },
                },
                str(batch_id),
                document_id_str,
                session_id,
            ),
        )
        return

    doc_handoff = handoff_response.documents[0] if handoff_response.documents else None
    if handoff_response.prepared_session_ids:
        handoff_event = {
            "type": "CURATION_HANDOFF_READY",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "details": {
                "review_session_ids": list(handoff_response.prepared_session_ids),
                "adapter_keys": list(doc_handoff.adapter_keys if doc_handoff else ()),
                "document_id": document_id_str,
            },
        }
        get_batch_broadcaster().publish_sync(
            batch_id,
            _enrich_event_for_batch(handoff_event, str(batch_id), document_id_str, session_id),
        )
    elif doc_handoff is not None and doc_handoff.status in {"failed", "skipped"} and doc_handoff.reason:
        notice_event = {
            "type": "CURATION_HANDOFF_NOTICE",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "details": {
                "status": doc_handoff.status,
                "reason": doc_handoff.reason,
                "document_id": document_id_str,
            },
        }
        get_batch_broadcaster().publish_sync(
            batch_id,
            _enrich_event_for_batch(notice_event, str(batch_id), document_id_str, session_id),
        )


def _process_single_document(
    batch_id: UUID,
    batch_doc_id: UUID,
    flow: Any,
    cognito_sub: str,
    *,
    stop_signal: _BatchStopSignal,
    lease_owner: Optional[UUID] = None,
    document_id: Optional[UUID] = None,
    position: Optional[int] = None,
    total_documents: Optional[int] = None,
    paper_threads: Optional[PeakThreadTracker] = None,
    session_factory: Optional[Callable[[], Any]] = None,
) -> None:
    """Process a single document in the batch using short-lived DB checkpoints.

    Every DB checkpoint opens and closes its own short-lived session (defaulting
    to ``SessionLocal()`` via ``get_db_session()``) so no DB session or
    connection is ever shared across threads or held across ``asyncio.run(...)``.
    """
    tracker = paper_threads or PeakThreadTracker()

    # Checkpoint 1: Lock batch, verify PENDING (or exit cleanly on SKIPPED),
    # transition PENDING -> PROCESSING, and commit.
    with _checkpoint_session(session_factory) as prep_db:
        prep_batch = prep_db.get(Batch, batch_id)
        if prep_batch is None:
            return
        _require_running_batch(
            prep_db, prep_batch, lock_for_update=True, lease_owner=lease_owner
        )
        prep_doc = prep_db.get(BatchDocument, batch_doc_id)
        if prep_doc is None:
            return
        if prep_doc.status == BatchDocumentStatus.SKIPPED:
            logger.info(
                "Skipping batch document already marked SKIPPED: batch_id=%s, doc_id=%s",
                prep_batch.id,
                prep_doc.document_id,
            )
            return
        if prep_doc.status != BatchDocumentStatus.PENDING:
            logger.info(
                "Skipping batch document no longer PENDING (status=%s): batch_id=%s, doc_id=%s",
                prep_doc.status.value,
                prep_batch.id,
                prep_doc.document_id,
            )
            return

        doc_document_id = document_id or prep_doc.document_id
        document_id_str = str(doc_document_id)
        doc_position = position if position is not None else prep_doc.position
        doc_total = total_documents if total_documents is not None else prep_batch.total_documents
        doc_user_id = prep_batch.user_id
        doc_active_groups = list(prep_batch.active_group_ids or [])
        doc_send_to_curation = getattr(prep_batch, "send_to_curation", False) is True

        logger.info(
            "Processing document: batch_id=%s, doc_id=%s, position=%d/%d",
            batch_id,
            document_id_str,
            doc_position + 1,
            doc_total,
        )

        require_batch_document_status_transition(
            prep_doc.status, BatchDocumentStatus.PROCESSING
        )
        prep_doc.status = BatchDocumentStatus.PROCESSING
        prep_db.commit()

    start_time = time.time()

    try:
        # Checkpoint 1b: Authorize agents and validate persisted selected_file_ids
        # in a short-lived DB session before entering asyncio.run(...).
        with _checkpoint_session(session_factory) as scope_db:
            scope_batch = scope_db.get(Batch, batch_id)
            scope_doc = scope_db.get(BatchDocument, batch_doc_id)
            if scope_batch is None or scope_doc is None:
                return

            _require_running_batch(scope_db, scope_batch, lease_owner=lease_owner)
            if inaccessible_flow_agent_keys(
                scope_db,
                flow.flow_definition or {},
                user_id=doc_user_id,
                active_group_ids=doc_active_groups,
            ):
                raise RuntimeError(
                    "Batch flow contains agents unavailable to its authenticated group snapshot"
                )
            # Validate and lock scope strictly to this document's persisted selected_file_ids.
            # asyncio.run copies this context into the flow's task.
            document_name, selected_scope = _resolve_batch_document_reading_scope(
                scope_db, scope_batch, scope_doc
            )
            from src.lib.document_files.readable import pending_supplements_snapshot_scope

            scope_pending_supplements = _capture_document_pending_supplements(
                scope_db, scope_doc.document_id
            )
            # Re-verify running status immediately before releasing the DB session
            # so cancellation during agent authorization prevents flow start.
            _require_running_batch(scope_db, scope_batch, lease_owner=lease_owner)

        stop_signal.raise_if_stopped()

        # Phase 2: Execute async flow with ZERO DB session held by the processor.
        tracker.sample()
        with (
            reading_scope(selected_scope),
            pending_supplements_snapshot_scope(scope_doc.document_id, scope_pending_supplements),
            paper_run_budget_scope(run_kind="batch"),
        ):
            result = asyncio.run(_run_document_until_cancelled(
                flow=flow,
                document_id=document_id_str,
                document_name=document_name,
                cognito_sub=cognito_sub,
                batch_id=batch_id,
                db_user_id=doc_user_id,
                active_groups=doc_active_groups,
                stop_signal=stop_signal,
            ))
        tracker.sample()
        (
            result_files,
            review_session_ids,
            output_status,
            output_branches,
            set_aside,
            run_trace_id,
        ) = result

        if (
            not result_files
            and not review_session_ids
            and not _has_completed_empty_output(output_status, output_branches)
        ):
            raise BatchFlowExecutionError(
                "The flow finished without a saved file or curation output. Review the flow configuration before trying again."
            )

        processing_time_ms = int((time.time() - start_time) * 1000)

        needs_opt_in_handoff = (
            doc_send_to_curation
            and not review_session_ids
            and not flow_has_curation_handoff(getattr(flow, "flow_definition", None) or {})
        )

        # Checkpoint 2 (Completed): Capture files_read and persist terminal row under FOR UPDATE.
        with _checkpoint_session(session_factory) as done_db:
            files_read = _capture_document_files_read(
                done_db,
                owner_id=cognito_sub,
                trace_id=run_trace_id,
                document_id=document_id_str,
            )
            done_batch = done_db.get(Batch, batch_id)
            if done_batch is None:
                return
            _require_running_batch(
                done_db, done_batch, lock_for_update=True, lease_owner=lease_owner
            )
            done_doc = done_db.get(BatchDocument, batch_doc_id)
            if done_doc is None:
                return
            require_batch_document_status_transition(
                done_doc.status, BatchDocumentStatus.COMPLETED
            )
            done_doc.status = BatchDocumentStatus.COMPLETED
            done_doc.result_files = result_files or None
            done_doc.review_session_ids = review_session_ids or None
            done_doc.output_status = output_status
            done_doc.output_branches = output_branches or None
            done_doc.files_read = files_read
            # A finished paper whose review set records aside keeps the
            # run's summary for the row notice and the read-only viewer;
            # an opted-in paper records pending handoff for crash recovery.
            done_review_details: dict[str, Any] = {}
            if set_aside:
                done_review_details["set_aside"] = set_aside
            if needs_opt_in_handoff:
                done_review_details["curation_handoff"] = {"status": "pending"}
            done_doc.review_details = done_review_details or None
            done_doc.processing_time_ms = processing_time_ms
            done_doc.processed_at = datetime.now(timezone.utc)
            BatchService(done_db).recompute_batch_counters(done_batch)
            done_db.commit()
            logged_result_files = done_doc.result_files

        if needs_opt_in_handoff:
            _run_opt_in_handoff_for_completed_document(
                batch_id=batch_id,
                batch_doc_id=batch_doc_id,
                document_id=doc_document_id,
                cognito_sub=cognito_sub,
                active_groups=doc_active_groups,
                flow_name=flow.name,
                session_factory=session_factory,
            )

        paper_peak = tracker.sample()
        logger.info(
            "Document completed: batch_id=%s, doc_id=%s, time_ms=%d, peak_threads=%d, "
            "thread_count_source=%s, result=%s",
            batch_id,
            document_id_str,
            processing_time_ms,
            paper_peak,
            tracker.source,
            logged_result_files,
            extra={
                "batch_id": str(batch_id),
                "document_id": document_id_str,
                "processing_time_ms": processing_time_ms,
                "peak_threads": paper_peak,
                "thread_count_source": tracker.source,
            },
        )

    except BatchReviewOutcome as outcome:
        processing_time_ms = int((time.time() - start_time) * 1000)
        with _checkpoint_session(session_factory) as review_db:
            files_read = _capture_document_files_read(
                review_db,
                owner_id=cognito_sub,
                trace_id=outcome.trace_id,
                document_id=document_id_str,
            )
            review_batch = review_db.get(Batch, batch_id)
            if review_batch is None:
                return
            _require_running_batch(
                review_db, review_batch, lock_for_update=True, lease_owner=lease_owner
            )
            review_doc = review_db.get(BatchDocument, batch_doc_id)
            if review_doc is None:
                return
            require_batch_document_status_transition(review_doc.status, outcome.status)
            review_doc.status = outcome.status
            review_doc.review_details = outcome.details
            review_doc.error_message = outcome.reason
            review_doc.output_status = "none"
            review_doc.result_files = None
            review_doc.review_session_ids = None
            review_doc.files_read = files_read
            review_doc.processing_time_ms = processing_time_ms
            review_doc.processed_at = datetime.now(timezone.utc)
            BatchService(review_db).recompute_batch_counters(review_batch)
            review_db.commit()

        paper_peak = tracker.sample()
        logger.info(
            "Document finished with review outcome: batch_id=%s, doc_id=%s, status=%s, "
            "time_ms=%d, peak_threads=%d, thread_count_source=%s",
            batch_id,
            document_id_str,
            outcome.status.value,
            processing_time_ms,
            paper_peak,
            tracker.source,
            extra={
                "batch_id": str(batch_id),
                "document_id": document_id_str,
                "status": outcome.status.value,
                "processing_time_ms": processing_time_ms,
                "peak_threads": paper_peak,
                "thread_count_source": tracker.source,
            },
        )
        return
    except BatchProcessingStopped:
        raise
    except Exception as e:
        processing_time_ms = int((time.time() - start_time) * 1000)
        failed_event: Optional[dict[str, Any]] = None
        with _checkpoint_session(session_factory) as fail_db:
            fail_batch = fail_db.get(Batch, batch_id)
            if fail_batch is None:
                raise
            _require_running_batch(
                fail_db, fail_batch, lock_for_update=True, lease_owner=lease_owner
            )
            fail_doc = fail_db.get(BatchDocument, batch_doc_id)
            if fail_doc is None:
                raise
            require_batch_document_status_transition(
                fail_doc.status, BatchDocumentStatus.FAILED
            )
            preserve_saved = (
                paper_run_budget_error(e) is not None
                or bool(getattr(e, "preserve_saved_results", False))
            )
            fail_doc.status = BatchDocumentStatus.FAILED
            if preserve_saved:
                preserved_files = getattr(e, "preserved_result_files", None)
                if preserved_files:
                    fail_doc.result_files = preserved_files
                preserved_sessions = getattr(e, "preserved_review_session_ids", None)
                if preserved_sessions:
                    fail_doc.review_session_ids = preserved_sessions
            else:
                fail_doc.result_files = None
                fail_doc.review_session_ids = None
            fail_doc.output_status = "failed"
            failure_output_branches = getattr(e, "output_branches", None)
            fail_doc.output_branches = (
                failure_output_branches if isinstance(failure_output_branches, list) else None
            )
            fail_doc.error_message = _batch_failure_message(e)
            fail_doc.processing_time_ms = processing_time_ms
            fail_doc.processed_at = datetime.now(timezone.utc)
            BatchService(fail_db).recompute_batch_counters(fail_batch)
            fail_db.commit()
            failed_event = {
                "type": "DOCUMENT_STATUS",
                "batch_id": str(fail_batch.id),
                "document_id": str(fail_doc.document_id),
                "batch_document_id": str(fail_doc.id),
                "position": fail_doc.position,
                "status": BatchDocumentStatus.FAILED.value,
                "selected_file_ids": getattr(fail_doc, "selected_file_ids", None),
                "files_read": getattr(fail_doc, "files_read", None),
                "skip_reason": getattr(fail_doc, "skip_reason", None),
                "result_files": list(fail_doc.result_files or []) if preserve_saved else [],
                "output_status": "failed",
                "output_branches": fail_doc.output_branches or [],
                "review_session_ids": fail_doc.review_session_ids if preserve_saved else None,
                "error_message": fail_doc.error_message,
                "processing_time_ms": processing_time_ms,
                "timestamp": fail_doc.processed_at.isoformat(),
            }

        if failed_event is not None:
            get_batch_broadcaster().publish_sync(batch_id, failed_event)
        paper_peak = tracker.sample()
        logger.info(
            "Document failed: batch_id=%s, doc_id=%s, time_ms=%d, peak_threads=%d, "
            "thread_count_source=%s",
            batch_id,
            document_id_str,
            processing_time_ms,
            paper_peak,
            tracker.source,
            extra={
                "batch_id": str(batch_id),
                "document_id": document_id_str,
                "processing_time_ms": processing_time_ms,
                "peak_threads": paper_peak,
                "thread_count_source": tracker.source,
            },
        )
        raise


async def _run_document_until_cancelled(
    *,
    batch_id: UUID,
    stop_signal: _BatchStopSignal,
    **flow_inputs,
):
    """Run one document's async flow and cancel promptly when the batch stops."""
    document = current_document.get()
    assert document is not None

    loop = asyncio.get_running_loop()
    flow_task: Optional[asyncio.Task[Any]] = None

    def _cancel_flow_task() -> None:
        if flow_task is not None and not flow_task.done():
            flow_task.cancel()

    try:
        stop_signal.raise_if_stopped()
        stop_signal.register_document(document)
        flow_task = asyncio.create_task(
            _execute_flow_for_document(batch_id=str(batch_id), **flow_inputs)
        )
        if not stop_signal.register_loop_wakeup(loop, _cancel_flow_task):
            flow_task.cancel()
            stop_signal.raise_if_stopped()

        try:
            return await flow_task
        except BaseException as error:
            stop_error = stop_signal.stop_exception()
            raised_error = stop_error if stop_error is not None else error
            document.stop()
            if not flow_task.done():
                flow_task.cancel()
            await asyncio.gather(flow_task, return_exceptions=True)
            failure = None if flow_task.cancelled() else flow_task.exception()
            if (
                failure is not None
                and failure is not raised_error
                and not isinstance(failure, BatchReviewOutcome)
                and not getattr(failure, "sentry_already_reported", False)
            ):
                from src.lib.validation_review.audit import report_discarded_task_failure
                report_discarded_task_failure(flow_task, raised_error)
            raise raised_error
    except BaseException:
        document.stop()
        if flow_task is not None and not flow_task.done():
            flow_task.cancel()
            await asyncio.gather(flow_task, return_exceptions=True)
        raise
    finally:
        stop_signal.unregister_loop_wakeup(loop, _cancel_flow_task)
        stop_signal.unregister_document(document)


async def _execute_flow_for_document(
    flow: CurationFlow,
    document_id: str,
    cognito_sub: str,
    batch_id: str,
    active_groups: list[str],
    db_user_id: Optional[int] = None,
    document_name: Optional[str] = None,
) -> tuple[
    list[dict[str, Any]],
    list[str],
    str,
    list[dict[str, Any]],
    dict[str, Any] | None,
    str | None,
]:
    """Execute a flow on a single document and extract batch success outputs.

    All events from the flow execution are published to the BatchEventBroadcaster
    so they can be streamed to the frontend via SSE.

    Args:
        flow: The curation flow to execute
        document_id: Weaviate document UUID
        cognito_sub: Cognito subject (auth_sub) for Weaviate tenant and file output
        batch_id: Batch UUID for session tracking
        active_groups: Authenticated internal-group snapshot from batch creation

    Returns:
        Generated result-file manifests and any review session ids.
    """
    from src.lib.flows.executor import execute_flow
    from src.lib.context import set_current_user_id, set_current_session_id

    # Get the broadcaster for publishing events
    broadcaster = get_batch_broadcaster()
    batch_uuid = UUID(batch_id)

    # Generate unique session ID for this document execution
    session_id = f"batch-{batch_id}-doc-{document_id[:8]}"

    # Set context variables for file output tools (expects Cognito subject)
    set_current_user_id(cognito_sub)
    set_current_session_id(session_id)

    logger.debug(
        "Executing flow '%s' on document %s, session=%s, user=%s",
        flow.name, document_id, session_id, cognito_sub
    )

    result_files: list[dict[str, Any]] = []
    review_session_ids: list[str] = []
    # Handoff readiness is a success-only terminal artifact. Keep it private
    # until FLOW_FINISHED confirms that this execution completed.
    pending_review_session_ids: list[str] = []
    pending_curation_handoff_event: Optional[dict[str, Any]] = None
    flow_output_status: Optional[str] = None
    flow_output_branches: list[dict[str, Any]] = []
    flow_set_aside: Optional[dict[str, Any]] = None
    flow_failure_message: Optional[str] = None
    flow_failure_already_reported = False
    flow_failure_event_seen = False
    flow_budget_exceeded = False
    run_trace_id: Optional[str] = None
    review_outcome = None
    from src.lib.validation_history.store import HistoryScope
    from src.lib.validation_review import admission
    review_parent = await asyncio.to_thread(admission.create_scope,
        HistoryScope(cognito_sub, document_id, session_id), operation_id="batch:" + batch_id,
        kind="discovered_batch", targets=0, episodes=0)

    try:
        # Execute the flow and collect events inside explicit aclosing() so
        # generator teardown always runs within this task's reading_scope.
        async with aclosing(
            execute_flow(
                flow=flow,
                user_id=cognito_sub,  # Cognito subject ID for Weaviate tenant
                session_id=session_id,
                db_user_id=db_user_id,
                document_id=document_id,
                document_name=document_name,
                user_query=None,  # Use task_instructions from flow
                active_groups=active_groups,
                flow_run_id=batch_id,
                review_parent_scope_id=review_parent,
            )
        ) as flow_events:
            async for event in flow_events:
                event_type = event.get("type", "")
                if event_type == "RUN_STARTED":
                    # Keep the same trace object (including its sequence counter)
                    # after the streamed runner clears its task-local context.
                    document = current_document.get()
                    assert document is not None
                    document.trace_run = get_current_extraction_trace_run()
                    raw_trace_id = (event.get("data") or {}).get("trace_id")
                    if isinstance(raw_trace_id, str) and raw_trace_id.strip():
                        run_trace_id = raw_trace_id.strip()

                # Look for file output in FILE_READY events
                # The runner emits FILE_READY when file output tools produce FileInfo
                if event_type == "FILE_READY":
                    file_ready_details: Any = event.get("details")
                    if not isinstance(file_ready_details, dict):
                        raise BatchFlowExecutionError(
                            "FILE_READY event did not provide a canonical result-file payload"
                        )

                    download_url = file_ready_details.get("download_url")
                    file_id = file_ready_details.get("file_id")
                    filename = file_ready_details.get("filename")

                    if not (download_url and file_id and filename):
                        raise BatchFlowExecutionError(
                            "FILE_READY event is missing required canonical fields: "
                            "file_id, filename, and download_url"
                        )

                    # GUARDRAIL: Validate file ownership before capturing
                    # This prevents cross-user file leakage even if event routing has bugs
                    # (defense-in-depth for KANBAN-935 race condition fix)
                    if _validate_file_ownership(file_id, cognito_sub):
                        result_file = {
                            key: file_ready_details[key]
                            for key in (
                                "file_id",
                                "filename",
                                "download_url",
                                "format",
                                "formatter_node_id",
                                "source_node_id",
                                "source_node_ids",
                                "formatter_label",
                                "source_label",
                                "source_labels",
                                "source_extraction_result_ids",
                                "source_keys",
                                "source_envelope_ids",
                                "set_aside",
                            )
                            if file_ready_details.get(key) is not None
                        }
                        result_files.append(result_file)
                        enriched_event = _enrich_event_for_batch(event, batch_id, document_id, session_id)
                        broadcaster.publish_sync(batch_uuid, enriched_event)
                        logger.info(
                            "Found file output in flow: %s (filename: %s)",
                            download_url,
                            file_ready_details.get("filename")
                        )
                    else:
                        logger.warning(
                            "FILE_READY event ignored - file %s not owned by user %s "
                            "(possible race condition or event routing bug)",
                            file_id, cognito_sub,
                            extra={"sentry_skip_event": True},
                        )
                    continue

                if event_type == "FLOW_FINISHED":
                    finished_data = event.get("data", {}) or {}
                    if finished_data.get("status") in {"review_pending", "review_exhausted", "interrupted"}:
                        review_outcome = BatchReviewOutcome(
                            finished_data["status"],
                            finished_data.get("review_reason") or "Review remains incomplete",
                            finished_data.get("review_details") or {},
                            trace_id=run_trace_id,
                        )
                    raw_output_status = finished_data.get("output_status")
                    if (
                        finished_data.get("status") == "completed"
                        and raw_output_status in {"complete", "partial", "none"}
                    ):
                        flow_output_status = raw_output_status
                    if finished_data.get("status") == "completed":
                        flow_set_aside = finished_data.get("set_aside")
                    raw_output_branches = finished_data.get("output_branches")
                    if isinstance(raw_output_branches, list):
                        flow_output_branches = [
                            dict(branch)
                            for branch in raw_output_branches
                            if isinstance(branch, dict)
                        ]
                    if finished_data.get("error_type") == "PaperRunBudgetExceededError":
                        flow_budget_exceeded = True
                        raw_preserved_sessions = finished_data.get("review_session_ids")
                        if isinstance(raw_preserved_sessions, list) and not review_session_ids:
                            review_session_ids = [
                                str(sid) for sid in raw_preserved_sessions if str(sid).strip()
                            ]
                    if finished_data.get("status") == "failed" and not flow_failure_message:
                        flow_failure_message = str(
                            finished_data.get("failure_reason")
                            or "Flow execution failed."
                        )
                    if (
                        finished_data.get("status") == "completed"
                        and not flow_failure_message
                        and pending_curation_handoff_event is not None
                    ):
                        review_session_ids = pending_review_session_ids
                        broadcaster.publish_sync(
                            batch_uuid,
                            pending_curation_handoff_event,
                        )
                        pending_curation_handoff_event = None

                if event_type == "CURATION_HANDOFF_READY":
                    handoff_details: Any = event.get("details")
                    if isinstance(handoff_details, dict):
                        raw_review_session_ids = handoff_details.get("review_session_ids")
                        pending_review_session_ids = (
                            [
                                str(review_session_id)
                                for review_session_id in raw_review_session_ids
                                if str(review_session_id).strip()
                            ]
                            if isinstance(raw_review_session_ids, list)
                            else []
                        )
                        pending_curation_handoff_event = _enrich_event_for_batch(
                            event,
                            batch_id,
                            document_id,
                            session_id,
                        )
                    continue

                # Enrich/publish non-file events with batch context for frontend streaming.
                enriched_event = _enrich_event_for_batch(event, batch_id, document_id, session_id)
                broadcaster.publish_sync(batch_uuid, enriched_event)
                if event_type in {"FLOW_ERROR", "RUN_ERROR"}:
                    raw_details = event.get("details")
                    raw_data = event.get("data")
                    failure_details: Dict[str, Any] = (
                        raw_details if isinstance(raw_details, dict) else {}
                    )
                    data: Dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                    flow_failure_message = (
                        failure_details.get("message")
                        or failure_details.get("error")
                        or data.get("message")
                        or data.get("error")
                        or event.get("message")
                        or "Flow execution failed."
                    )
                    if (
                        failure_details.get("error_type") == "PaperRunBudgetExceededError"
                        or data.get("error_type") == "PaperRunBudgetExceededError"
                        or failure_details.get("failure_category") == "paper_run_budget_exceeded"
                        or data.get("failure_category") == "paper_run_budget_exceeded"
                    ):
                        flow_budget_exceeded = True
                    if not flow_failure_event_seen:
                        flow_failure_already_reported = FlowRunOutcome.failure_reported_upstream(event)
                        flow_failure_event_seen = True

                # Log supervisor completion for debugging
                if event_type == "SUPERVISOR_COMPLETE":
                    logger.debug(
                        "Flow supervisor complete for document %s",
                        document_id
                    )

    except asyncio.CancelledError as cancel_exc:
        budget_exc = paper_run_budget_error(cancel_exc)
        if budget_exc is None:
            raise
        report_paper_run_budget_exceeded(budget_exc, run_kind="batch")
        error_event = {
            "type": "BATCH_DOCUMENT_ERROR",
            "batch_id": batch_id,
            "document_id": document_id,
            "session_id": session_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "details": {"error": _batch_failure_message(budget_exc)},
        }
        broadcaster.publish_sync(batch_uuid, error_event)
        preserved_sessions = review_session_ids or pending_review_session_ids
        raise BatchFlowExecutionError(
            budget_exc.curator_message,
            sentry_already_reported=True,
            output_branches=flow_output_branches,
            preserve_saved_results=True,
            preserved_result_files=result_files or None,
            preserved_review_session_ids=preserved_sessions or None,
        ) from budget_exc
    except Exception as e:
        budget_exc = paper_run_budget_error(e)
        if budget_exc is not None:
            report_paper_run_budget_exceeded(budget_exc, run_kind="batch")
        db_error = _find_sqlalchemy_error(e)
        if db_error is not None:
            logger.error(
                "Flow execution failed with database error for document %s (%s)",
                document_id,
                type(db_error).__name__,
                extra={"sentry_skip_event": True},
            )
        else:
            logger.error(
                "Flow execution failed for document %s: %s",
                document_id,
                str(e),
                extra={"sentry_skip_event": True},
            )
        # Publish error event before re-raising
        error_event = {
            "type": "BATCH_DOCUMENT_ERROR",
            "batch_id": batch_id,
            "document_id": document_id,
            "session_id": session_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "details": {"error": _batch_failure_message(e)},
        }
        broadcaster.publish_sync(batch_uuid, error_event)
        if budget_exc is not None:
            preserved_sessions = review_session_ids or pending_review_session_ids
            raise BatchFlowExecutionError(
                budget_exc.curator_message,
                sentry_already_reported=True,
                output_branches=flow_output_branches,
                preserve_saved_results=True,
                preserved_result_files=result_files or None,
                preserved_review_session_ids=preserved_sessions or None,
            ) from budget_exc
        raise

    if review_outcome is not None:
        raise review_outcome
    if flow_failure_message:
        # A late flow error invalidates any earlier output event; do not return
        # a partial file or review handoff as a successful batch document.
        # For paper-run budget stops, mark FAILED while preserving earlier saved work.
        preserved_sessions = review_session_ids or pending_review_session_ids
        raise BatchFlowExecutionError(
            flow_failure_message,
            sentry_already_reported=flow_failure_already_reported,
            output_branches=flow_output_branches,
            preserve_saved_results=flow_budget_exceeded,
            preserved_result_files=result_files if flow_budget_exceeded else None,
            preserved_review_session_ids=preserved_sessions if flow_budget_exceeded else None,
        )

    if (
        not result_files
        and not review_session_ids
        and not _has_completed_empty_output(flow_output_status, flow_output_branches)
    ):
        logger.warning(
            "No batch success output found from flow '%s' for document %s",
            flow.name, document_id
        )

    resolved_output_status = flow_output_status or (
        "complete" if result_files or review_session_ids else "none"
    )
    return (
        result_files,
        review_session_ids,
        resolved_output_status,
        flow_output_branches,
        flow_set_aside,
        run_trace_id,
    )


def _enrich_event_for_batch(
    event: Dict[str, Any],
    batch_id: str,
    document_id: str,
    session_id: str,
) -> Dict[str, Any]:
    """Enrich an event with batch context for the frontend.

    The frontend audit panel expects certain fields to be present.
    This function adds batch-specific context while preserving
    all original event data.

    Args:
        event: Original event from flow executor
        batch_id: Batch UUID string
        document_id: Document UUID string
        session_id: Session ID string

    Returns:
        Enriched event dict
    """
    # Start with a sanitized copy of the original event.
    # Keep backend-only payloads (e.g., internal tool output) out of SSE events.
    enriched = {
        key: value
        for key, value in event.items()
        if key not in _BACKEND_ONLY_EVENT_FIELDS
    }

    # Add batch context
    enriched["batch_id"] = batch_id
    enriched["document_id"] = document_id
    enriched["session_id"] = session_id

    # Flatten 'data' field if present (matches chat.py pattern)
    if "data" in event:
        for key, value in event["data"].items():
            if key not in enriched:
                enriched[key] = value

    return enriched
