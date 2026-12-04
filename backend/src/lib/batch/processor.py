"""Batch processing background task implementation.

Processes documents sequentially using the selected flow, persisting
state after each document for crash recovery. Supports cancellation.

Architecture:
    BackgroundTasks runs synchronous functions in a thread pool.
    We use asyncio.run() to execute the async flow executor from
    within the synchronous task. Each document gets its own asyncio
    event loop iteration.

    Events from the flow executor are published to the BatchEventBroadcaster,
    which allows the SSE endpoint to stream them to the frontend in real-time.
"""
import asyncio
import logging
import threading
import time
from contextlib import aclosing, contextmanager
from datetime import datetime, timezone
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
from src.lib.observability.background_tasks import report_background_task_exception
from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
from src.lib.flows.outcome import FlowRunOutcome
from src.lib.agent_studio.agent_service import inaccessible_flow_agent_keys
from src.lib.openai_agents.config import (
    get_batch_cancel_poll_interval_seconds,
    get_batch_worker_heartbeat_seconds,
    get_batch_worker_lease_seconds,
)
from src.lib.openai_agents.extraction_trace_events import get_current_extraction_trace_run, use_extraction_trace_run
from .cancellation import current_document, document_cancellation_scope
from .events import get_batch_broadcaster
from .service import BatchService
from .status import require_batch_document_status_transition

from src.lib.openai_agents.curator_errors import classify_failure

logger = logging.getLogger(__name__)
_BACKEND_ONLY_EVENT_FIELDS = {"internal"}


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
    ) -> None:
        super().__init__(message)
        self.sentry_already_reported = sentry_already_reported
        self.output_branches = list(output_branches or [])


class BatchSelectedFileUnavailableError(BatchFlowExecutionError):
    """Raised when a batch document's selected file is missing or no longer ready."""


def _batch_failure_message(error: Exception) -> str:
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
        now = datetime.now(timezone.utc)
        if batch.lease_owner != lease_owner or (
            batch.lease_expires_at is None or batch.lease_expires_at <= now
        ):
            raise BatchProcessingStopped(f"Batch {batch.id} worker lease is no longer owned")


@contextmanager
def _maintain_batch_lease(batch_id: UUID, lease_owner: UUID):
    """Heartbeat a durable worker lease while document flow work is running."""
    stopped = threading.Event()
    lease_seconds = get_batch_worker_lease_seconds()
    heartbeat_seconds = get_batch_worker_heartbeat_seconds()

    def heartbeat() -> None:
        while not stopped.wait(heartbeat_seconds):
            try:
                with get_db_session() as heartbeat_db:
                    if not BatchService(heartbeat_db).heartbeat_batch_lease(
                        batch_id,
                        lease_owner,
                        lease_seconds,
                    ):
                        logger.info(
                            "Batch lease heartbeat lost ownership: batch_id=%s", batch_id
                        )
                        return
            except Exception:
                logger.warning(
                    "Batch lease heartbeat failed; renewal will retry on the next interval: "
                    "batch_id=%s",
                    batch_id,
                    exc_info=True,
                )

    thread = threading.Thread(
        target=heartbeat,
        name=f"batch-lease-{batch_id}",
        daemon=True,
    )
    thread.start()
    try:
        yield
    finally:
        stopped.set()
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
                    file_id
                )
                return False

            if file_record.curator_id != expected_curator_id:
                logger.warning(
                    "File ownership mismatch: file %s owned by %s, expected %s "
                    "(possible race condition or event routing bug)",
                    file_id, file_record.curator_id, expected_curator_id
                )
                return False

            return True
        finally:
            db.close()
    except Exception as e:
        logger.error("Error validating file ownership: %s", e)
        # Fail closed - do not trust file ownership when validation cannot run.
        return False


@contextmanager
def get_db_session():
    """Create a database session for background tasks."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def process_batch_task(batch_id: UUID) -> None:
    """Background task to process all documents in a batch.

    This function runs in a thread pool via FastAPI's BackgroundTasks.
    It creates its own database session to avoid threading issues.

    Args:
        batch_id: UUID of the batch to process
    """
    logger.info("Starting batch processing: batch_id=%s", batch_id)

    with get_db_session() as db:
        service = BatchService(db)
        lease_owner = uuid4()
        batch = service.claim_recoverable_batch(
            batch_id,
            lease_owner,
            get_batch_worker_lease_seconds(),
        )
        if not batch:
            logger.info(
                "Batch claim skipped because it is not recoverable or another worker owns it: batch_id=%s",
                batch_id,
            )
            return

        with _maintain_batch_lease(batch_id, lease_owner):
            _process_claimed_batch(db, service, batch, lease_owner)


def _process_claimed_batch(
    db: Session,
    service: BatchService,
    batch: Batch,
    lease_owner: UUID,
) -> None:
    """Process only pending documents under an already-acquired durable lease."""
    batch_id = batch.id
    flow = db.query(CurationFlow).filter(CurationFlow.id == batch.flow_id).first()
    if not flow:
        logger.error("Flow not found: flow_id=%s, batch_id=%s", batch.flow_id, batch_id)
        if not service.cancel_running_batch_for_lease(batch_id, lease_owner):
            logger.info(
                "Skipping missing-flow cancellation after lease loss: batch_id=%s",
                batch_id,
            )
        return

    user = db.query(User).filter(User.id == batch.user_id).first()
    if not user or not user.auth_sub:
        logger.error("User not found or missing auth_sub: user_id=%s, batch_id=%s", batch.user_id, batch_id)
        if not service.cancel_running_batch_for_lease(batch_id, lease_owner):
            logger.info(
                "Skipping missing-user cancellation after lease loss: batch_id=%s",
                batch_id,
            )
        return
    cognito_sub = user.auth_sub

    logger.info("Batch lease acquired: batch_id=%s, flow=%s", batch_id, flow.name)

    for batch_doc in batch.documents:
        if batch_doc.status != BatchDocumentStatus.PENDING:
            continue
        with document_cancellation_scope() as document:
            try:
                _process_claimed_document(db, service, batch, batch_doc, flow, cognito_sub, lease_owner)
            except BatchProcessingStopped as stopped:
                db.rollback()
                if isinstance(stopped, BatchCancelled):
                    # asyncio.run has joined the document loop and executor. Any
                    # in-progress admission committed before reconciliation reads it.
                    from src.lib.validation_review import flow_steps
                    with use_extraction_trace_run(document.trace_run):
                        flow_steps.interrupt_batch_document(
                            run_id=str(batch_id), document_id=str(batch_doc.document_id), owner_id=cognito_sub,
                        )
                logger.info("Batch processing stopped: %s", stopped)
                break

    if service.complete_running_batch(batch_id, lease_owner):
        logger.info(
            "Batch completed: batch_id=%s, completed=%d, failed=%d, skipped=%d",
            batch_id, batch.completed_documents, batch.failed_documents, batch.skipped_documents,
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
    db: Session, service: BatchService, batch: Batch, batch_doc: BatchDocument,
    flow: CurationFlow, cognito_sub: str, lease_owner: UUID,
) -> None:
    batch_id = batch.id
    batch_doc_id = batch_doc.id
    document_id = batch_doc.document_id
    try:
        _require_running_batch(db, batch, lease_owner=lease_owner)
        _process_single_document(db, batch, batch_doc, flow, cognito_sub, lease_owner=lease_owner)
    except BatchProcessingStopped:
        raise
    except Exception as error:
        db.rollback()
        _report_document_failure(error, batch_id, batch_doc_id, document_id)
        try:
            batch = db.get(Batch, batch_id)
            batch_doc = db.get(BatchDocument, batch_doc_id)
            if not batch or not batch_doc:
                return
            _require_running_batch(db, batch, lock_for_update=True, lease_owner=lease_owner)
            if batch_doc.status != BatchDocumentStatus.FAILED:
                require_batch_document_status_transition(batch_doc.status, BatchDocumentStatus.FAILED)
                batch_doc.status = BatchDocumentStatus.FAILED
                batch_doc.error_message = _batch_failure_message(error)
                batch_doc.processed_at = datetime.now(timezone.utc)
                service.recompute_batch_counters(batch)
                db.commit()
        except BatchProcessingStopped:
            db.rollback()
            raise
        except SQLAlchemyError as db_error:
            db.rollback()
            _report_document_failure(db_error, batch_id, batch_doc_id, document_id)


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
    if getattr(error, "sentry_already_reported", False):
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
    batch_id: Optional[UUID] = None,
) -> Optional[list[dict[str, Any]]]:
    """Resolve persisted files_read metadata without overriding saved document outcomes."""
    if not trace_id:
        return None
    try:
        return files_read_for_result(
            db,
            owner_id=owner_id,
            run_id=trace_id,
            document_id=document_id,
            invocation_ids=None,
        )
    except Exception as exc:
        db.rollback()
        logger.warning(
            "Could not resolve files_read for batch document (%s): batch_id=%s, doc_id=%s",
            type(exc).__name__,
            batch_id,
            document_id,
            extra={"sentry_skip_event": True},
        )
        report_runtime_exception(
            sanitized_runtime_error(
                f"Batch files_read capture failed ({type(exc).__name__})"
            ),
            component="batch",
            operation="capture_files_read",
            level="warning",
            include_request=False,
        )
        return None


def _process_single_document(
    db: Session,
    batch: Batch,
    batch_doc: BatchDocument,
    flow: CurationFlow,
    cognito_sub: str,
    *,
    lease_owner: Optional[UUID] = None,
) -> None:
    """Process a single document in the batch.

    Args:
        db: Database session
        batch: Parent Batch object
        batch_doc: BatchDocument to process
        flow: CurationFlow to execute
        cognito_sub: Cognito subject (auth_sub) for the user
    """
    logger.info(
        "Processing document: batch_id=%s, doc_id=%s, position=%d/%d",
        batch.id, batch_doc.document_id, batch_doc.position + 1, batch.total_documents
    )

    # Check cancellation immediately before each document-side state change.
    _require_running_batch(
        db, batch, lock_for_update=True, lease_owner=lease_owner
    )
    require_batch_document_status_transition(
        batch_doc.status, BatchDocumentStatus.PROCESSING
    )
    batch_doc.status = BatchDocumentStatus.PROCESSING
    db.commit()

    start_time = time.time()

    try:
        _require_running_batch(db, batch, lease_owner=lease_owner)
        if inaccessible_flow_agent_keys(
            db,
            flow.flow_definition or {},
            user_id=batch.user_id,
            active_group_ids=batch.active_group_ids,
        ):
            raise RuntimeError("Batch flow contains agents unavailable to its authenticated group snapshot")
        # Validate and lock scope strictly to this document's persisted selected_file_ids.
        # asyncio.run copies this context into the flow's task.
        document_name, selected_scope = _resolve_batch_document_reading_scope(
            db, batch, batch_doc
        )

        with reading_scope(selected_scope):
            result = asyncio.run(_run_document_until_cancelled(
                flow=flow,
                document_id=str(batch_doc.document_id),
                document_name=document_name,
                cognito_sub=cognito_sub,
                batch_id=batch.id,
                db_user_id=batch.user_id,
                active_groups=batch.active_group_ids,
            ))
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
            raise BatchFlowExecutionError("The flow finished without a saved file or curation output. Review the flow configuration before trying again.")

        # Calculate processing time
        processing_time_ms = int((time.time() - start_time) * 1000)

        files_read = _capture_document_files_read(
            db,
            owner_id=cognito_sub,
            trace_id=run_trace_id,
            document_id=str(batch_doc.document_id),
            batch_id=batch.id,
        )
        _require_running_batch(
            db, batch, lock_for_update=True, lease_owner=lease_owner
        )
        require_batch_document_status_transition(
            batch_doc.status, BatchDocumentStatus.COMPLETED
        )
        batch_doc.status = BatchDocumentStatus.COMPLETED
        batch_doc.result_files = result_files or None
        batch_doc.review_session_ids = review_session_ids or None
        batch_doc.output_status = output_status
        batch_doc.output_branches = output_branches or None
        batch_doc.files_read = files_read
        # A finished paper whose review set records aside keeps the
        # run's summary for the row notice and the read-only viewer.
        batch_doc.review_details = {"set_aside": set_aside} if set_aside else None
        batch_doc.processing_time_ms = processing_time_ms
        batch_doc.processed_at = datetime.now(timezone.utc)
        BatchService(db).recompute_batch_counters(batch)
        db.commit()

        logger.info(
            "Document completed: batch_id=%s, doc_id=%s, time_ms=%d, result=%s",
            batch.id, batch_doc.document_id, processing_time_ms, batch_doc.result_files
        )

    except BatchReviewOutcome as outcome:
        db.rollback()
        files_read = _capture_document_files_read(
            db,
            owner_id=cognito_sub,
            trace_id=outcome.trace_id,
            document_id=str(batch_doc.document_id),
            batch_id=batch.id,
        )
        _require_running_batch(db, batch, lock_for_update=True, lease_owner=lease_owner)
        db.refresh(batch_doc)
        require_batch_document_status_transition(batch_doc.status, outcome.status)
        batch_doc.status = outcome.status
        batch_doc.review_details = outcome.details
        batch_doc.error_message = outcome.reason
        batch_doc.output_status = "none"
        batch_doc.result_files = None
        batch_doc.review_session_ids = None
        batch_doc.files_read = files_read
        batch_doc.processing_time_ms = int((time.time() - start_time) * 1000)
        batch_doc.processed_at = datetime.now(timezone.utc)
        BatchService(db).recompute_batch_counters(batch)
        db.commit()
        return
    except BatchProcessingStopped:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        _require_running_batch(
            db, batch, lock_for_update=True, lease_owner=lease_owner
        )
        db.refresh(batch_doc)
        processing_time_ms = int((time.time() - start_time) * 1000)
        require_batch_document_status_transition(
            batch_doc.status, BatchDocumentStatus.FAILED
        )
        batch_doc.status = BatchDocumentStatus.FAILED
        batch_doc.result_files = None
        batch_doc.output_status = "failed"
        failure_output_branches = getattr(e, "output_branches", None)
        batch_doc.output_branches = (
            failure_output_branches if isinstance(failure_output_branches, list) else None
        )
        batch_doc.review_session_ids = None
        batch_doc.error_message = _batch_failure_message(e)
        batch_doc.processing_time_ms = processing_time_ms
        batch_doc.processed_at = datetime.now(timezone.utc)
        BatchService(db).recompute_batch_counters(batch)
        db.commit()
        get_batch_broadcaster().publish_sync(
            batch.id,
            {
                "type": "DOCUMENT_STATUS",
                "batch_id": str(batch.id),
                "document_id": str(batch_doc.document_id),
                "batch_document_id": str(batch_doc.id),
                "position": batch_doc.position,
                "status": BatchDocumentStatus.FAILED.value,
                "selected_file_ids": getattr(batch_doc, "selected_file_ids", None),
                "files_read": getattr(batch_doc, "files_read", None),
                "skip_reason": getattr(batch_doc, "skip_reason", None),
                "result_files": [],
                "output_status": "failed",
                "output_branches": batch_doc.output_branches or [],
                "review_session_ids": None,
                "error_message": batch_doc.error_message,
                "processing_time_ms": processing_time_ms,
                "timestamp": batch_doc.processed_at.isoformat(),
            },
        )
        raise


async def _run_document_until_cancelled(*, batch_id: UUID, **flow_inputs):
    """Watch the committed batch row even while a provider is silent."""
    interval = get_batch_cancel_poll_interval_seconds()

    def cancelled():
        with get_db_session() as db:
            return BatchService(db).is_batch_cancelled(batch_id)

    document = current_document.get()
    assert document is not None
    if await asyncio.to_thread(cancelled):
        raise BatchCancelled(f"Batch {batch_id} was cancelled")
    flow_task = asyncio.create_task(_execute_flow_for_document(batch_id=str(batch_id), **flow_inputs))

    try:
        while True:
            done, _ = await asyncio.wait((flow_task,), timeout=interval)
            if done:
                break
            if await asyncio.to_thread(cancelled):
                raise BatchCancelled(f"Batch {batch_id} was cancelled")
    except BaseException as error:
        document.stop()
        if not flow_task.done():
            flow_task.cancel()
        await asyncio.gather(flow_task, return_exceptions=True)
        failure = None if flow_task.cancelled() else flow_task.exception()
        if not isinstance(failure, BatchReviewOutcome) and not getattr(failure, "sentry_already_reported", False):
            from src.lib.validation_review.audit import report_discarded_task_failure
            report_discarded_task_failure(flow_task, error)
        raise
    return flow_task.result()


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
                            file_id, cognito_sub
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
                    if not flow_failure_event_seen:
                        flow_failure_already_reported = FlowRunOutcome.failure_reported_upstream(event)
                        flow_failure_event_seen = True

                # Log supervisor completion for debugging
                if event_type == "SUPERVISOR_COMPLETE":
                    logger.debug(
                        "Flow supervisor complete for document %s",
                        document_id
                    )

    except Exception as e:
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
        raise

    if review_outcome is not None:
        raise review_outcome
    if flow_failure_message:
        # A late flow error invalidates any earlier output event; do not return
        # a partial file or review handoff as a successful batch document.
        raise BatchFlowExecutionError(
            flow_failure_message,
            sentry_already_reported=flow_failure_already_reported,
            output_branches=flow_output_branches,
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
