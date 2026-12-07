"""Runtime service for upload execution orchestration."""

# Runtime/provider boundaries deliberately catch failures to persist terminal state.
# ruff: noqa: BLE001

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import math
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
import time
from datetime import datetime, timezone
from typing import Any, Protocol

from fastapi import BackgroundTasks
from src.lib.observability import runtime
from src.lib.observability.cost_context import costed_document_processing
from src.lib.document_sources.file_reasons import FileReason
from src.lib.document_sources.import_selection import (
    aggregate_conversion_metadata,
    conversion_page_provenance_status,
    log_provider_conversion_details,
)
from src.lib.document_sources.ingestion import (
    DocumentSourceIngestionError,
    DocumentSourceMarkdownValidatorUnavailable,
    MARKDOWN_VALIDATOR_UNAVAILABLE_MESSAGE,
    ProviderMarkdownIngestionRequest,
    ingest_provider_markdown_document,
)
from src.lib.document_sources.main_text import select_preferred_main_text_artifact
from src.lib.document_sources.models import (
    DocumentSourceAccessDenied,
    DocumentSourceArtifactNotFound,
    DocumentSourceArtifactTooLarge,
    DocumentSourceError,
    DocumentSourceLoginExpired,
    DocumentSourceProvider,
    ProviderBearerKind,
    SourceArtifact,
    SourceConversionResult,
    SourceConversionStatus,
    SourceReference,
)
from src.lib.document_sources.registry import (
    get_configured_document_source_provider,
    get_document_source_provider_metadata,
)
from src.lib.exceptions import PDFCancellationError
from src.lib.observability.background_tasks import (
    add_observed_background_task,
    report_background_task_exception,
)
from src.lib.openai_agents.config import (
    get_document_main_max_converted_text_bytes,
    get_document_source_import_timeout_seconds,
    get_document_source_listing_max_failed_reads,
    get_document_source_poll_interval_seconds,
    get_document_source_request_timeout_seconds,
)
from src.lib.pipeline.orchestrator import DocumentPipelineOrchestrator, ProcessingResult
from src.lib.pipeline.processing_receipt import PDF_PROCESSING_RECEIPT_KEY, PDFProcessingReceipt
from src.lib.pipeline.tracker import PipelineTracker
from src.lib.weaviate_client.documents import update_document_status_detailed
from src.lib.weaviate_helpers import get_connection
from src.models.document import ProcessingStatus
from src.models.pipeline import ProcessingStage
from src.models.sql.pdf_processing_job import PdfJobStatus, PdfProcessingJob
from src.services.processing_status_policy import TERMINAL_PDF_JOB_STATUSES

from src.lib.document_sources.supplement_plan import SupplementPlan

from . import service as pdf_job_service

logger = logging.getLogger(__name__)

_NON_PENDING_JOB_STATUSES = {
    PdfJobStatus.RUNNING.value,
    PdfJobStatus.CANCEL_REQUESTED.value,
    PdfJobStatus.COMPLETED.value,
    PdfJobStatus.FAILED.value,
    PdfJobStatus.CANCELLED.value,
}


def _report_secondary_failure(message: str, *, operation: str, context: dict[str, str]) -> None:
    """Report a discarded failure without interrupting the job that owns the outcome."""
    logger.warning(message, extra={"sentry_skip_event": True})
    try:
        runtime.report_runtime_exception(
            runtime.sanitized_runtime_error(message),
            component="pdf_jobs",
            operation=operation,
            context=context,
            include_request=False,
        )
    except Exception:
        logger.warning("Could not report %s", operation, extra={"sentry_skip_event": True})


async def _sync_failed_index_status(document_id: str, user_id: str) -> None:
    try:
        result = await update_document_status_detailed(
            document_id,
            user_id,
            processing_status=ProcessingStatus.FAILED.value,
            caller_reports_failure=True,
        )
        if result["success"] is True:
            return
        context = {"failure_kind": "write_rejected"}
    except Exception as exc:
        context = {"exception_type": type(exc).__name__}
    _report_secondary_failure(
        "Failed to reconcile document index status",
        operation="upload_index_status_reconciliation_failed",
        context=context,
    )


async def _close_provider(provider: DocumentSourceProvider, *, operation: str) -> None:
    try:
        await provider.aclose()
    except Exception as exc:
        _report_secondary_failure(
            "Document-source provider close failed",
            operation=operation,
            context={"exception_type": type(exc).__name__},
        )


async def _fail_main_file(document_id: str, *, error_message: str) -> None:
    """Record that the paper's main file failed to import."""
    from src.lib.document_files.service import main_file_id, mark_file_failed

    file_id = await asyncio.to_thread(main_file_id, document_id)
    await asyncio.to_thread(mark_file_failed, file_id, error_message=error_message)

class _ProviderMainMarkdownAccessDenied(DocumentSourceAccessDenied):
    """Internal signal that only the selected main Markdown was forbidden."""


class UploadPipelineOrchestrator(Protocol):
    """Typed pipeline surface consumed by upload execution."""

    async def process_pdf_document(
        self,
        *,
        file_path: Path,
        document_id: str,
        user_id: str,
        validate_first: bool,
        cancel_requested_callback: Callable[[], Awaitable[bool]],
        process_id_callback: Callable[[str], Awaitable[None]],
    ) -> ProcessingResult: ...


class JobAwarePipelineTracker:
    """Tracker proxy that mirrors in-memory pipeline progress into durable job rows."""

    def __init__(self, base_tracker: PipelineTracker, job_id: str):
        self.base_tracker = base_tracker
        self.job_id = job_id

    async def track_pipeline_progress(
        self,
        document_id: str,
        stage: ProcessingStage,
        progress_percentage: int | None = None,
        message: str | None = None,
    ):
        stage_value = stage.value if isinstance(stage, ProcessingStage) else str(stage)

        if (
            pdf_job_service.is_cancel_requested(job_id=self.job_id)
            and stage_value not in {ProcessingStage.FAILED.value, ProcessingStage.COMPLETED.value}
        ):
            raise PDFCancellationError("Processing cancelled by user request")

        status = await self.base_tracker.track_pipeline_progress(
            document_id=document_id,
            stage=stage,
            progress_percentage=progress_percentage,
            message=message,
        )

        if stage_value == ProcessingStage.FAILED.value:
            if pdf_job_service.is_cancel_requested(job_id=self.job_id):
                pdf_job_service.update_progress(
                    job_id=self.job_id,
                    stage=PdfJobStatus.CANCEL_REQUESTED.value,
                    progress_percentage=progress_percentage,
                    message=message or "Cancellation requested",
                    status=PdfJobStatus.CANCEL_REQUESTED.value,
                )
        elif stage_value != ProcessingStage.COMPLETED.value:
            pdf_job_service.update_progress(
                job_id=self.job_id,
                stage=stage_value,
                progress_percentage=progress_percentage,
                message=message,
                status=PdfJobStatus.RUNNING.value,
            )

        return status

    async def get_pipeline_status(self, document_id: str):
        return await self.base_tracker.get_pipeline_status(document_id)

    async def handle_pipeline_failure(
        self,
        document_id: str,
        error: Exception,
        stage: ProcessingStage | None = None,
        *,
        sentry_reported: bool = False,
    ):
        return await self.base_tracker.handle_pipeline_failure(
            document_id,
            error,
            stage,
            sentry_reported=sentry_reported,
        )


@dataclass(frozen=True)
class UploadExecutionRequest:
    """Context needed to execute upload processing in the background."""

    document_id: str
    job_id: str
    user_id: str
    file_path: Path
    # The supplements to add once the paper is ready (KANBAN-1976 / ALL-1460, P7b).
    supplements: SupplementPlan | None = None
    login_expires_at: float | None = None


@dataclass(frozen=True)
class ProviderMarkdownExecutionRequest:
    """Context needed to ingest provider-converted Markdown in the background."""

    document_id: str
    job_id: str
    user_id: str
    owner_user_id: int
    filename: str
    converted_artifact_id: str
    curator_token: str = field(repr=False)
    bearer_kind: ProviderBearerKind
    source_provenance: Mapping[str, Any]
    file_path: Path
    figure_metadata_artifact_ids: tuple[str, ...] = ()
    page_provenance_artifact_id: str | None = None
    page_provenance_resolved: bool = False
    expected_pdf_sha256: str | None = None
    authorized_group_ids: tuple[str, ...] | None = None
    source_reference: SourceReference | None = None
    supplements: SupplementPlan | None = None
    # The curator's login expiry (epoch seconds); ``None`` for the machine reader.
    login_expires_at: float | None = None
    # Whether this import sent the provider's conversion request, and its last answer.
    conversion_requested: bool = False
    last_conversion_answer: SourceConversionResult | None = None


@dataclass(frozen=True)
class ProviderConversionExecutionRequest:
    """Context needed to wait for provider conversion before Markdown ingestion."""

    document_id: str
    job_id: str
    user_id: str
    owner_user_id: int
    filename: str
    reference: str
    source_artifact_id: str
    curator_token: str = field(repr=False)
    bearer_kind: ProviderBearerKind
    source_provenance: Mapping[str, Any]
    file_path: Path
    figure_metadata_artifact_ids: tuple[str, ...] = ()
    expected_pdf_sha256: str | None = None
    authorized_group_ids: tuple[str, ...] | None = None
    source_reference: SourceReference | None = None
    supplements: SupplementPlan | None = None
    login_expires_at: float | None = None
    # The provider's answer to the import's own on-demand request, when it sent one.
    conversion_answer: SourceConversionResult | None = None


class _JobFinalizedElsewhere(Exception):
    """The job was made terminal outside this task (a cancel of a wait taken for dead)."""


def _format_conversion_wait_duration(seconds: float) -> str:
    """Format a conversion wait duration in plain English (e.g., ``3 hours``, ``1 hour 30 minutes``, ``90 seconds``)."""
    total_seconds = max(1, math.floor(seconds))
    if total_seconds < 60:
        unit = "second" if total_seconds == 1 else "seconds"
        return f"{total_seconds} {unit}"
    if total_seconds < 120 and total_seconds % 60 != 0:
        return f"{total_seconds} seconds"
    if total_seconds < 3600:
        minutes, rem_seconds = divmod(total_seconds, 60)
        minute_part = f"{minutes} {'minute' if minutes == 1 else 'minutes'}"
        if rem_seconds == 0:
            return minute_part
        second_part = f"{rem_seconds} {'second' if rem_seconds == 1 else 'seconds'}"
        return f"{minute_part} {second_part}"
    hours, rem = divmod(total_seconds, 3600)
    minutes = rem // 60
    hour_part = f"{hours} {'hour' if hours == 1 else 'hours'}"
    if minutes == 0:
        return hour_part
    minute_part = f"{minutes} {'minute' if minutes == 1 else 'minutes'}"
    return f"{hour_part} {minute_part}"


@dataclass
class _ProviderExecutionState:
    """State shared with one provider job's timeout handler."""

    started_at: float
    ingesting_markdown: bool = False
    receipt: PDFProcessingReceipt | None = None


_PROVIDER_EXECUTION_STATE: contextvars.ContextVar[_ProviderExecutionState | None] = (
    contextvars.ContextVar("provider_execution_state", default=None)
)


def _timestamp_from_datetime(value: Any) -> float | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc).timestamp()
    return value.timestamp()


def _recorded_import_started_at(job: Any, fallback_started_at: float) -> float:
    """Return the earliest recorded import start timestamp (including queue wait)."""
    candidates: list[float] = []
    if job is not None:
        sent = pdf_job_service.conversion_requests_sent(job)
        raw_sent_at = sent.get("on_demand_sent_at")
        if isinstance(raw_sent_at, str) and raw_sent_at.strip():
            try:
                sent_ts = _timestamp_from_datetime(datetime.fromisoformat(raw_sent_at))
                if sent_ts is not None:
                    candidates.append(sent_ts)
            except ValueError:
                pass
        created_ts = _timestamp_from_datetime(getattr(job, "created_at", None))
        if created_ts is not None:
            candidates.append(created_ts)
    return min(candidates) if candidates else fallback_started_at


def _conversion_provider_label(
    *,
    source_provenance: Mapping[str, Any] | None = None,
) -> str:
    """Resolve the provider's short label from canonical registration metadata."""
    provider_id = _non_empty_string(
        source_provenance.get("provider") if isinstance(source_provenance, Mapping) else None
    )
    if provider_id:
        metadata = get_document_source_provider_metadata(provider_id)
        if isinstance(metadata, Mapping):
            for key in ("short_label", "display_label"):
                label = _non_empty_string(metadata.get(key))
                if label:
                    return label
        logger.warning(
            "Document-source provider '%s' has no registered presentation label; using neutral wording",
            provider_id,
        )
    return "The document source"


def _conversion_timeout_message(
    elapsed_seconds: float,
    *,
    source_provenance: Mapping[str, Any] | None = None,
) -> str:
    """Approved N32 timeout wording (Card 7, 24 Nov 2026)."""
    provider_label = _conversion_provider_label(source_provenance=source_provenance)
    duration = _format_conversion_wait_duration(elapsed_seconds)
    return (
        f"{provider_label} had not converted this paper {duration} after the import started, "
        "so the import stopped. The time includes any wait behind other imports."
    )


def _conversion_exceeded_message(
    started_at: float,
    *,
    source_provenance: Mapping[str, Any] | None = None,
) -> str:
    """The timeout message for the time waited since the import started."""
    return _conversion_timeout_message(
        max(0.0, time.time() - started_at),
        source_provenance=source_provenance,
    )


def _raise_if_conversion_ended(
    provider: DocumentSourceProvider, answer: SourceConversionResult | None,
) -> None:
    """The provider's answer is final with nothing to import: end the wait with its reason."""
    if answer is None:
        return
    if answer.status is SourceConversionStatus.FAILED:
        raise RuntimeError(provider.conversion_failure_message(answer))
    if answer.status is SourceConversionStatus.NO_SOURCES:
        raise RuntimeError("Provider conversion found no convertible source files")


def _job_was_finalized_elsewhere(job_id: str) -> bool:
    """Whether the durable job is already terminal, so this task must write nothing more."""
    job = pdf_job_service.get_job_by_id(job_id=job_id, reconcile_stale=False)
    return job is not None and job.status in TERMINAL_PDF_JOB_STATUSES


@dataclass
class _RequestJobQueue:
    """Jobs waiting for a slot share one heartbeat per request."""

    owner: weakref.ReferenceType[BackgroundTasks]
    pending: list[str] = field(default_factory=list)
    running: int = 0
    heartbeat: asyncio.Task[None] | None = None


class UploadExecutionService:
    """Dispatch and execute the upload processing pipeline lifecycle."""

    def __init__(
        self,
        *,
        pipeline_tracker: PipelineTracker,
        orchestrator_factory: Callable[[Any, Any], UploadPipelineOrchestrator] | None = None,
        document_source_provider_factory: Callable[[], DocumentSourceProvider] = get_configured_document_source_provider,
        provider_markdown_ingestion_fn: Callable[..., Any] = ingest_provider_markdown_document,
    ) -> None:
        self.pipeline_tracker = pipeline_tracker
        self._orchestrator_factory = orchestrator_factory or self._default_orchestrator_factory
        self._document_source_provider_factory = document_source_provider_factory
        self._provider_markdown_ingestion = provider_markdown_ingestion_fn
        self._queues_by_request: weakref.WeakKeyDictionary[BackgroundTasks, _RequestJobQueue] = (
            weakref.WeakKeyDictionary()
        )

    def _record_queued_job(self, background_tasks: BackgroundTasks, job_id: str) -> _RequestJobQueue:
        queue = self._queues_by_request.get(background_tasks)
        if queue is None:
            queue = _RequestJobQueue(weakref.ref(background_tasks))
            self._queues_by_request[background_tasks] = queue
        queue.pending.append(str(job_id))
        return queue

    @asynccontextmanager
    async def _keep_queued_jobs_fresh(
        self, job_id: str, queue: _RequestJobQueue | None,
    ) -> AsyncIterator[None]:
        """Keep this request's waiting jobs fresh until they start or the request stops."""
        # Direct execution and replays have no waiting slot to release.
        if queue is None or str(job_id) not in queue.pending:
            yield
            return

        # Dispatch is complete when execution starts. Each task already holds
        # the queue, even if an error reporter retains the request traceback.
        owner = queue.owner()
        if owner is not None:
            self._queues_by_request.pop(owner, None)
        queue.pending.remove(str(job_id))
        queue.running += 1
        if queue.pending and queue.heartbeat is None:
            queue.heartbeat = asyncio.create_task(self._touch_queued_jobs(queue.pending))
        try:
            yield
        finally:
            queue.running -= 1
            if not queue.running and queue.heartbeat is not None:
                keeper, queue.heartbeat = queue.heartbeat, None
                keeper.cancel()
                await asyncio.gather(keeper, return_exceptions=True)

    async def _touch_queued_jobs(self, job_ids: Sequence[str]) -> None:
        from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error

        interval_seconds = get_document_source_poll_interval_seconds()
        outage_reported = False
        while job_ids:
            try:
                await asyncio.to_thread(pdf_job_service.touch_pending_jobs, job_ids=tuple(job_ids))
            except Exception as exc:
                if not outage_reported:
                    outage_reported = True
                    message = "Could not record activity on queued PDF jobs"
                    logger.warning(message, extra={"sentry_skip_event": True})
                    try:
                        report_runtime_exception(
                            sanitized_runtime_error(message),
                            component="pdf_jobs",
                            operation="queued_job_heartbeat_failed",
                            context={"exception_type": type(exc).__name__},
                            include_request=False,
                        )
                    except Exception:
                        logger.warning(
                            "Could not report queued PDF job heartbeat failure",
                            extra={"sentry_skip_event": True},
                        )
            else:
                outage_reported = False
            await asyncio.sleep(interval_seconds)

    async def dispatch_upload_execution(
        self,
        *,
        background_tasks: BackgroundTasks,
        request: UploadExecutionRequest,
    ) -> None:
        """Prime tracking and queue upload execution on FastAPI background tasks."""
        await self.pipeline_tracker.track_pipeline_progress(request.document_id, ProcessingStage.UPLOAD)
        add_observed_background_task(
            background_tasks,
            self.execute_upload,
            request,
            queue=self._record_queued_job(background_tasks, request.job_id),
            task_name="pdf_jobs.execute_upload",
            tags={
                "component": "pdf_jobs",
                "document_id": request.document_id,
                "job_id": request.job_id,
            },
        )

    async def dispatch_provider_markdown_execution(
        self,
        *,
        background_tasks: BackgroundTasks,
        request: ProviderMarkdownExecutionRequest,
    ) -> None:
        """Prime tracking and queue provider Markdown ingestion on background tasks."""
        await self.pipeline_tracker.track_pipeline_progress(request.document_id, ProcessingStage.UPLOAD)
        add_observed_background_task(
            background_tasks,
            self.execute_provider_markdown,
            request,
            queue=self._record_queued_job(background_tasks, request.job_id),
            task_name="pdf_jobs.execute_provider_markdown",
            tags={
                "component": "pdf_jobs",
                "document_id": request.document_id,
                "job_id": request.job_id,
            },
        )

    async def dispatch_provider_conversion_execution(
        self,
        *,
        background_tasks: BackgroundTasks,
        request: ProviderConversionExecutionRequest,
    ) -> None:
        """Prime tracking and queue provider conversion polling."""
        await self.pipeline_tracker.track_pipeline_progress(request.document_id, ProcessingStage.UPLOAD)
        add_observed_background_task(
            background_tasks,
            self.execute_provider_conversion,
            request,
            queue=self._record_queued_job(background_tasks, request.job_id),
            task_name="pdf_jobs.execute_provider_conversion",
            tags={
                "component": "pdf_jobs",
                "document_id": request.document_id,
                "job_id": request.job_id,
            },
        )

    @costed_document_processing
    async def execute_upload(
        self, request: UploadExecutionRequest, *, queue: _RequestJobQueue | None = None,
    ) -> None:
        """Run upload orchestration and persist durable job transitions."""
        async with self._keep_queued_jobs_fresh(request.job_id, queue):
            await self._execute_upload_unbounded(request)

    async def _execute_upload_unbounded(
        self,
        request: UploadExecutionRequest,
        *,
        skip_replay_guard: bool = False,
    ) -> None:
        """Run local PDF processing, optionally continuing an existing provider job."""
        if pdf_job_service.is_cancel_requested(job_id=request.job_id):
            await self._handle_pre_start_cancellation(request)
            return

        existing_job = None
        if not skip_replay_guard:
            existing_job = pdf_job_service.get_job_by_id(
                job_id=request.job_id,
                reconcile_stale=False,
            )
        if existing_job and existing_job.status in _NON_PENDING_JOB_STATUSES:
            logger.info(
                "Skipping replayed upload execution for job %s with durable status %s",
                request.job_id,
                existing_job.status,
            )
            return

        try:
            job_tracker = JobAwarePipelineTracker(
                base_tracker=self.pipeline_tracker,
                job_id=request.job_id,
            )
            pdf_job_service.update_progress(
                job_id=request.job_id,
                stage=ProcessingStage.UPLOAD.value,
                progress_percentage=10,
                message="Processing started",
                status=PdfJobStatus.RUNNING.value,
            )

            async def _cancel_requested() -> bool:
                return pdf_job_service.is_cancel_requested(job_id=request.job_id)

            async def _on_process_id(process_id: str) -> None:
                pdf_job_service.set_process_id(job_id=request.job_id, process_id=process_id)

            connection = get_connection()
            orchestrator = self._orchestrator_factory(connection, job_tracker)
            result = await orchestrator.process_pdf_document(
                file_path=request.file_path,
                document_id=request.document_id,
                user_id=request.user_id,
                validate_first=False,
                cancel_requested_callback=_cancel_requested,
                process_id_callback=_on_process_id,
            )
            logger.info("Document %s processing completed: %s", request.document_id, result)
            # process_pdf_document returns ProcessingResult on success, cancellation,
            # and failure.
            await self._finalize_pipeline_result(
                request=request,
                success=result.success,
                cancelled=result.cancelled,
                error_message=result.error,
                observability_receipt=result.observability_receipt,
            )
        except Exception as exc:
            logger.exception("Error processing document %s", request.document_id,
                             extra={"sentry_skip_event": True})
            if not isinstance(exc, PDFCancellationError):
                self._report_execution_failure(
                    exc,
                    task_name="pdf_jobs.execute_upload",
                    request=request,
                    failure_stage="pipeline",
                )
            await _sync_failed_index_status(request.document_id, request.user_id)
            if isinstance(exc, PDFCancellationError):
                await self._mark_cancelled_and_sync_tracker(
                    request,
                    reason=str(exc),
                )
            else:
                await self._mark_failed_and_sync_tracker(
                    request,
                    message=str(exc),
                    stage=ProcessingStage.FAILED.value,
                )

    @costed_document_processing
    async def execute_provider_markdown(
        self, request: ProviderMarkdownExecutionRequest, *, queue: _RequestJobQueue | None = None,
    ) -> None:
        """Run provider Markdown ingestion with the configured wall-clock bound."""
        async with self._keep_queued_jobs_fresh(request.job_id, queue):
            await self._execute_provider_markdown_bounded(request)

    async def _execute_provider_markdown_bounded(self, request: ProviderMarkdownExecutionRequest) -> None:
        timeout_seconds = get_document_source_import_timeout_seconds()
        state = _ProviderExecutionState(started_at=time.time())
        state_token = _PROVIDER_EXECUTION_STATE.set(state)
        try:
            await asyncio.wait_for(
                self._execute_provider_markdown_unbounded(request),
                timeout=timeout_seconds,
            )
        except _ProviderMainMarkdownAccessDenied as exc:
            await self._continue_with_local_pdf_after_provider_access_denied(
                request,
                exc,
                task_name="pdf_jobs.execute_provider_markdown",
            )
        except asyncio.TimeoutError:
            existing_job = pdf_job_service.get_job_by_id(job_id=request.job_id, reconcile_stale=False)
            if existing_job is not None and existing_job.status in TERMINAL_PDF_JOB_STATUSES:
                logger.info(
                    "Provider Markdown job %s was finalized elsewhere; nothing written at its deadline",
                    request.job_id,
                )
                return
            timeout_error = RuntimeError(
                f"Provider Markdown import exceeded {timeout_seconds:g} seconds"
            )
            logger.error(
                "Provider Markdown import timed out for document %s after %s seconds",
                request.document_id,
                timeout_seconds,
                extra={"sentry_skip_event": True},
            )
            self._report_execution_failure(
                timeout_error,
                task_name="pdf_jobs.execute_provider_markdown",
                request=request,
                failure_stage="timeout",
            )
            await _sync_failed_index_status(request.document_id, request.user_id)
            await self._sync_provider_markdown_sql_failure(request, timeout_error)
            await self._mark_failed_and_sync_tracker(
                request,
                message=str(timeout_error),
                stage=ProcessingStage.FAILED.value,
                observability_receipt=state.receipt.to_dict() if state.receipt else None,
            )
        finally:
            _PROVIDER_EXECUTION_STATE.reset(state_token)

    @costed_document_processing
    async def execute_provider_conversion(
        self, request: ProviderConversionExecutionRequest, *, queue: _RequestJobQueue | None = None,
    ) -> None:
        """Poll provider conversion until main Markdown can be ingested."""
        async with self._keep_queued_jobs_fresh(request.job_id, queue):
            await self._execute_provider_conversion_bounded(request)

    async def _execute_provider_conversion_bounded(self, request: ProviderConversionExecutionRequest) -> None:
        timeout_seconds = get_document_source_import_timeout_seconds()
        state = _ProviderExecutionState(started_at=time.time())
        state_token = _PROVIDER_EXECUTION_STATE.set(state)
        try:
            await asyncio.wait_for(
                self._execute_provider_conversion_unbounded(request),
                timeout=timeout_seconds,
            )
        except _ProviderMainMarkdownAccessDenied as exc:
            await self._continue_with_local_pdf_after_provider_access_denied(
                request,
                exc,
                task_name="pdf_jobs.execute_provider_conversion",
            )
        except asyncio.TimeoutError:
            existing_job = pdf_job_service.get_job_by_id(job_id=request.job_id, reconcile_stale=False)
            if existing_job is not None and existing_job.status in TERMINAL_PDF_JOB_STATUSES:
                logger.info(
                    "Provider conversion job %s was finalized elsewhere; nothing written at its deadline",
                    request.job_id,
                )
                return
            if state.ingesting_markdown:
                timeout_error = RuntimeError(
                    f"Provider Markdown import exceeded {timeout_seconds:g} seconds"
                )
                logger.error(
                    "Provider Markdown import timed out for document %s after %s seconds",
                    request.document_id,
                    timeout_seconds,
                    extra={"sentry_skip_event": True},
                )
            else:
                import_started_at = _recorded_import_started_at(existing_job, state.started_at)
                timeout_error = RuntimeError(
                    _conversion_timeout_message(
                        max(0.0, time.time() - import_started_at),
                        source_provenance=getattr(request, "source_provenance", None),
                    )
                )
                logger.error(
                    "Provider conversion timed out for document %s after %s seconds",
                    request.document_id,
                    timeout_seconds,
                    extra={"sentry_skip_event": True},
                )
            self._report_execution_failure(
                timeout_error,
                task_name="pdf_jobs.execute_provider_conversion",
                request=request,
                failure_stage="timeout",
            )
            await _sync_failed_index_status(request.document_id, request.user_id)
            await self._sync_provider_conversion_sql_failure(request, timeout_error)
            await self._mark_failed_and_sync_tracker(
                request,
                message=str(timeout_error),
                stage=ProcessingStage.FAILED.value,
                observability_receipt=state.receipt.to_dict() if state.receipt else None,
            )
        finally:
            _PROVIDER_EXECUTION_STATE.reset(state_token)

    async def _execute_provider_conversion_unbounded(
        self,
        request: ProviderConversionExecutionRequest,
    ) -> None:
        """Wait for provider main Markdown, then ingest it through provider Markdown flow."""
        if pdf_job_service.is_cancel_requested(job_id=request.job_id):
            await self._handle_pre_start_cancellation(request)
            return

        existing_job = pdf_job_service.get_job_by_id(job_id=request.job_id, reconcile_stale=False)
        if existing_job and existing_job.status in _NON_PENDING_JOB_STATUSES:
            logger.info(
                "Skipping replayed provider conversion execution for job %s with durable status %s",
                request.job_id,
                existing_job.status,
            )
            return

        provider: DocumentSourceProvider | None = None
        poll_interval_seconds = get_document_source_poll_interval_seconds()
        deadline_seconds = get_document_source_import_timeout_seconds()
        sent = pdf_job_service.conversion_requests_sent(existing_job)
        # The wait is timed from the paper's own on-demand request, not from when
        # this execution starts: a request's papers run one after another, and the
        # end request must come within the deadline of that request (inside ABC's
        # failure hold; KANBAN-2191 / ALL-1725).
        requested_at = (
            datetime.fromisoformat(sent["on_demand_sent_at"]).timestamp()
            if sent.get("on_demand_sent_at")
            else None
        )
        max_failed_reads = get_document_source_listing_max_failed_reads()
        failed_reads = 0
        last_result: SourceConversionResult | None = request.conversion_answer
        try:
            curator_token = (request.curator_token or "").strip()
            if not curator_token:
                raise RuntimeError("Provider conversion requires a request curator token")
            _refuse_if_login_expired(request)

            provider = self._document_source_provider_factory()
            # The provider's on-demand request is sent once per import: by the import
            # itself (recorded on the job), or here when the import did not need to.
            # Each request is recorded before it is sent, so it is never repeated.
            if requested_at is None:
                await asyncio.to_thread(
                    pdf_job_service.record_provider_conversion_request,
                    job_id=request.job_id, which="on_demand_sent_at",
                )
                requested_at = time.time()
                last_result = await provider.request_conversion(
                    request.reference, wait=False, request_bearer_token=curator_token,
                )
                log_provider_conversion_details(
                    last_result,
                    job_id=request.job_id,
                    document_id=request.document_id,
                )
            import_started_at = _recorded_import_started_at(existing_job, requested_at)
            wait_ends_at = requested_at + deadline_seconds
            request_timeout_seconds = get_document_source_request_timeout_seconds()
            # The end request goes out when another read would no longer fit.
            end_request_at = wait_ends_at - (poll_interval_seconds + request_timeout_seconds)
            while True:
                if pdf_job_service.is_cancel_requested(job_id=request.job_id):
                    raise PDFCancellationError("Processing cancelled by user request")

                # Watch the provider's read-only listing for the main text; never
                # re-send the conversion request, which can start or restart a job.
                selected_sidecars: dict[str, str | None] = {}
                try:
                    (
                        selected_artifact,
                        selected_figure_metadata_artifact_ids,
                    ) = await self._select_converted_main_artifact(
                        provider=provider,
                        request=request,
                        curator_token=curator_token,
                        conversion_result=last_result,
                        sidecars_out=selected_sidecars,
                    )
                except DocumentSourceLoginExpired:
                    raise
                except DocumentSourceError:
                    # A pure read: tried again at the next interval, up to the
                    # tolerated number of failed reads in a row.
                    failed_reads += 1
                    if failed_reads >= max_failed_reads:
                        raise
                    if time.time() >= wait_ends_at:
                        raise RuntimeError(
                            _conversion_exceeded_message(
                                import_started_at,
                                source_provenance=getattr(request, "source_provenance", None),
                            )
                        ) from None
                    if _job_was_finalized_elsewhere(request.job_id):
                        raise _JobFinalizedElsewhere()
                    pdf_job_service.update_progress(
                        job_id=request.job_id,
                        stage=pdf_job_service.PROVIDER_CONVERSION_STAGE,
                        status=PdfJobStatus.RUNNING.value,
                    )
                    await asyncio.sleep(poll_interval_seconds)
                    continue
                failed_reads = 0
                # The read above can take a while; a cancel may have finalized
                # the job meanwhile (a wait taken for dead). Write nothing then.
                if _job_was_finalized_elsewhere(request.job_id):
                    raise _JobFinalizedElsewhere()
                progress_metadata = (
                    _conversion_job_metadata(last_result) if last_result is not None else None
                )
                progress_percentage = (
                    35
                    if selected_artifact is not None
                    else provider.conversion_progress_percentage(last_result)
                    if last_result is not None
                    else 20
                )
                progress = {
                    "job_id": request.job_id,
                    "stage": pdf_job_service.PROVIDER_CONVERSION_STAGE,
                    "progress_percentage": progress_percentage,
                    "status": PdfJobStatus.RUNNING.value,
                    "metadata": progress_metadata,
                }
                if selected_artifact is not None:
                    provider_label = _conversion_provider_label(
                        source_provenance=getattr(request, "source_provenance", None),
                    )
                    progress["message"] = (
                        f"{provider_label} main text is ready; importing converted Markdown"
                    )
                elif last_result is not None:
                    progress["message"] = provider.conversion_progress_message(last_result)
                pdf_job_service.update_progress(**progress)

                if selected_artifact is not None:
                    source_provenance = _source_provenance_with_converted_artifact(
                        request.source_provenance,
                        selected_artifact,
                    )
                    figure_metadata_artifact_ids = _dedupe_strings(
                        (
                            *request.figure_metadata_artifact_ids,
                            *selected_figure_metadata_artifact_ids,
                        )
                    )
                    await self._sync_provider_conversion_sql_selection(
                        request,
                        selected_artifact,
                    )
                    state = _PROVIDER_EXECUTION_STATE.get()
                    if state is not None:
                        state.ingesting_markdown = True
                    await self._execute_provider_markdown_unbounded(
                        ProviderMarkdownExecutionRequest(
                            document_id=request.document_id,
                            job_id=request.job_id,
                            user_id=request.user_id,
                            owner_user_id=request.owner_user_id,
                            filename=request.filename,
                            converted_artifact_id=selected_artifact.artifact_id,
                            curator_token=curator_token,
                            bearer_kind=request.bearer_kind,
                            source_provenance=source_provenance,
                            figure_metadata_artifact_ids=figure_metadata_artifact_ids,
                            page_provenance_artifact_id=selected_sidecars.get(
                                "page_provenance_artifact_id"
                            ),
                            page_provenance_resolved=True,
                            expected_pdf_sha256=request.expected_pdf_sha256,
                            authorized_group_ids=request.authorized_group_ids,
                            source_reference=request.source_reference,
                            file_path=request.file_path,
                            supplements=request.supplements,
                            login_expires_at=request.login_expires_at,
                            conversion_requested=True,
                            last_conversion_answer=last_result,
                        ),
                        skip_replay_guard=True,
                    )
                    return

                _raise_if_conversion_ended(provider, last_result)
                if last_result is not None and last_result.status is SourceConversionStatus.CONVERTED:
                    raise RuntimeError("Provider conversion completed without canonical converted Markdown")

                now = time.time()
                if now >= wait_ends_at:
                    # Includes a paper queued behind others past its own deadline:
                    # it was read once above, and nothing is asked outside the hold.
                    raise RuntimeError(
                        _conversion_exceeded_message(
                            import_started_at,
                            source_provenance=getattr(request, "source_provenance", None),
                        )
                    )
                if not sent.get("end_sent_at") and now >= end_request_at:
                    if now + request_timeout_seconds >= wait_ends_at:
                        # No room left to send and be answered before the deadline:
                        # end as a paper past its deadline does, asking nothing.
                        raise RuntimeError(
                            _conversion_exceeded_message(
                                import_started_at,
                                source_provenance=getattr(request, "source_provenance", None),
                            )
                        )
                    # Nothing appeared in time: ask the provider once more, only to
                    # learn why. Sent within the deadline of the paper's own request,
                    # so at a deadline of at most an hour it falls inside ABC's
                    # one-hour failure hold and reports a failure rather than
                    # starting a new job (see DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS).
                    await asyncio.to_thread(
                        pdf_job_service.record_provider_conversion_request,
                        job_id=request.job_id, which="end_sent_at",
                    )
                    sent["end_sent_at"] = "sent"
                    if time.time() + request_timeout_seconds >= wait_ends_at:
                        # The record write took the room: recorded, never sent.
                        raise RuntimeError(
                            _conversion_exceeded_message(
                                import_started_at,
                                source_provenance=getattr(request, "source_provenance", None),
                            )
                        )
                    last_result = await provider.request_conversion(
                        request.reference, wait=False, request_bearer_token=curator_token,
                    )
                    log_provider_conversion_details(
                        last_result,
                        job_id=request.job_id,
                        document_id=request.document_id,
                    )
                    # ABC's reason is kept even if the next read fails.
                    _raise_if_conversion_ended(provider, last_result)
                    continue

                # Never sleep past the start of the end request's window (it is one
                # poll long, while reads come one poll plus the read's own time
                # apart), nor past the wait's end.
                next_stop = wait_ends_at if sent.get("end_sent_at") or now >= end_request_at else end_request_at
                await asyncio.sleep(min(poll_interval_seconds, max(next_stop - now, 0.0)))
        except _ProviderMainMarkdownAccessDenied:
            raise
        except _JobFinalizedElsewhere:
            logger.info(
                "Provider conversion job %s was finalized elsewhere; this task stops without writing",
                request.job_id,
            )
        except Exception as exc:
            if _job_was_finalized_elsewhere(request.job_id):
                logger.info(
                    "Provider conversion job %s was finalized elsewhere; its late failure is not written",
                    request.job_id,
                )
                return
            logger.exception(
                "Error waiting for provider conversion",
                extra={"sentry_skip_event": True},
            )
            if not isinstance(exc, (PDFCancellationError, DocumentSourceLoginExpired)):
                try:
                    self._report_execution_failure(
                        exc,
                        task_name="pdf_jobs.execute_provider_conversion",
                        request=request,
                        failure_stage="provider_conversion",
                    )
                except Exception:
                    logger.warning(
                        "Could not report provider conversion failure to Sentry",
                        extra={"sentry_skip_event": True},
                    )
            await _sync_failed_index_status(request.document_id, request.user_id)
            if isinstance(exc, PDFCancellationError):
                await self._mark_cancelled_and_sync_tracker(
                    request,
                    reason=str(exc),
                )
            else:
                failure_metadata = (
                    _conversion_job_metadata(last_result)
                    if last_result is not None
                    else {"document_source": {"conversion_status": "failed"}}
                )
                pdf_job_service.update_progress(
                    job_id=request.job_id,
                    stage=pdf_job_service.PROVIDER_CONVERSION_STAGE,
                    status=PdfJobStatus.RUNNING.value,
                    metadata=failure_metadata,
                )
                await self._sync_provider_conversion_sql_failure(request, exc)
                await self._mark_failed_and_sync_tracker(
                    request,
                    message=str(exc),
                    stage=ProcessingStage.FAILED.value,
                    supplement_failure_reason=(
                        FileReason.LOGIN_EXPIRED.value
                        if isinstance(exc, DocumentSourceLoginExpired)
                        else None
                    ),
                )
        finally:
            if provider is not None:
                await _close_provider(provider, operation="provider_conversion_close_failed")

    async def _select_converted_main_artifact(
        self,
        *,
        provider: DocumentSourceProvider,
        request: ProviderConversionExecutionRequest,
        curator_token: str,
        conversion_result: SourceConversionResult | None = None,
        sidecars_out: dict[str, str | None] | None = None,
    ) -> tuple[SourceArtifact | None, tuple[str, ...]]:
        artifacts = await provider.list_artifacts(
            request.source_reference or request.reference,
            request_bearer_token=curator_token,
        )
        reference_key = str(request.reference or "").strip()
        if request.bearer_kind is ProviderBearerKind.SERVICE:
            # A machine reader sees every file: only text bound to the
            # authorized source PDF is acceptable, never reference-level text.
            reference_artifacts = (
                artifact
                for artifact in artifacts
                if artifact.parent_artifact_id
                and artifact.parent_artifact_id == request.source_artifact_id
            )
        else:
            reference_artifacts = (
                artifact
                for artifact in artifacts
                if not reference_key
                or artifact.reference_curie == reference_key
                or artifact.reference_id == reference_key
            )
        selected, ambiguous_count = select_preferred_main_text_artifact(
            provider,
            reference_artifacts,
        )
        if ambiguous_count > 1:
            raise RuntimeError("Provider conversion produced multiple equally preferred Markdown artifacts")
        if selected is not None and sidecars_out is not None:
            sidecars_out["page_provenance_artifact_id"] = _page_provenance_artifact_id_from_artifacts(
                provider=provider,
                artifacts=artifacts,
                source_artifact_id=request.source_artifact_id,
                converted_artifact=selected,
                conversion_result=conversion_result,
                bearer_kind=request.bearer_kind,
                authorized_group_ids=request.authorized_group_ids,
            )
        # ALL-620 sidecar provenance is canonical only after provider contract
        # selection; conversion-progress metadata contains unvalidated hints.
        return selected, _figure_metadata_artifact_ids_from_artifacts(
            provider=provider,
            artifacts=artifacts,
            source_artifact_id=request.source_artifact_id,
            bearer_kind=request.bearer_kind,
        )

    async def _execute_provider_markdown_unbounded(
        self,
        request: ProviderMarkdownExecutionRequest,
        *,
        skip_replay_guard: bool = False,
    ) -> None:
        """Download provider Markdown and ingest it through the local pipeline."""
        if pdf_job_service.is_cancel_requested(job_id=request.job_id):
            await self._handle_pre_start_cancellation(request)
            return

        existing_job = None
        if not skip_replay_guard:
            existing_job = pdf_job_service.get_job_by_id(
                job_id=request.job_id,
                reconcile_stale=False,
            )
        if existing_job and existing_job.status in _NON_PENDING_JOB_STATUSES:
            logger.info(
                "Skipping replayed provider Markdown execution for job %s with durable status %s",
                request.job_id,
                existing_job.status,
            )
            return

        receipt: PDFProcessingReceipt | None = None
        provider: DocumentSourceProvider | None = None
        try:
            curator_token = (request.curator_token or "").strip()
            if not curator_token:
                raise RuntimeError("Provider Markdown download requires a request curator token")
            _refuse_if_login_expired(request)

            pdf_job_service.update_progress(
                job_id=request.job_id,
                stage=ProcessingStage.UPLOAD.value,
                progress_percentage=10,
                message="Downloading converted Markdown",
                status=PdfJobStatus.RUNNING.value,
            )
            provider = self._document_source_provider_factory()
            max_converted_text_bytes = get_document_main_max_converted_text_bytes()
            try:
                markdown_bytes = await provider.download_artifact(
                    request.converted_artifact_id,
                    request_bearer_token=curator_token,
                    max_bytes=max_converted_text_bytes,
                )
            except DocumentSourceAccessDenied as exc:
                # The same-job local-PDF continuation bypasses replay protection.
                # Keep this signal before every ingestion side effect so the bypass
                # can never repeat partially completed provider ingestion.
                raise _ProviderMainMarkdownAccessDenied(str(exc)) from exc
            except DocumentSourceArtifactTooLarge as exc:
                raise DocumentSourceArtifactTooLarge(
                    _main_converted_text_too_large_message(exc.max_bytes),
                    max_bytes=exc.max_bytes,
                ) from None
            if len(markdown_bytes) > max_converted_text_bytes:
                raise DocumentSourceArtifactTooLarge(
                    _main_converted_text_too_large_message(max_converted_text_bytes),
                    max_bytes=max_converted_text_bytes,
                )
            if pdf_job_service.is_cancel_requested(job_id=request.job_id):
                raise PDFCancellationError("Processing cancelled by user request")
            converted_artifact_sha256 = hashlib.sha256(markdown_bytes).hexdigest()
            markdown = markdown_bytes.decode("utf-8")
            (
                figure_metadata_artifact_ids,
                page_provenance_artifact_id,
            ) = await _sidecar_artifact_ids_for_markdown_request(
                provider=provider,
                request=request,
                request_bearer_token=curator_token,
            )
            figure_metadata_entries = await _download_provider_figure_metadata_entries(
                provider=provider,
                artifact_ids=figure_metadata_artifact_ids,
                request_bearer_token=curator_token,
            )
            page_provenance_raw = await _download_provider_page_provenance_bytes(
                provider=provider,
                artifact_id=page_provenance_artifact_id,
                request_bearer_token=curator_token,
                document_id=request.document_id,
            )
            expected_pdf_sha256 = _non_empty_string(request.expected_pdf_sha256)
            if (
                expected_pdf_sha256 is None
                and page_provenance_raw is not None
                and request.file_path.is_file()
            ):
                expected_pdf_sha256 = await asyncio.to_thread(_sha256_file, request.file_path)

            pdf_job_service.update_progress(
                job_id=request.job_id,
                stage=ProcessingStage.PARSING.value,
                progress_percentage=25,
                message="Ingesting converted Markdown",
                status=PdfJobStatus.RUNNING.value,
            )
            if pdf_job_service.is_cancel_requested(job_id=request.job_id):
                raise PDFCancellationError("Processing cancelled by user request")
            connection = get_connection()
            receipt = PDFProcessingReceipt(document_id=request.document_id)
            state = _PROVIDER_EXECUTION_STATE.get()
            if state is not None:
                state.receipt = receipt
            ingestion_result = await self._provider_markdown_ingestion(
                ProviderMarkdownIngestionRequest(
                    document_id=request.document_id,
                    user_id=request.user_id,
                    document_owner_user_id=request.owner_user_id,
                    markdown=markdown,
                    source_provenance={
                        **request.source_provenance,
                        "converted_artifact_id": request.converted_artifact_id,
                        "converted_artifact_sha256": converted_artifact_sha256,
                    },
                    filename=request.filename,
                    provider_figure_metadata=figure_metadata_entries,
                    page_provenance_raw=page_provenance_raw,
                    expected_pdf_sha256=expected_pdf_sha256,
                    caller_reports_figure_failure=True,
                    receipt=receipt,
                ),
                weaviate_client=connection,
                provider=provider,
            )
            validation_warnings = list(
                getattr(ingestion_result, "validation_warnings", None) or []
            )
            if validation_warnings:
                pdf_job_service.update_progress(
                    job_id=request.job_id,
                    metadata={
                        "provider_markdown_validation_warnings": validation_warnings,
                    },
                )
            if pdf_job_service.is_cancel_requested(job_id=request.job_id):
                raise PDFCancellationError("Processing cancelled by user request")
            await self._complete_main_paper(
                request,
                message="Processing completed",
                observability_receipt=receipt.to_dict(),
                conversion_requested=request.conversion_requested,
                last_answer=request.last_conversion_answer,
            )
        except _ProviderMainMarkdownAccessDenied:
            raise
        except Exception as exc:
            if isinstance(exc, DocumentSourceArtifactTooLarge):
                logger.info(
                    "Refused oversized provider Markdown document %s (limit=%s bytes)",
                    request.document_id,
                    exc.max_bytes,
                )
            else:
                logger.exception(
                    "Error ingesting provider Markdown document %s",
                    request.document_id,
                    extra={"sentry_skip_event": True},
                )
            if not isinstance(
                exc,
                (
                    PDFCancellationError,
                    DocumentSourceLoginExpired,
                    DocumentSourceArtifactTooLarge,
                ),
            ):
                self._report_execution_failure(
                    exc,
                    task_name="pdf_jobs.execute_provider_markdown",
                    request=request,
                    failure_stage="provider_markdown",
                )
            await _sync_failed_index_status(request.document_id, request.user_id)
            if isinstance(exc, PDFCancellationError):
                await self._mark_cancelled_and_sync_tracker(
                    request,
                    reason=str(exc),
                    observability_receipt=receipt.to_dict() if receipt else None,
                )
            else:
                await self._sync_provider_markdown_sql_failure(request, exc)
                failure_message = (
                    MARKDOWN_VALIDATOR_UNAVAILABLE_MESSAGE
                    if isinstance(exc, DocumentSourceMarkdownValidatorUnavailable)
                    else str(exc)
                )
                await self._mark_failed_and_sync_tracker(
                    request,
                    message=failure_message,
                    stage=ProcessingStage.FAILED.value,
                    observability_receipt=receipt.to_dict() if receipt else None,
                    supplement_failure_reason=(
                        FileReason.LOGIN_EXPIRED.value
                        if isinstance(exc, DocumentSourceLoginExpired)
                        else None
                    ),
                )
        finally:
            if provider is not None:
                await _close_provider(provider, operation="provider_markdown_close_failed")

    async def _continue_with_local_pdf_after_provider_access_denied(
        self,
        request: ProviderMarkdownExecutionRequest
        | ProviderConversionExecutionRequest,
        exc: DocumentSourceAccessDenied,
        *,
        task_name: str,
    ) -> None:
        """Use the curator-owned PDF when converted provider text is forbidden."""
        file_path = request.file_path
        # Removed optional provider-PDF fallback — all current upload/import emitters
        # provide the saved PDF required for access-denial recovery.
        if not file_path.is_file():
            logger.error(
                "Provider text access denied for document %s, but no local PDF is available",
                request.document_id,
                extra={"sentry_skip_event": True},
            )
            self._report_execution_failure(
                exc,
                task_name=task_name,
                request=request,
                failure_stage="provider_markdown_access",
            )
            await _sync_failed_index_status(request.document_id, request.user_id)
            if isinstance(request, ProviderMarkdownExecutionRequest):
                await self._sync_provider_markdown_sql_failure(request, exc)
            else:
                await self._sync_provider_conversion_sql_failure(request, exc)
            await self._mark_failed_and_sync_tracker(
                request,
                message=str(exc),
                stage=ProcessingStage.FAILED.value,
            )
            return

        logger.warning(
            "Provider converted Markdown access denied for document %s; continuing with local PDF",
            request.document_id,
        )
        try:
            await self._sync_provider_source_import_failure(request)
        except Exception as sync_err:
            logger.exception(
                "Cannot continue with local PDF after provider access denial because source-import state could not be persisted document=%s",
                request.document_id,
                extra={"sentry_skip_event": True},
            )
            self._report_execution_failure(
                sync_err,
                task_name=task_name,
                request=request,
                failure_stage="provider_source_import_sync",
            )
            await _sync_failed_index_status(request.document_id, request.user_id)
            await self._mark_failed_and_sync_tracker(
                request,
                message="Provider source-import state could not be persisted",
                stage=ProcessingStage.FAILED.value,
            )
            return
        pdf_job_service.update_progress(
            job_id=request.job_id,
            stage=ProcessingStage.UPLOAD.value,
            progress_percentage=10,
            message="Converted Markdown unavailable; processing uploaded PDF",
            status=PdfJobStatus.RUNNING.value,
            metadata={
                "document_source": {
                    "converted_markdown_status": "access_denied",
                    "text_source": "local_pdf",
                }
            },
        )
        await self._execute_upload_unbounded(
            UploadExecutionRequest(
                document_id=request.document_id,
                job_id=request.job_id,
                user_id=request.user_id,
                file_path=file_path,
                supplements=request.supplements,
                login_expires_at=request.login_expires_at,
            ),
            skip_replay_guard=True,
        )

    async def _sync_provider_source_import_failure(
        self,
        request: ProviderMarkdownExecutionRequest
        | ProviderConversionExecutionRequest,
    ) -> None:
        """Mark only provider-text import failed before local-PDF continuation."""
        from uuid import UUID

        from sqlalchemy import select
        from src.models.sql.database import SessionLocal
        from src.models.sql.pdf_document import PDFDocument as ViewerPDFDocument

        session = SessionLocal()
        try:
            document = session.execute(
                select(ViewerPDFDocument).where(
                    ViewerPDFDocument.id == UUID(str(request.document_id)),
                    ViewerPDFDocument.user_id == request.owner_user_id,
                )
            ).scalar_one_or_none()
            if document is None:
                raise RuntimeError(
                    "Cannot persist provider source-import failure for missing document"
                )
            main_file = document.main_file
            main_file.source_import_status = "failed"
            main_file.source_converted_artifact_sha256 = None
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    async def _complete_main_paper(
        self,
        request: UploadExecutionRequest
        | ProviderMarkdownExecutionRequest
        | ProviderConversionExecutionRequest,
        *,
        message: str,
        observability_receipt: dict[str, Any] | None = None,
        conversion_requested: bool = False,
        last_answer: SourceConversionResult | None = None,
    ) -> None:
        """The main paper is ready: complete its import job, then start any supplement stage.

        The import job completes exactly as an import without supplements, so the
        paper reads completed and usable at once. The supplement stage then runs
        under a job of its own kind (it never stands for the paper's state) in its
        own task, so the next paper of the request starts meanwhile.
        """
        plan = request.supplements
        if plan is None:
            await self._mark_completed_and_sync_tracker(
                request, message=message, observability_receipt=observability_receipt,
            )
            return
        from src.lib.document_sources import supplement_wait
        from src.lib.document_sources.file_listing_service import (
            list_files_for_paper,
            list_files_for_paper_from_artifacts,
        )
        from src.lib.document_sources.supplement_add import add_files_to_paper_with_listing

        terminal_metadata = (
            {PDF_PROCESSING_RECEIPT_KEY: observability_receipt}
            if observability_receipt
            else None
        )
        # Shield the atomic completion + stage-job creation commit so a timeout or
        # cancellation arriving mid-commit cannot discard a newly committed stage_job
        # before its worker task is launched (or explicitly failed on launch error).
        handoff_task = asyncio.create_task(
            asyncio.to_thread(
                pdf_job_service.complete_import_and_start_supplement_wait,
                job_id=request.job_id,
                document_id=request.document_id,
                user_id=plan.owner_user_id,
                message=message,
                metadata=terminal_metadata,
            )
        )
        cancelled_exc: asyncio.CancelledError | None = None
        while not handoff_task.done():
            try:
                await asyncio.shield(handoff_task)
            except asyncio.CancelledError as exc:
                cancelled_exc = exc
        stored_job, stage_job = handoff_task.result()

        if stage_job is not None:
            stage_job_id = str(stage_job.job_id)

            class _Outcomes:
                async def completed(self) -> bool:
                    completed_job = await asyncio.to_thread(
                        pdf_job_service.mark_completed, job_id=stage_job_id,
                        message="Supplements finished",
                    )
                    return (
                        completed_job is not None
                        and completed_job.status == PdfJobStatus.COMPLETED.value
                    )

                async def cancelled(self) -> None:
                    await asyncio.to_thread(
                        pdf_job_service.mark_cancelled, job_id=stage_job_id,
                        reason="Processing cancelled by user request",
                    )

                async def failed(self, failure_message: str) -> None:
                    await asyncio.to_thread(
                        pdf_job_service.mark_failed, job_id=stage_job_id,
                        message=failure_message, stage=ProcessingStage.FAILED.value,
                    )

            outcomes = _Outcomes()
            main_ready_at = time.time()

            async def run() -> None:
                provider = self._document_source_provider_factory()
                try:
                    await supplement_wait.run_supplement_stage(
                        job_id=stage_job_id,
                        document_id=str(request.document_id),
                        owner_user_id=plan.owner_user_id,
                        plan=plan,
                        conversion_requested=conversion_requested,
                        last_answer=last_answer,
                        main_ready_at=main_ready_at,
                        provider=provider,
                        weaviate_client=get_connection(),
                        outcomes=outcomes,
                        list_files=list_files_for_paper,
                        list_files_from_artifacts=list_files_for_paper_from_artifacts,
                        add_files=add_files_to_paper_with_listing,
                    )
                finally:
                    await _close_provider(provider, operation="supplement_stage_provider_close_failed")

            try:
                supplement_wait.start_supplement_stage(job_id=stage_job_id, run=run, outcomes=outcomes)
            except Exception as exc:
                # The main paper is already completed and usable; never propagate a
                # supplement-stage launch error back into the main import handler.
                logger.exception(
                    "Failed to launch supplement stage worker for job %s",
                    stage_job_id,
                    extra={"sentry_skip_event": True},
                )
                try:
                    from src.lib.observability.runtime import (
                        report_runtime_exception,
                        sanitized_runtime_error,
                    )

                    report_runtime_exception(
                        sanitized_runtime_error("Supplement stage launch failed"),
                        component="document_sources",
                        operation="supplement_stage",
                        tags={"failure_type": type(exc).__name__},
                        include_request=False,
                    )
                except Exception:
                    logger.warning(
                        "Failed to report supplement stage launch failure",
                        extra={"sentry_skip_event": True},
                    )
                fail_task = asyncio.create_task(
                    asyncio.to_thread(
                        pdf_job_service.mark_failed,
                        job_id=stage_job_id,
                        message=supplement_wait.SUPPLEMENT_STAGE_FAILED_MESSAGE,
                        stage=ProcessingStage.FAILED.value,
                    )
                )
                try:
                    while not fail_task.done():
                        try:
                            await asyncio.shield(fail_task)
                        except asyncio.CancelledError as cancel_err:
                            cancelled_exc = cancel_err
                    fail_task.result()
                except Exception as write_err:
                    _report_secondary_failure(
                        "Could not record supplement stage launch failure",
                        operation="supplement_stage_terminal_write_failed",
                        context={"exception_type": type(write_err).__name__},
                    )
        elif stored_job is not None and stored_job.status == PdfJobStatus.COMPLETED.value:
            if stored_job.cancel_requested:
                logger.info(
                    "Supplement stage of document %s not started: cancellation was requested on import job %s",
                    request.document_id,
                    request.job_id,
                )
            else:
                logger.info(
                    "Supplement stage of document %s not started: the paper is busy or gone",
                    request.document_id,
                )
        else:
            logger.info(
                "Supplement stage of document %s not started: import job %s already finalized as %s",
                request.document_id,
                request.job_id,
                stored_job.status if stored_job is not None else "missing",
            )

        sync_task = asyncio.create_task(
            self._sync_tracker_from_terminal_job(
                request,
                stored_job=stored_job,
            )
        )
        while not sync_task.done():
            try:
                await asyncio.shield(sync_task)
            except asyncio.CancelledError as exc:
                cancelled_exc = exc
        sync_task.result()
        if cancelled_exc is not None:
            raise cancelled_exc

    async def _mark_completed_and_sync_tracker(
        self,
        request: UploadExecutionRequest
        | ProviderMarkdownExecutionRequest
        | ProviderConversionExecutionRequest,
        *,
        message: str,
        observability_receipt: dict[str, Any] | None = None,
    ) -> None:
        terminal_kwargs: dict[str, Any] = {
            "job_id": request.job_id,
            "message": message,
        }
        if observability_receipt:
            terminal_kwargs["metadata"] = {
                PDF_PROCESSING_RECEIPT_KEY: observability_receipt,
            }
        stored_job = pdf_job_service.mark_completed(**terminal_kwargs)
        await self._sync_tracker_from_terminal_job(
            request,
            stored_job=stored_job,
        )

    async def _mark_failed_and_sync_tracker(
        self,
        request: UploadExecutionRequest
        | ProviderMarkdownExecutionRequest
        | ProviderConversionExecutionRequest,
        *,
        message: str,
        stage: str,
        observability_receipt: dict[str, Any] | None = None,
        supplement_failure_reason: str | None = None,
    ) -> None:
        terminal_kwargs: dict[str, Any] = {
            "job_id": request.job_id,
            "message": message,
            "stage": stage,
        }
        if observability_receipt:
            terminal_kwargs["metadata"] = {
                PDF_PROCESSING_RECEIPT_KEY: observability_receipt,
            }
        if supplement_failure_reason is not None:
            terminal_kwargs["supplement_failure_reason"] = supplement_failure_reason
        stored_job = pdf_job_service.mark_failed(**terminal_kwargs)
        await self._sync_tracker_from_terminal_job(
            request,
            stored_job=stored_job,
        )

    async def _mark_cancelled_and_sync_tracker(
        self,
        request: UploadExecutionRequest
        | ProviderMarkdownExecutionRequest
        | ProviderConversionExecutionRequest,
        *,
        reason: str,
        observability_receipt: dict[str, Any] | None = None,
    ) -> None:
        terminal_kwargs: dict[str, Any] = {
            "job_id": request.job_id,
            "reason": reason,
        }
        if observability_receipt:
            terminal_kwargs["metadata"] = {
                PDF_PROCESSING_RECEIPT_KEY: observability_receipt,
            }
        stored_job = pdf_job_service.mark_cancelled(**terminal_kwargs)
        await self._sync_tracker_from_terminal_job(
            request,
            stored_job=stored_job,
        )

    async def _sync_tracker_from_terminal_job(
        self,
        request: UploadExecutionRequest
        | ProviderMarkdownExecutionRequest
        | ProviderConversionExecutionRequest,
        *,
        stored_job: Any,
    ) -> None:
        """Mirror the durable first-terminal winner into the in-memory tracker."""
        if stored_job is None:
            logger.error(
                "Cannot sync in-memory tracker because durable job is missing document=%s job=%s",
                request.document_id,
                request.job_id,
            )
            return

        durable_status = str(stored_job.status).strip().lower()
        if durable_status not in TERMINAL_PDF_JOB_STATUSES:
            logger.error(
                "Cannot sync in-memory tracker from non-terminal durable job document=%s job=%s status=%s",
                request.document_id,
                request.job_id,
                durable_status,
            )
            return
        durable_message = (
            getattr(stored_job, "message", None)
            or getattr(stored_job, "error_message", None)
        )
        tracker_stage = (
            ProcessingStage.COMPLETED
            if durable_status == PdfJobStatus.COMPLETED.value
            else ProcessingStage.FAILED
        )
        try:
            await self.pipeline_tracker.track_pipeline_progress(
                request.document_id,
                tracker_stage,
                progress_percentage=(
                    100 if tracker_stage is ProcessingStage.COMPLETED else None
                ),
                message=durable_message,
            )
        except Exception as tracker_err:
            logger.warning(
                "Failed to sync in-memory tracker from terminal job document=%s status=%s: %s",
                request.document_id,
                durable_status,
                tracker_err,
            )

    async def _sync_provider_markdown_sql_failure(
        self,
        request: ProviderMarkdownExecutionRequest,
        exc: Exception,
    ) -> None:
        if isinstance(
            exc,
            (DocumentSourceIngestionError, DocumentSourceMarkdownValidatorUnavailable),
        ):
            return
        try:
            from src.lib.document_sources.ingestion import _sync_sql_document_status

            await _fail_main_file(request.document_id, error_message=str(exc))
            await _sync_sql_document_status(
                request.document_id,
                user_id=request.user_id,
                owner_user_id=request.owner_user_id,
                status="failed",
                error_message=str(exc),
            )
        except Exception as sync_err:
            _report_secondary_failure(
                "Could not record provider Markdown failure in SQL",
                operation="provider_markdown_sql_reconciliation_failed",
                context={"exception_type": type(sync_err).__name__},
            )

    @staticmethod
    def _report_execution_failure(
        exc: Exception,
        *,
        task_name: str,
        request: Any,
        failure_stage: str,
    ) -> bool:
        return report_background_task_exception(
            exc,
            task_name=task_name,
            tags={
                "component": "pdf_jobs",
                "document_id": getattr(request, "document_id", None),
                "job_id": getattr(request, "job_id", None),
                "failure_stage": failure_stage,
            },
        )

    async def _sync_provider_conversion_sql_failure(
        self,
        request: ProviderConversionExecutionRequest,
        exc: Exception,
    ) -> None:
        try:
            from src.lib.document_sources.ingestion import _sync_sql_document_status

            await _fail_main_file(request.document_id, error_message=str(exc))
            await _sync_sql_document_status(
                request.document_id,
                user_id=request.user_id,
                owner_user_id=request.owner_user_id,
                status="failed",
                error_message=str(exc),
            )
        except Exception as sync_err:
            _report_secondary_failure(
                "Could not record provider conversion failure in SQL",
                operation="provider_conversion_sql_reconciliation_failed",
                context={"exception_type": type(sync_err).__name__},
            )

    async def _sync_provider_conversion_sql_selection(
        self,
        request: ProviderConversionExecutionRequest,
        converted_artifact: SourceArtifact,
    ) -> None:
        try:
            from uuid import UUID

            from sqlalchemy import select
            from src.models.sql.database import SessionLocal
            from src.models.sql.pdf_document import PDFDocument as ViewerPDFDocument

            source_provenance = _source_provenance_with_converted_artifact(
                request.source_provenance,
                converted_artifact,
            )
            session = SessionLocal()
            try:
                # The same row lock a cancel takes: a cancel that finalized the
                # job first is seen here, and one that comes later waits.
                job = session.execute(
                    select(PdfProcessingJob)
                    .where(PdfProcessingJob.id == UUID(str(request.job_id)))
                    .with_for_update()
                ).scalar_one()
                if job.status in TERMINAL_PDF_JOB_STATUSES:
                    raise _JobFinalizedElsewhere()
                document = session.execute(
                    select(ViewerPDFDocument).where(
                        ViewerPDFDocument.id == UUID(str(request.document_id)),
                        ViewerPDFDocument.user_id == request.owner_user_id,
                    )
                ).scalar_one()
                main_file = document.main_file
                main_file.source_provider_converted_artifact_id = source_provenance.get(
                    "converted_artifact_id"
                )
                # A selected replacement has no captured byte identity until ingested.
                main_file.source_converted_artifact_sha256 = None
                main_file.source_file_class = source_provenance.get("file_class")
                main_file.source_file_extension = source_provenance.get("file_extension")
                main_file.source_artifact_status = source_provenance.get("artifact_status")
                main_file.source_import_status = "pending"
                session.commit()
                return
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
        except _JobFinalizedElsewhere:
            raise
        except Exception:
            # Leave the database exception context before raising the reportable error.
            pass
        raise RuntimeError("Provider conversion selection could not be persisted")

    def _default_orchestrator_factory(
        self,
        connection: Any,
        tracker: Any,
    ) -> UploadPipelineOrchestrator:
        return DocumentPipelineOrchestrator(
            weaviate_client=connection,
            tracker=tracker,
        )

    async def _handle_pre_start_cancellation(
        self,
        request: UploadExecutionRequest | ProviderMarkdownExecutionRequest | ProviderConversionExecutionRequest,
    ) -> None:
        cancellation_message = "Cancelled before processing started"
        await self._mark_cancelled_and_sync_tracker(
            request,
            reason=cancellation_message,
        )

        await _sync_failed_index_status(request.document_id, request.user_id)

    async def _finalize_pipeline_result(
        self,
        *,
        request: UploadExecutionRequest,
        success: bool,
        cancelled: bool,
        error_message: str | None,
        observability_receipt: dict[str, Any],
    ) -> None:
        if cancelled:
            await self._mark_cancelled_and_sync_tracker(
                request,
                reason=error_message or "Cancelled by user",
                observability_receipt=observability_receipt,
            )
            return

        if success:
            await self._complete_main_paper(
                request,
                message="Processing completed",
                observability_receipt=observability_receipt,
            )
            return

        await self._mark_failed_and_sync_tracker(
            request,
            message=error_message or "Processing failed",
            stage=ProcessingStage.FAILED.value,
            observability_receipt=observability_receipt,
        )


def _refuse_if_login_expired(
    request: ProviderMarkdownExecutionRequest | ProviderConversionExecutionRequest,
) -> None:
    """An import with supplements, queued behind others, whose curator login is about to expire fails by name.

    Checked before any provider call, with the same reserve the supplement wait
    keeps for adding files.
    """
    # Only an import with chosen supplements: an ordinary import behaves as it always did.
    if request.supplements is None or request.login_expires_at is None:
        return
    from src.lib.openai_agents.config import get_document_supplement_add_reserve_seconds

    if time.time() >= request.login_expires_at - get_document_supplement_add_reserve_seconds():
        from src.lib.document_sources.models import LOGIN_EXPIRED_MESSAGE

        raise DocumentSourceLoginExpired(LOGIN_EXPIRED_MESSAGE)


def _conversion_job_metadata(result: SourceConversionResult) -> dict[str, Any]:
    return {"document_source": aggregate_conversion_metadata(result)}


def _source_provenance_with_converted_artifact(
    source_provenance: Mapping[str, Any],
    converted_artifact: SourceArtifact,
) -> dict[str, Any]:
    updated = dict(source_provenance)
    updated["converted_artifact_id"] = converted_artifact.artifact_id
    updated["file_class"] = (
        converted_artifact.metadata.get("file_class")
        or getattr(converted_artifact.role, "value", str(converted_artifact.role))
    )
    updated["file_extension"] = (
        converted_artifact.metadata.get("file_extension")
        or getattr(converted_artifact.artifact_format, "value", str(converted_artifact.artifact_format))
    )
    updated["artifact_status"] = getattr(
        converted_artifact.status,
        "value",
        str(converted_artifact.status),
    )
    return updated


def _figure_metadata_artifact_ids_from_artifacts(
    *,
    provider: DocumentSourceProvider,
    artifacts: list[SourceArtifact],
    source_artifact_id: str,
    bearer_kind: ProviderBearerKind,
) -> tuple[str, ...]:
    from src.lib.document_sources.import_selection import (
        provider_metadata_artifacts_for_source,
    )

    source_artifact = next(
        (
            artifact
            for artifact in artifacts
            if artifact.artifact_id == source_artifact_id
        ),
        None,
    )
    if source_artifact is None:
        return ()
    return tuple(
        artifact.artifact_id
        for artifact in provider_metadata_artifacts_for_source(
            provider=provider,
            source_artifact=source_artifact,
            artifacts=artifacts,
            bearer_kind=bearer_kind,
        )
    )


def _page_provenance_artifact_id_from_artifacts(
    *,
    provider: DocumentSourceProvider,
    artifacts: list[SourceArtifact],
    source_artifact_id: str,
    converted_artifact: SourceArtifact,
    conversion_result: SourceConversionResult | None,
    bearer_kind: ProviderBearerKind,
    authorized_group_ids: tuple[str, ...] | None = None,
) -> str | None:
    from src.lib.document_sources.import_selection import (
        page_provenance_artifact_for_converted_text,
    )

    source_artifact = next(
        (
            artifact
            for artifact in artifacts
            if artifact.artifact_id == source_artifact_id
        ),
        None,
    )
    if source_artifact is None:
        return None
    provenance_artifact = page_provenance_artifact_for_converted_text(
        provider=provider,
        source_artifact=source_artifact,
        converted_artifact=converted_artifact,
        artifacts=artifacts,
        conversion_result=conversion_result,
        bearer_kind=bearer_kind,
        authorized_group_ids=authorized_group_ids,
    )
    return provenance_artifact.artifact_id if provenance_artifact is not None else None


async def _sidecar_artifact_ids_for_markdown_request(
    *,
    provider: DocumentSourceProvider,
    request: ProviderMarkdownExecutionRequest,
    request_bearer_token: str,
) -> tuple[tuple[str, ...], str | None]:
    artifact_ids = list(request.figure_metadata_artifact_ids)
    page_provenance_artifact_id = _non_empty_string(request.page_provenance_artifact_id)
    source_provenance = request.source_provenance
    source_artifact_id = _first_non_empty_string(
        source_provenance.get("pdf_artifact_id"),
        source_provenance.get("source_file_id"),
    )
    reference = _first_non_empty_string(
        source_provenance.get("reference_curie"),
        source_provenance.get("reference_id"),
    )
    if source_artifact_id is None or reference is None:
        return _dedupe_strings(artifact_ids), page_provenance_artifact_id

    supports_figure_metadata = callable(
        getattr(provider, "provider_metadata_artifacts_for_source", None)
    )
    supports_page_provenance = callable(
        getattr(provider, "page_provenance_artifact_for_converted_text", None)
    )
    conversion_declared, conversion_prov_id = conversion_page_provenance_status(
        provider=provider,
        conversion_result=request.last_conversion_answer,
        converted_artifact_id=request.converted_artifact_id,
    )
    page_provenance_authoritatively_null = (
        conversion_declared and conversion_prov_id is None
    )
    needs_figure_metadata = not artifact_ids and supports_figure_metadata
    needs_page_provenance = (
        page_provenance_artifact_id is None
        and supports_page_provenance
        and not request.page_provenance_resolved
        and not page_provenance_authoritatively_null
    )
    if not needs_figure_metadata and not needs_page_provenance:
        return _dedupe_strings(artifact_ids), page_provenance_artifact_id

    try:
        artifacts = await provider.list_artifacts(
            request.source_reference or reference,
            request_bearer_token=request_bearer_token,
        )
    except DocumentSourceLoginExpired:
        raise
    except (DocumentSourceArtifactNotFound, DocumentSourceAccessDenied) as exc:
        if needs_figure_metadata:
            raise RuntimeError("Provider figure metadata discovery failed") from exc
        logger.warning(
            "Provider page provenance discovery unavailable for document %s (%s); "
            "continuing without page numbers",
            request.document_id,
            type(exc).__name__,
            extra={"sentry_skip_event": True},
        )
        return _dedupe_strings(artifact_ids), page_provenance_artifact_id
    except DocumentSourceError as exc:
        if needs_figure_metadata:
            raise RuntimeError("Provider figure metadata discovery failed") from exc
        _report_secondary_failure(
            "Provider page provenance discovery failed; continuing without page numbers",
            operation="provider_page_provenance_discovery_failed",
            context={
                "document_id": request.document_id,
                "exception_type": type(exc).__name__,
            },
        )
        return _dedupe_strings(artifact_ids), page_provenance_artifact_id
    except Exception as exc:
        if needs_figure_metadata:
            raise RuntimeError("Provider figure metadata discovery failed") from exc
        raise

    discovered_figure_ids = (
        _dedupe_strings(
            (
                *artifact_ids,
                *_figure_metadata_artifact_ids_from_artifacts(
                    provider=provider,
                    artifacts=artifacts,
                    source_artifact_id=source_artifact_id,
                    bearer_kind=request.bearer_kind,
                ),
            )
        )
        if needs_figure_metadata
        else _dedupe_strings(artifact_ids)
    )
    if needs_page_provenance:
        converted_artifact = next(
            (
                artifact
                for artifact in artifacts
                if artifact.artifact_id == request.converted_artifact_id
            ),
            None,
        )
        if converted_artifact is not None:
            page_provenance_artifact_id = _page_provenance_artifact_id_from_artifacts(
                provider=provider,
                artifacts=artifacts,
                source_artifact_id=source_artifact_id,
                converted_artifact=converted_artifact,
                conversion_result=request.last_conversion_answer,
                bearer_kind=request.bearer_kind,
                authorized_group_ids=request.authorized_group_ids,
            )
    return discovered_figure_ids, page_provenance_artifact_id


def _dedupe_strings(values: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = _non_empty_string(value)
        if normalized is None or normalized in seen:
            continue
        deduped.append(normalized)
        seen.add(normalized)
    return tuple(deduped)


def _format_byte_limit(byte_limit: int) -> str:
    """Format a byte limit with decimal SI units only when exact, matching Card 20 wording."""
    for unit_bytes, step, unit in (
        (1_000_000_000, 100_000_000, "GB"),
        (1_000_000, 100_000, "MB"),
        (1_000, 100, "KB"),
    ):
        if byte_limit >= unit_bytes:
            if byte_limit % step == 0:
                if byte_limit % unit_bytes == 0:
                    return f"{byte_limit // unit_bytes} {unit}"
                return f"{byte_limit / unit_bytes:.1f} {unit}"
            return f"{byte_limit:,} bytes"
    return "1 byte" if byte_limit == 1 else f"{byte_limit:,} bytes"


def _main_converted_text_too_large_message(max_bytes: int) -> str:
    return (
        f"This paper's converted text is larger than the {_format_byte_limit(max_bytes)} "
        "limit, so it could not be imported."
    )


def _non_empty_string(value: object) -> str | None:
    if isinstance(value, str | int) and str(value).strip():
        return str(value).strip()
    return None


def _first_non_empty_string(*values: object) -> str | None:
    for value in values:
        normalized = _non_empty_string(value)
        if normalized is not None:
            return normalized
    return None


async def _download_provider_figure_metadata_entries(
    *,
    provider: DocumentSourceProvider,
    artifact_ids: tuple[str, ...],
    request_bearer_token: str,
) -> tuple[Mapping[str, Any], ...]:
    if not artifact_ids:
        return ()

    from src.lib.document_sources.figure_metadata import (
        normalize_provider_figure_metadata_sidecar,
    )

    entries: list[Mapping[str, Any]] = []
    for artifact_id in artifact_ids:
        raw = await provider.download_artifact(
            artifact_id,
            request_bearer_token=request_bearer_token,
        )
        entries.append(
            normalize_provider_figure_metadata_sidecar(
                raw,
                metadata_artifact_id=artifact_id,
            )
        )
    return tuple(entries)


def _sha256_file(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def _download_provider_page_provenance_bytes(
    *,
    provider: DocumentSourceProvider,
    artifact_id: str | None,
    request_bearer_token: str,
    document_id: str,
) -> bytes | None:
    normalized_id = _non_empty_string(artifact_id)
    if normalized_id is None:
        return None
    try:
        return await provider.download_artifact(
            normalized_id,
            request_bearer_token=request_bearer_token,
        )
    except DocumentSourceLoginExpired:
        raise
    except (DocumentSourceArtifactNotFound, DocumentSourceAccessDenied) as exc:
        logger.warning(
            "Provider page provenance unavailable for document %s (%s); "
            "continuing without page numbers",
            document_id,
            type(exc).__name__,
            extra={"sentry_skip_event": True},
        )
        return None
    except DocumentSourceError as exc:
        _report_secondary_failure(
            "Provider page provenance download failed; continuing without page numbers",
            operation="provider_page_provenance_download_failed",
            context={
                "document_id": document_id,
                "exception_type": type(exc).__name__,
            },
        )
        return None
