"""Service helpers for durable PDF processing jobs."""

from __future__ import annotations

import asyncio
import logging
import os
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Literal, Optional
from uuid import UUID, uuid4

from sqlalchemy import exists, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError

from src.lib.document_sources.file_reasons import FileReason
from src.lib.exceptions import PDFCancellationError
from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
from src.lib.openai_agents.config import (
    get_document_source_dead_wait_polls,
    get_document_source_poll_interval_seconds,
    get_document_source_request_timeout_seconds,
    get_document_supplement_listing_poll_seconds,
    get_document_supplement_wait_max_lifetime_seconds,
    get_pdf_document_error_message_max_chars,
    get_pdf_job_error_message_max_chars,
    get_pdf_no_job_orphan_batch_size,
    get_pdf_no_job_orphan_repair_apply,
    get_pdf_no_job_orphan_repair_retry_count,
    get_pdf_no_job_orphan_repair_timeout_seconds,
    get_pdf_no_job_orphan_threshold_seconds,
)
from src.lib.pipeline.processing_receipt import (
    PDF_PROCESSING_RECEIPT_KEY,
    terminal_receipt,
)
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import (
    FILE_ROLE_MAIN,
    FILE_ROLE_SUPPLEMENT,
    FILE_STATUS_FAILED,
    FILE_STATUS_PENDING,
    FILE_STATUS_READY,
    PDFDocument,
    PDFDocumentFile,
)
from src.models.sql.pdf_processing_job import (
    ONE_ACTIVE_JOB_PER_PAPER_INDEX,
    PdfJobStatus,
    PdfProcessingJob,
)
from src.schemas.pdf_jobs import PdfJobListResponse, PdfJobResponse
from src.services.processing_status_policy import (
    ACTIVE_PDF_JOB_STATUSES as _ACTIVE_STATUSES,
    TERMINAL_PDF_JOB_STATUSES as _TERMINAL_STATUSES,
    PDF_JOB_STATUS_TO_PROCESSING_STATUS,
    TERMINAL_PROCESSING_STATUSES,
)


logger = logging.getLogger(__name__)
# Retain workers until completion even after their requesting stream disconnects.
_pending_snapshots: set[asyncio.Task] = set()


# Stages in which a living job asks the document-source provider again at every
# poll interval and records it (``update_progress``). Only these can be told
# dead from their last activity alone.
PROVIDER_CONVERSION_STAGE = "provider_conversion"
# The paper is ready; the job polls the provider for its chosen supplements.
WAITING_FOR_SUPPLEMENTS_STAGE = "waiting_for_supplements"
# The converted supplements are being written (no polling).
ADDING_SUPPLEMENTS_STAGE = "adding_supplements"
_POLLING_STAGES = frozenset({PROVIDER_CONVERSION_STAGE, WAITING_FOR_SUPPLEMENTS_STAGE})
# updated_at is mutable activity time, so equal creation times use a stable ID tie-break.
_JOB_CREATION_ORDERING = (
    PdfProcessingJob.created_at.desc(),
    PdfProcessingJob.id.desc(),
)
_DEFAULT_STALE_TIMEOUT_SECONDS = 7200
_MIN_STALE_TIMEOUT_SECONDS = 300
NO_JOB_ORPHAN_FAILURE_MESSAGE = (
    "PDF processing did not start because no durable processing job was created; "
    "retry the document processing request"
)
NO_JOB_ORPHAN_SKIPPED_REASON = (
    "skipped_has_processed_output: the paper was processed (processed or extraction "
    "output, or pieces in the search index, are stored for its main file), so it is not "
    "an unstarted upload and is never marked failed here"
)


@dataclass(frozen=True)
class NoJobOrphanRepairRecord:
    """Content-free report row for one qualifying pending document."""

    document_id: str
    upload_timestamp: datetime
    status: str
    reason: str
    job_id: str | None = None

    def to_json(self) -> dict[str, str | None]:
        return {
            "document_id": self.document_id,
            "upload_timestamp": _as_utc(self.upload_timestamp).isoformat(),
            "status": self.status,
            "reason": self.reason,
            "job_id": self.job_id,
        }


@dataclass(frozen=True)
class NoJobOrphanRepairSummary:
    """Bounded result from one manual no-job orphan reconciliation run."""

    dry_run: bool
    cutoff: datetime
    batch_size: int
    records: tuple[NoJobOrphanRepairRecord, ...]
    # Pending, no job, aged, but with processed output: never failed by this repair.
    skipped: tuple[NoJobOrphanRepairRecord, ...] = ()

    @property
    def qualifying_count(self) -> int:
        return len(self.records)

    def to_json(self) -> dict[str, object]:
        return {
            "dry_run": self.dry_run,
            "cutoff": _as_utc(self.cutoff).isoformat(),
            "batch_size": self.batch_size,
            "qualifying_count": self.qualifying_count,
            "records": [record.to_json() for record in self.records],
            "skipped_count": len(self.skipped),
            "skipped": [record.to_json() for record in self.skipped],
        }


def _to_uuid(value: UUID | str) -> UUID:
    if isinstance(value, UUID):
        return value
    return UUID(str(value))


def _clamp_progress(value: Optional[int]) -> Optional[int]:
    if value is None:
        return None
    return max(0, min(100, int(value)))


def _store_terminal_metadata(
    job: PdfProcessingJob,
    *,
    metadata: Optional[dict],
    outcome: str,
    completed_at: datetime,
) -> None:
    """Atomically merge terminal metadata and guarantee the canonical receipt."""
    current_metadata = dict(job.metadata_json or {})
    if metadata:
        current_metadata.update(metadata)
    receipt = current_metadata.get(PDF_PROCESSING_RECEIPT_KEY)
    # Local ingestion supplies observed stages. The job owns its total, including
    # time spent waiting for conversion and downloading the provider artifacts.
    if not isinstance(receipt, dict) or receipt.get("outcome") == "running":
        started_at = job.started_at or job.created_at or completed_at
        current_metadata[PDF_PROCESSING_RECEIPT_KEY] = terminal_receipt(
            observed=receipt if isinstance(receipt, dict) else None,
            started_at=_as_utc(started_at),
            completed_at=_as_utc(completed_at),
            outcome=outcome,
        )
    current_metadata.pop("pause_reason", None)
    if current_metadata.get("upload_mode") == "provider_conversion":
        current_metadata["spool_cleanup_pending"] = True
    job.metadata_json = current_metadata


def uploaded_wait_spool_path(job_id: UUID) -> Path:
    from src.config import get_pdf_storage_path

    return Path(get_pdf_storage_path()) / ".add_spool" / f"{job_id}.pdf"


def unlink_wait_spool(job_id: UUID) -> None:
    path = uploaded_wait_spool_path(job_id)
    path.unlink(missing_ok=True)
    path.with_name(f".{path.name}.tmp").unlink(missing_ok=True)


def _report_wait_spool_cleanup_failure() -> None:
    operation = "terminal_wait_spool_cleanup_failed"
    try:
        report_runtime_exception(
            sanitized_runtime_error("PDF wait spool cleanup failed"),
            component="pdf_jobs",
            operation=operation,
            fingerprint=[operation],
            level="warning",
            include_request=False,
        )
    except Exception:
        logger.warning("Failed to report PDF wait spool cleanup failure", extra={"sentry_skip_event": True})


def clean_terminal_wait_spool(session, job_id: UUID, *, defer_unlink_failure: bool = False) -> None:
    """Only cancel and expired resume defer unlink failures to the recovery sweep."""
    pending = session.scalar(select(PdfProcessingJob.id).where(
        PdfProcessingJob.id == job_id,
        PdfProcessingJob.status.in_(_TERMINAL_STATUSES),
        PdfProcessingJob.metadata_json["spool_cleanup_pending"].as_boolean().is_(True),
    ))
    if pending is None:
        return
    try:
        unlink_wait_spool(job_id)
    except OSError:
        if not defer_unlink_failure:
            raise
        _report_wait_spool_cleanup_failure()
        return
    session.execute(update(PdfProcessingJob).where(PdfProcessingJob.id == job_id).values(
        metadata_json=PdfProcessingJob.metadata_json.op("-")("spool_cleanup_pending")
    ))
    session.commit()


def _to_response(job: PdfProcessingJob) -> PdfJobResponse:
    return PdfJobResponse(
        job_id=str(job.id),
        document_id=str(job.document_id),
        user_id=job.user_id,
        filename=job.filename,
        status=job.status,
        current_stage=job.current_stage,
        progress_percentage=job.progress_percentage,
        message=job.message,
        process_id=job.process_id,
        cancel_requested=job.cancel_requested,
        error_message=job.error_message,
        metadata=job.metadata_json,
        created_at=job.created_at,
        started_at=job.started_at,
        updated_at=job.updated_at,
        completed_at=job.completed_at,
    )


def _stale_timeout_seconds() -> int:
    configured = os.getenv("PDF_JOB_STALE_TIMEOUT_SECONDS", "").strip()
    if configured:
        try:
            return max(_MIN_STALE_TIMEOUT_SECONDS, int(configured))
        except (TypeError, ValueError):
            return _DEFAULT_STALE_TIMEOUT_SECONDS

    # If job-specific timeout is not set, fall back to a value tied to PDF extraction timeout.
    extraction_timeout = os.getenv("PDF_EXTRACTION_TIMEOUT", "").strip()
    if extraction_timeout:
        try:
            return max(_MIN_STALE_TIMEOUT_SECONDS, int(extraction_timeout) * 2)
        except (TypeError, ValueError):
            return _DEFAULT_STALE_TIMEOUT_SECONDS
    return _DEFAULT_STALE_TIMEOUT_SECONDS


def _as_utc(dt_value: datetime) -> datetime:
    if dt_value.tzinfo is None:
        return dt_value.replace(tzinfo=timezone.utc)
    return dt_value.astimezone(timezone.utc)


def _last_activity_timestamp(job: PdfProcessingJob) -> datetime:
    if job.updated_at:
        return _as_utc(job.updated_at)
    if job.started_at:
        return _as_utc(job.started_at)
    return _as_utc(job.created_at)


def _reconcile_terminal_document(session, job: PdfProcessingJob) -> bool:
    """Reconcile a document from its deterministic latest failed/cancelled job."""
    if job.status not in {
        PdfJobStatus.FAILED.value,
        PdfJobStatus.CANCELLED.value,
    }:
        return False

    # Lock the document before checking the latest job. A job insert's
    # foreign-key key-share lock would wait on this row, but a second job for a
    # paper that still has an active job waits on the one-active-job unique index
    # instead, which is released only when this transaction ends. So this lock
    # alone does not order such an insert after the decision below: a caller
    # adding a job to an existing paper must lock the paper row first.
    document = session.execute(
        select(PDFDocument).where(PDFDocument.id == job.document_id).with_for_update()
    ).scalar_one_or_none()
    if document is None:
        return False

    latest_job = session.execute(
        select(PdfProcessingJob)
        .where(PdfProcessingJob.document_id == job.document_id)
        .order_by(*_JOB_CREATION_ORDERING)
        .limit(1)
    ).scalar_one_or_none()
    if latest_job is None or latest_job.id != job.id:
        return False

    pending_files = [file_row for file_row in document.files if file_row.status == FILE_STATUS_PENDING]
    if document.status in TERMINAL_PROCESSING_STATUSES and not pending_files:
        return False

    terminal_message = job.error_message or job.message
    if terminal_message is None:
        raise ValueError(f"Terminal job {job.id} has no failure message to reconcile")
    if job.completed_at is None:
        raise ValueError(f"Terminal job {job.id} has no completed_at to reconcile")

    if document.status in TERMINAL_PROCESSING_STATUSES:
        # Files being added to a finished paper (P7c1): they cannot outlive the
        # failed or cancelled add as pending. The paper and its other files stay as
        # they are; the next add on the paper deletes these rows and their pieces.
        for file_row in pending_files:
            file_row.status = FILE_STATUS_FAILED
            file_row.error_message = terminal_message[:get_pdf_document_error_message_max_chars()]
        return True

    mapped_status = PDF_JOB_STATUS_TO_PROCESSING_STATUS[job.status]
    document.status = mapped_status
    if document.processing_started_at is None:
        document.processing_started_at = job.started_at or job.created_at
    document.processing_completed_at = job.completed_at
    document.error_message = terminal_message[
        :get_pdf_document_error_message_max_chars()
    ]
    # A new paper's files cannot outlive its failed or cancelled import as pending.
    for file_row in document.files:
        if file_row.status == FILE_STATUS_PENDING:
            file_row.status = FILE_STATUS_FAILED
            file_row.error_message = document.error_message
    return True


_FINAL_SUPPLEMENT_STATES = frozenset({"added", "left_out"})


def _close_open_supplement_entries(job: PdfProcessingJob, *, reason: str, now: datetime) -> None:
    """Close any unfinished ``metadata.supplements`` entries when a job ends outside its stage.

    Applies to both an accepted import job cancelled or failed before its supplement stage
    and a queued or running ``supplement_wait`` job finalized outside its stage. Ended
    entries (``added`` / ``left_out``) are preserved untouched.

    Called inside the transaction that finalizes the job, under its row lock.
    """
    metadata = dict(job.metadata_json or {})
    raw_entries = metadata.get("supplements")
    if not isinstance(raw_entries, list) or not raw_entries:
        return
    observed_at = now.isoformat()
    entries = []
    for entry in raw_entries:
        if isinstance(entry, dict) and entry.get("state") not in _FINAL_SUPPLEMENT_STATES:
            entry = {**entry, "state": "left_out", "reason_code": reason, "observed_at": observed_at}
        entries.append(entry)
    metadata["supplements"] = entries
    job.metadata_json = metadata


# A stale worker can wake after another process has resumed the same job.
# asyncio tasks and to_thread propagate this non-secret attempt ID.
wait_attempt: ContextVar[str | None] = ContextVar("supplement_wait_attempt", default=None)


class WaitAttemptEnded(Exception):
    """Another attempt owns the wait. Stop before doing any provider or file work."""


def _require_current_attempt(job: PdfProcessingJob) -> None:
    if (job.metadata_json or {}).get("wait_attempt") != wait_attempt.get() or job.status == PdfJobStatus.PAUSED.value:
        raise WaitAttemptEnded()


class WaitNotResumable(ValueError):
    """The owned job cannot accept a resume request in its current state."""


def _pause_wait(job: PdfProcessingJob, reason: Literal["auth_expired", "backend_restart"]) -> None:
    job.status = PdfJobStatus.PAUSED.value
    job.current_stage = WAITING_FOR_SUPPLEMENTS_STAGE
    job.message = ("Sign in to resume waiting for supplements." if reason == "auth_expired"
                   else "Supplement wait interrupted. Resume to check conversion status.")
    job.metadata_json = {**(job.metadata_json or {}), "pause_reason": reason}


def _is_resumable_supplement_wait(job: PdfProcessingJob) -> bool:
    """Whether ``job`` still has an open supplement conversion wait that can pause and resume."""
    if not is_supplement_add_job(job):
        return False
    if job.current_stage == WAITING_FOR_SUPPLEMENTS_STAGE:
        return True
    return job.current_stage == ADDING_SUPPLEMENTS_STAGE and _has_waiting_supplement_entries(job)


def _reconcile_interrupted_adding_entries(session, job: PdfProcessingJob) -> None:
    """Reconcile any ``adding`` supplement entries before pausing a mixed add/wait job.

    If a supplement finished committing its ready ``PDFDocumentFile`` row before the crash,
    preserve it as ``added`` with its ``file_id``. Otherwise mark any uncommitted pending
    reservation row for that supplement as ``failed`` (so resume's existing failed-leftover
    cleanup reclaims its partial artifacts instead of skipping it as ``already_in_paper``)
    and move the entry back to ``queued``.
    """
    metadata = job.metadata_json if isinstance(job.metadata_json, dict) else None
    if not metadata:
        return
    entries = metadata.get("supplements")
    if not isinstance(entries, list) or not any(
        isinstance(entry, dict) and entry.get("state") == "adding" for entry in entries
    ):
        return
    # Lock the paper row so leftover reservation status updates serialize with file writers.
    session.execute(select(PDFDocument.id).where(PDFDocument.id == job.document_id).with_for_update())
    existing_rows = session.execute(
        select(PDFDocumentFile).where(
            PDFDocumentFile.document_id == job.document_id,
            PDFDocumentFile.role == FILE_ROLE_SUPPLEMENT,
            PDFDocumentFile.status.in_((FILE_STATUS_READY, FILE_STATUS_PENDING)),
        )
    ).scalars().all()
    ready_by_provider: dict[str, str] = {}
    pending_by_provider: dict[str, list[PDFDocumentFile]] = {}
    for row in existing_rows:
        if row.status == FILE_STATUS_READY:
            if row.source_provider_source_file_id:
                ready_by_provider[row.source_provider_source_file_id] = str(row.id)
            if row.source_provider_pdf_artifact_id:
                ready_by_provider[row.source_provider_pdf_artifact_id] = str(row.id)
        elif row.status == FILE_STATUS_PENDING:
            if row.source_provider_source_file_id:
                pending_by_provider.setdefault(row.source_provider_source_file_id, []).append(row)
            if row.source_provider_pdf_artifact_id:
                pending_by_provider.setdefault(row.source_provider_pdf_artifact_id, []).append(row)

    updated_entries: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            updated_entries.append(entry)
            continue
        if entry.get("state") == "adding":
            provider_file_id = entry.get("provider_file_id")
            ready_file_id = ready_by_provider.get(provider_file_id) if isinstance(provider_file_id, str) else None
            if ready_file_id is not None:
                updated_entries.append({**entry, "state": "added", "file_id": ready_file_id})
            else:
                if isinstance(provider_file_id, str):
                    for pending_row in pending_by_provider.get(provider_file_id, ()):
                        pending_row.status = FILE_STATUS_FAILED
                        pending_row.error_message = "Interrupted before supplement add completed"
                updated_entries.append({**entry, "state": "queued"})
        else:
            updated_entries.append(entry)
    job.metadata_json = {**metadata, "supplements": updated_entries}


def pause_supplement_wait(
    *,
    job_id: UUID | str,
    reason: Literal["auth_expired", "backend_restart"],
    supplements: list[dict] | None = None,
    outage_counts: dict[str, int] | None = None,
) -> None:
    with SessionLocal.begin() as session:
        job = session.get(PdfProcessingJob, _to_uuid(job_id), with_for_update=True)
        if job is None or job.status in _TERMINAL_STATUSES or job.status == PdfJobStatus.PAUSED.value:
            return
        _require_current_attempt(job)
        if not is_supplement_add_job(job):
            raise WaitNotResumable("Only a supplement job can pause for a provider wait.")
        if reason == "backend_restart" and not _is_resumable_supplement_wait(job):
            return
        updated_meta = dict(job.metadata_json or {})
        if supplements is not None:
            updated_meta["supplements"] = supplements
        if outage_counts:
            clean_counts = {
                str(k): int(v)
                for k, v in outage_counts.items()
                if isinstance(k, str) and isinstance(v, int) and v > 0
            }
            if clean_counts:
                updated_meta["outage_counts"] = clean_counts
        job.metadata_json = updated_meta
        if reason == "backend_restart" and job.current_stage == ADDING_SUPPLEMENTS_STAGE:
            _reconcile_interrupted_adding_entries(session, job)
        now = datetime.now(timezone.utc)
        if job.cancel_requested:
            _finalize_cancelled(session, job, now=now)
        elif not _expire_wait(job, now, session=session):
            _pause_wait(job, reason)


def verify_supplement_attempt_in_session(
    session,
    *,
    job_id: UUID | str,
    document_id: UUID | str,
) -> None:
    """Verify attempt ownership and non-cancellation under the job-row lock before reserving rows."""
    job = session.get(PdfProcessingJob, _to_uuid(job_id), with_for_update=True)
    expected_doc = _to_uuid(document_id)
    if job is None or job.document_id != expected_doc or job.status in _TERMINAL_STATUSES:
        raise WaitAttemptEnded()
    if job.cancel_requested or job.status == PdfJobStatus.CANCEL_REQUESTED.value:
        raise PDFCancellationError("Processing cancelled by user request")
    _require_current_attempt(job)


def record_supplement_added_in_session(
    session,
    *,
    job_id: UUID | str,
    document_id: UUID | str,
    supplements: list[dict],
    outage_counts: dict[str, int] | None = None,
) -> None:
    """Persist updated supplement metadata atomically inside the ready-file transaction.

    Locks the job row, verifies worker attempt ownership and non-cancellation before
    allowing the ready ``PDFDocumentFile`` row to commit.
    """
    job = session.get(PdfProcessingJob, _to_uuid(job_id), with_for_update=True)
    expected_doc = _to_uuid(document_id)
    if job is None or job.document_id != expected_doc or job.status in _TERMINAL_STATUSES:
        raise WaitAttemptEnded()
    if job.cancel_requested or job.status == PdfJobStatus.CANCEL_REQUESTED.value:
        raise PDFCancellationError("Processing cancelled by user request")
    _require_current_attempt(job)
    next_metadata = {**(job.metadata_json or {}), "supplements": supplements}
    if outage_counts is not None:
        positive_counts = {
            str(k): int(v)
            for k, v in outage_counts.items()
            if isinstance(k, str) and isinstance(v, int) and v > 0
        }
        if positive_counts:
            next_metadata["outage_counts"] = positive_counts
    job.metadata_json = next_metadata
    job.updated_at = datetime.now(timezone.utc)


@dataclass(frozen=True)
class ResumedWait:
    job: PdfJobResponse
    attempt: str
    selection_checksums: dict[str, dict[str, str | None]]
    uploaded_supplement: dict | None
    outage_counts: dict[str, int] = field(default_factory=dict)


def claim_paused_wait(*, job_id: UUID, user_id: int) -> ResumedWait | None:
    """Serialize resume with cancel, expiry and another tab's resume."""
    with SessionLocal() as session:
        job = session.scalar(select(PdfProcessingJob).where(
            PdfProcessingJob.id == job_id, PdfProcessingJob.user_id == user_id,
        ).with_for_update())
        if job is None:
            return None
        if job.status != PdfJobStatus.PAUSED.value or not is_supplement_add_job(job):
            raise WaitNotResumable("Only a paused supplement wait can be resumed.")
        now = datetime.now(timezone.utc)
        if _expire_wait(job, now, session=session):
            cleanup = job.metadata_json.get("spool_cleanup_pending")
            session.commit()
            if cleanup:
                clean_terminal_wait_spool(session, job_id, defer_unlink_failure=True)
            raise WaitNotResumable("The supplement wait has expired.")
        metadata = dict(job.metadata_json)
        entries = metadata.get("supplements")
        checksums = metadata.get("selection_checksums", {})
        uploaded = metadata.get("uploaded_supplement")
        raw_outage_counts = metadata.get("outage_counts")
        outage_counts = (
            {
                str(k): int(v)
                for k, v in raw_outage_counts.items()
                if isinstance(k, str) and isinstance(v, int) and v > 0
            }
            if isinstance(raw_outage_counts, dict)
            else {}
        )
        if not entries or (uploaded is None and any(
            entry["provider_file_id"] not in checksums for entry in entries if entry["state"] not in _FINAL_SUPPLEMENT_STATES
        )):
            raise WaitNotResumable("The original selection is unavailable. Cancel this wait and select the files again.")
        metadata.pop("pause_reason")
        metadata["wait_attempt"] = uuid4().hex
        job.metadata_json = metadata
        job.status = PdfJobStatus.PENDING.value
        job.updated_at = now
        job.message = "Resuming supplement wait"
        claim = ResumedWait(_to_response(job), metadata["wait_attempt"], checksums, uploaded, outage_counts)
        session.commit()
        return claim


def _expire_wait(job: PdfProcessingJob, now: datetime, *, session=None) -> bool:
    if (now - _as_utc(job.created_at)).total_seconds() < get_document_supplement_wait_max_lifetime_seconds():
        return False
    if session is not None and job.current_stage == ADDING_SUPPLEMENTS_STAGE:
        _reconcile_interrupted_adding_entries(session, job)
    _close_open_supplement_entries(job, reason=FileReason.NOT_CONVERTED_IN_TIME.value, now=now)
    job.status = PdfJobStatus.COMPLETED.value
    job.current_stage = "completed"
    job.message = "Supplement wait expired"
    job.completed_at = now
    job.progress_percentage = 100
    _store_terminal_metadata(job, metadata=None, outcome="completed", completed_at=now)
    return True


def _reconcile_stale_job(
    session,
    job: PdfProcessingJob,
    *,
    stale_after_seconds: int,
    now: datetime,
) -> bool:
    if job.status not in _ACTIVE_STATUSES:
        return False

    waiting = _is_resumable_supplement_wait(job)
    if waiting and not job.cancel_requested and _expire_wait(job, now, session=session):
        return True
    if job.status == PdfJobStatus.PAUSED.value:
        return False

    if stale_after_seconds <= 0:
        return False

    last_activity = _last_activity_timestamp(job)
    age_seconds = (now - last_activity).total_seconds()
    if age_seconds < stale_after_seconds:
        return False

    if waiting and not job.cancel_requested:
        if job.current_stage == ADDING_SUPPLEMENTS_STAGE:
            _reconcile_interrupted_adding_entries(session, job)
        _pause_wait(job, "backend_restart")
        return True

    if job.started_at is None:
        job.started_at = last_activity
    job.completed_at = now

    if job.status == PdfJobStatus.CANCEL_REQUESTED.value:
        job.status = PdfJobStatus.CANCELLED.value
        job.current_stage = "cancelled"
        job.cancel_requested = True
        job.error_message = None
        job.message = "Cancellation finalized automatically after stale inactivity"
    else:
        stale_message = (
            "Job marked failed automatically after stale inactivity; "
            "likely interrupted before terminal state update"
        )
        job.status = PdfJobStatus.FAILED.value
        job.current_stage = job.current_stage or "failed"
        job.error_message = stale_message
        job.message = stale_message

    _close_open_supplement_entries(
        job,
        reason=(
            FileReason.IMPORT_CANCELLED.value
            if job.status == PdfJobStatus.CANCELLED.value
            else FileReason.SUPPLEMENT_STAGE_FAILED.value
        ),
        now=now,
    )
    _store_terminal_metadata(
        job,
        metadata=None,
        outcome=(
            "cancelled"
            if job.status == PdfJobStatus.CANCELLED.value
            else "failed"
        ),
        completed_at=now,
    )

    _reconcile_terminal_document(session, job)
    return True


def _configure_orphan_repair_timeout(session, timeout_seconds: int) -> None:
    """Apply a transaction-local PostgreSQL timeout when supported."""
    get_bind = getattr(session, "get_bind", None)
    if not callable(get_bind):
        return
    bind = get_bind()
    if getattr(getattr(bind, "dialect", None), "name", None) != "postgresql":
        return
    session.execute(
        text("SELECT set_config('statement_timeout', :timeout, true)"),
        {"timeout": f"{timeout_seconds * 1000}ms"},
    )


def _terminalize_no_job_orphan(
    session,
    document: PDFDocument,
    *,
    now: datetime,
) -> PdfProcessingJob:
    """Create the canonical failed job and reconcile its pending document."""
    job = PdfProcessingJob(
        document_id=document.id,
        user_id=document.user_id,
        filename=document.filename,
        status=PdfJobStatus.FAILED.value,
        current_stage="failed",
        progress_percentage=0,
        message=NO_JOB_ORPHAN_FAILURE_MESSAGE,
        cancel_requested=False,
        error_message=NO_JOB_ORPHAN_FAILURE_MESSAGE,
        started_at=document.upload_timestamp,
        updated_at=now,
        completed_at=now,
    )
    _store_terminal_metadata(
        job,
        metadata=None,
        outcome="failed",
        completed_at=now,
    )
    session.add(job)
    session.flush()
    if not _reconcile_terminal_document(session, job):
        raise RuntimeError(
            f"Pending no-job orphan {document.id} could not be terminalized"
        )
    return job


def _reconcile_pending_documents_without_jobs(
    session,
    *,
    apply: bool,
    cutoff: datetime,
    batch_size: int,
    now: datetime,
) -> NoJobOrphanRepairSummary:
    """Select one bounded orphan batch and optionally reconcile it."""
    has_job = exists(
        select(PdfProcessingJob.id).where(
            PdfProcessingJob.document_id == PDFDocument.id
        )
    )
    aged_pending_without_job = (
        PDFDocument.status == "pending",
        PDFDocument.upload_timestamp <= cutoff,
        ~has_job,
    )
    # An unstarted upload never produced processed or extraction output and never
    # got pieces in the search index. A paper whose main file has any of these was
    # processed, so it is reported and never marked failed.
    was_processed = exists(
        select(PDFDocumentFile.id).where(
            PDFDocumentFile.document_id == PDFDocument.id,
            PDFDocumentFile.role == FILE_ROLE_MAIN,
            or_(
                PDFDocumentFile.processed_json_path.is_not(None),
                PDFDocumentFile.pdfx_json_path.is_not(None),
                PDFDocumentFile.chunk_index_start.is_not(None),
            ),
        )
    )
    statement = (
        select(PDFDocument)
        .where(*aged_pending_without_job, ~was_processed)
        .order_by(PDFDocument.upload_timestamp.asc(), PDFDocument.id.asc())
        .limit(batch_size)
    )
    if apply:
        statement = statement.with_for_update(skip_locked=True)

    documents = session.execute(statement).scalars().all()
    records: list[NoJobOrphanRepairRecord] = []
    for document in documents:
        job = (
            _terminalize_no_job_orphan(session, document, now=now)
            if apply
            else None
        )
        records.append(
            NoJobOrphanRepairRecord(
                document_id=str(document.id),
                upload_timestamp=document.upload_timestamp,
                status="failed" if apply else "would_fail",
                reason=NO_JOB_ORPHAN_FAILURE_MESSAGE,
                job_id=str(job.id) if job is not None else None,
            )
        )

    skipped_documents = session.execute(
        select(PDFDocument)
        .where(*aged_pending_without_job, was_processed)
        .order_by(PDFDocument.upload_timestamp.asc(), PDFDocument.id.asc())
    ).scalars().all()

    return NoJobOrphanRepairSummary(
        dry_run=not apply,
        cutoff=cutoff,
        batch_size=batch_size,
        records=tuple(records),
        skipped=tuple(
            NoJobOrphanRepairRecord(
                document_id=str(document.id),
                upload_timestamp=document.upload_timestamp,
                status="skipped",
                reason=NO_JOB_ORPHAN_SKIPPED_REASON,
            )
            for document in skipped_documents
        ),
    )


def reconcile_pending_documents_without_jobs(
    *,
    apply: bool | None = None,
    now: datetime | None = None,
) -> NoJobOrphanRepairSummary:
    """Run the bounded, idempotent manual repair with transient DB retries."""
    should_apply = (
        get_pdf_no_job_orphan_repair_apply()
        if apply is None
        else apply
    )
    current_time = _as_utc(now or datetime.now(timezone.utc))
    threshold_seconds = get_pdf_no_job_orphan_threshold_seconds()
    cutoff = current_time - timedelta(seconds=threshold_seconds)
    batch_size = get_pdf_no_job_orphan_batch_size()
    timeout_seconds = get_pdf_no_job_orphan_repair_timeout_seconds()
    retry_count = get_pdf_no_job_orphan_repair_retry_count()

    for attempt in range(retry_count + 1):
        session = SessionLocal()
        try:
            _configure_orphan_repair_timeout(session, timeout_seconds)
            summary = _reconcile_pending_documents_without_jobs(
                session,
                apply=should_apply,
                cutoff=cutoff,
                batch_size=batch_size,
                now=current_time,
            )
            if should_apply:
                session.commit()
            else:
                session.rollback()
            return summary
        except OperationalError:
            session.rollback()
            if attempt >= retry_count:
                raise
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    raise RuntimeError("No-job orphan reconciliation exhausted its retry loop")


def _violates_constraint(error: IntegrityError, name: str) -> bool:
    """Whether PostgreSQL reports ``name`` as the violated constraint or index."""

    diag = getattr(getattr(error, "orig", None), "diag", None)
    return getattr(diag, "constraint_name", None) == name


class ActiveJobExistsError(RuntimeError):
    """The paper already has an active processing job; a second one is refused."""

    def __init__(self, document_id: UUID | str) -> None:
        super().__init__(f"Document {document_id} already has an active processing job")
        self.document_id = document_id


def create_job(
    *, document_id: UUID | str, user_id: int, filename: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> PdfJobResponse:
    """Create a new pending job for a paper.

    A paper has at most one active job (``ONE_ACTIVE_JOB_PER_PAPER_INDEX``);
    a second one raises ``ActiveJobExistsError``.
    """
    session = SessionLocal()
    try:
        return create_job_in_session(
            session, document_id=document_id, user_id=user_id, filename=filename, metadata=metadata,
        )
    finally:
        session.close()


def create_job_in_session(
    session, *, document_id: UUID | str, user_id: int, filename: Optional[str] = None,
    metadata: Optional[dict] = None, current_stage: str = "pending",
) -> PdfJobResponse:
    """Create a paper's job in ``session`` and commit it.

    A caller adding a job to an existing paper locks the paper row in the same
    session first (``SELECT ... FOR UPDATE``), so stale-job recovery cannot decide
    about the paper between that lock and this insert. A second active job raises
    ``ActiveJobExistsError`` after rolling the session back.
    """
    job = PdfProcessingJob(
        document_id=_to_uuid(document_id),
        user_id=user_id,
        filename=filename,
        status=PdfJobStatus.PENDING.value,
        current_stage=current_stage,
        progress_percentage=0,
        message="Queued for background processing",
        cancel_requested=False,
        metadata_json=dict(metadata) if metadata else None,
    )
    session.add(job)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if _violates_constraint(exc, ONE_ACTIVE_JOB_PER_PAPER_INDEX):
            raise ActiveJobExistsError(document_id) from exc
        raise
    session.refresh(job)
    return _to_response(job)


def get_job(*, job_id: UUID | str, user_id: int, reconcile_stale: bool = True) -> Optional[PdfJobResponse]:
    """Return a single job owned by a user."""
    session = SessionLocal()
    try:
        statement = (
            select(PdfProcessingJob).where(
                PdfProcessingJob.id == _to_uuid(job_id),
                PdfProcessingJob.user_id == user_id,
            )
        )
        if reconcile_stale:
            statement = statement.with_for_update()
        job = session.execute(statement).scalar_one_or_none()
        if job and reconcile_stale:
            now = datetime.now(timezone.utc)
            if _reconcile_stale_job(
                session,
                job,
                stale_after_seconds=_stale_timeout_seconds(),
                now=now,
            ):
                session.commit()
                session.refresh(job)
        return _to_response(job) if job else None
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_job_by_id(*, job_id: UUID | str, reconcile_stale: bool = True) -> Optional[PdfJobResponse]:
    """Return a single job by ID for internal orchestration checks only."""
    session = SessionLocal()
    try:
        statement = (
            select(PdfProcessingJob).where(PdfProcessingJob.id == _to_uuid(job_id))
        )
        if reconcile_stale:
            statement = statement.with_for_update()
        job = session.execute(statement).scalar_one_or_none()
        if job and reconcile_stale:
            now = datetime.now(timezone.utc)
            if _reconcile_stale_job(
                session,
                job,
                stale_after_seconds=_stale_timeout_seconds(),
                now=now,
            ):
                session.commit()
                session.refresh(job)
        return _to_response(job) if job else None
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ``metadata_json["job_kind"]`` of a job that adds files to an existing paper (P7c1).
# Such a job never stands for the paper's own processing state.
JOB_KIND_KEY = "job_kind"
SUPPLEMENT_ADD_JOB_KIND = "supplement_add"
# The supplement stage of a new paper's import (P7b): it waits for the provider,
# then adds the converted files. Like an add, it never stands for the paper's state.
SUPPLEMENT_WAIT_JOB_KIND = "supplement_wait"
_FILE_JOB_KINDS = (SUPPLEMENT_ADD_JOB_KIND, SUPPLEMENT_WAIT_JOB_KIND)


def _not_an_add_job():
    return or_(
        PdfProcessingJob.metadata_json.is_(None),
        PdfProcessingJob.metadata_json[JOB_KIND_KEY].astext.is_(None),
        PdfProcessingJob.metadata_json[JOB_KIND_KEY].astext.not_in(_FILE_JOB_KINDS),
    )


def is_supplement_add_job(job: PdfJobResponse | PdfProcessingJob) -> bool:
    metadata = job.metadata if isinstance(job, PdfJobResponse) else job.metadata_json
    return bool(metadata) and metadata.get(JOB_KIND_KEY) in _FILE_JOB_KINDS


class SupplementHandoffRefusedError(RuntimeError):
    """The completed import no longer owns open queued supplements to hand off."""

    def __init__(self, job_id: UUID | str, reason: str) -> None:
        super().__init__(f"Cannot hand off supplements from job {job_id}: {reason}")
        self.job_id = job_id
        self.reason = reason


def _open_queued_supplement_entries(job: PdfProcessingJob) -> list[dict] | None:
    """Return copied persisted supplement entries if the job still owns open queued ones."""
    metadata = job.metadata_json
    if not isinstance(metadata, dict):
        return None
    raw_entries = metadata.get("supplements")
    if not isinstance(raw_entries, list) or not raw_entries:
        return None
    entries: list[dict] = []
    has_queued = False
    for entry in raw_entries:
        if not isinstance(entry, dict):
            return None
        state = entry.get("state")
        if state in _FINAL_SUPPLEMENT_STATES:
            return None
        if state == "queued":
            has_queued = True
        entries.append(dict(entry))
    return entries if has_queued else None


def complete_import_and_start_supplement_wait(
    *,
    job_id: UUID | str,
    document_id: UUID | str,
    user_id: int,
    message: Optional[str] = None,
    metadata: Optional[dict] = None,
    selection_checksums: dict[str, dict[str, str | None]],
) -> tuple[Optional[PdfJobResponse], Optional[PdfJobResponse]]:
    """Atomically complete an import job and hand off or close its queued supplements.

    Runs in one row-locked transaction:
    - Locks the import job row first (matching cancel/fail lock order). If the job is
      already terminal (cancelled/failed/completed elsewhere), returns it untouched
      with ``stage_job=None`` so a late worker can never overwrite terminal outcomes
      or reopen supplements.
    - Otherwise transitions the import job to ``completed`` and reads its persisted
      open ``queued`` entries in ``metadata.supplements``:
      1. If ``source_job.cancel_requested`` is True, closes those queued entries on
         the completed import job as ``import_cancelled`` and returns ``stage_job=None``
         (never launching a new supplement stage after a live cancel landed).
      2. Else if the paper lock is acquired and no other active job conflicts,
         transfers those persisted entries to a newly created ``supplement_wait``
         stage job (removing ``supplements`` from the completed import job).
      3. Else (paper is busy or missing), closes those entries directly on the
         completed import job as ``paper_busy_when_ready`` in the same transaction.
    """
    from src.lib.document_files.paper_lock import try_lock_paper_for_add

    doc_uuid = _to_uuid(document_id)
    session = SessionLocal()
    try:
        source_job = session.execute(
            select(PdfProcessingJob)
            .where(PdfProcessingJob.id == _to_uuid(job_id))
            .with_for_update()
        ).scalar_one_or_none()
        if source_job is None:
            session.rollback()
            return None, None
        if source_job.document_id != doc_uuid:
            session.rollback()
            raise ValueError(f"Import job {job_id} does not belong to document {document_id}")
        if source_job.status in _TERMINAL_STATUSES:
            session.rollback()
            return _to_response(source_job), None

        now = datetime.now(timezone.utc)
        if source_job.started_at is None:
            source_job.started_at = now
        source_job.completed_at = now
        source_job.status = PdfJobStatus.COMPLETED.value
        source_job.current_stage = "completed"
        source_job.progress_percentage = 100
        source_job.message = message or "Processing completed"
        source_job.error_message = None
        _store_terminal_metadata(
            source_job,
            metadata=metadata,
            outcome="completed",
            completed_at=now,
        )

        handoff_entries = _open_queued_supplement_entries(source_job)
        if not handoff_entries:
            session.commit()
            session.refresh(source_job)
            return _to_response(source_job), None

        if source_job.cancel_requested:
            _close_open_supplement_entries(
                source_job,
                reason=FileReason.IMPORT_CANCELLED.value,
                now=now,
            )
            session.commit()
            session.refresh(source_job)
            return _to_response(source_job), None

        source_metadata = dict(source_job.metadata_json or {})

        # Flush completion first so ONE_ACTIVE_JOB_PER_PAPER_INDEX releases source_job's active slot.
        session.flush()

        stage_job: Optional[PdfProcessingJob] = None
        if try_lock_paper_for_add(session, doc_uuid):
            paper = session.execute(
                select(PDFDocument).where(PDFDocument.id == doc_uuid).with_for_update()
            ).scalar_one_or_none()
            if paper is not None:
                candidate_stage = PdfProcessingJob(
                    document_id=doc_uuid,
                    user_id=user_id,
                    filename=paper.filename,
                    status=PdfJobStatus.PENDING.value,
                    current_stage=WAITING_FOR_SUPPLEMENTS_STAGE,
                    progress_percentage=0,
                    message="Queued for background processing",
                    cancel_requested=False,
                    metadata_json={
                        JOB_KIND_KEY: SUPPLEMENT_WAIT_JOB_KIND,
                        "supplements": handoff_entries,
                        "selection_checksums": selection_checksums,
                    },
                )
                try:
                    with session.begin_nested():
                        session.add(candidate_stage)
                        session.flush()
                    stage_job = candidate_stage
                except IntegrityError as exc:
                    if not _violates_constraint(exc, ONE_ACTIVE_JOB_PER_PAPER_INDEX):
                        raise

        if stage_job is not None:
            source_metadata.pop("supplements", None)
            source_job.metadata_json = source_metadata or None
            session.commit()
            session.refresh(source_job)
            session.refresh(stage_job)
            return _to_response(source_job), _to_response(stage_job)

        observed_at = now.isoformat()
        source_metadata["supplements"] = [
            (
                {
                    **entry,
                    "state": "left_out",
                    "reason_code": FileReason.PAPER_BUSY_WHEN_READY.value,
                    "observed_at": observed_at,
                }
                if entry.get("state") not in _FINAL_SUPPLEMENT_STATES
                else entry
            )
            for entry in handoff_entries
        ]
        source_job.metadata_json = source_metadata
        session.commit()
        session.refresh(source_job)
        return _to_response(source_job), None
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def start_supplement_wait_job(
    *,
    document_id: UUID | str,
    user_id: int,
    supplements: Optional[list[dict]] = None,
    source_job_id: Optional[UUID | str] = None,
) -> PdfJobResponse:
    """Create the job of a new paper's supplement stage, once its import job has completed.

    Ordered against a delete of the same paper by the paper's lock (never waiting
    for it). Raises ``ActiveJobExistsError`` when the paper already has an active
    job, or a delete or an add holds its lock. When ``source_job_id`` is provided,
    the locked source job must match ``document_id``, be ``completed`` without
    ``cancel_requested``, and still own open ``queued`` entries in
    ``metadata.supplements``; those persisted entries are transferred atomically
    and cleared from the source job (so a late worker after cancel/failure can
    never overwrite terminal outcomes or reopen supplements).
    """
    from src.lib.document_files.paper_lock import try_lock_paper_for_add

    doc_uuid = _to_uuid(document_id)
    session = SessionLocal()
    try:
        source_job: Optional[PdfProcessingJob] = None
        transferred_supplements: Optional[list[dict]] = None
        if source_job_id is not None:
            source_job = session.execute(
                select(PdfProcessingJob)
                .where(PdfProcessingJob.id == _to_uuid(source_job_id))
                .with_for_update()
            ).scalar_one_or_none()
            if source_job is None:
                session.rollback()
                raise SupplementHandoffRefusedError(source_job_id, "source job not found")
            if source_job.document_id != doc_uuid:
                session.rollback()
                raise SupplementHandoffRefusedError(source_job_id, "source job belongs to another document")
            if source_job.status != PdfJobStatus.COMPLETED.value:
                session.rollback()
                raise SupplementHandoffRefusedError(
                    source_job_id, f"source job status is {source_job.status}"
                )
            if source_job.cancel_requested:
                session.rollback()
                raise SupplementHandoffRefusedError(source_job_id, "source job cancellation was requested")
            transferred_supplements = _open_queued_supplement_entries(source_job)
            if not transferred_supplements:
                session.rollback()
                raise SupplementHandoffRefusedError(
                    source_job_id, "source job owns no open queued supplements"
                )
        if not try_lock_paper_for_add(session, doc_uuid):
            session.rollback()
            raise ActiveJobExistsError(document_id)
        paper = session.execute(
            select(PDFDocument).where(PDFDocument.id == doc_uuid).with_for_update()
        ).scalar_one_or_none()
        if paper is None:
            session.rollback()
            raise ActiveJobExistsError(document_id)
        if source_job is not None:
            updated_source_metadata = dict(source_job.metadata_json or {})
            updated_source_metadata.pop("supplements", None)
            source_job.metadata_json = updated_source_metadata or None
        metadata: dict = {JOB_KIND_KEY: SUPPLEMENT_WAIT_JOB_KIND}
        stage_supplements = (
            transferred_supplements if source_job is not None else supplements
        )
        if stage_supplements:
            metadata["supplements"] = list(stage_supplements)
        # Born in the waiting stage, so a delete can end it from its first moment
        # (queued or not), never only after its first poll.
        return create_job_in_session(
            session, document_id=doc_uuid, user_id=user_id, filename=paper.filename,
            metadata=metadata,
            current_stage=WAITING_FOR_SUPPLEMENTS_STAGE,
        )
    finally:
        session.close()


# Written before submission so a replay cannot start a second conversion.
CONVERSION_REQUESTS_KEY = "provider_conversion_requests"


def conversion_requests_sent(job: PdfJobResponse | None) -> dict[str, str]:
    """What the job records as sent: ``{kind: ISO time}``."""
    if job is None:
        return {}
    return dict((job.metadata or {}).get(CONVERSION_REQUESTS_KEY) or {})


def record_provider_conversion_request(*, job_id: UUID | str) -> bool:
    """Claim a request under the job lock. Only a live, uncancelled owner can send it."""
    session = SessionLocal()
    try:
        job = session.execute(
            select(PdfProcessingJob).where(PdfProcessingJob.id == _to_uuid(job_id)).with_for_update()
        ).scalar_one_or_none()
        if job is None or job.status not in _ACTIVE_STATUSES or job.status == PdfJobStatus.PAUSED.value:
            return False
        _require_current_attempt(job)
        if job.cancel_requested or job.status == PdfJobStatus.CANCEL_REQUESTED.value:
            raise PDFCancellationError("Processing cancelled by user request")
        metadata = dict(job.metadata_json or {})
        requests = dict(metadata.get(CONVERSION_REQUESTS_KEY) or {})
        if "on_demand_sent_at" in requests:
            return False
        requests["on_demand_sent_at"] = datetime.now(timezone.utc).isoformat()
        metadata[CONVERSION_REQUESTS_KEY] = requests
        job.metadata_json = metadata
        session.commit()
        return True
    finally:
        session.close()


def is_waiting_supplement_stage(job: PdfJobResponse | None) -> bool:
    """Whether ``job`` is waiting for supplements and can be ended for deletion."""
    return (
        job is not None
        and job.status in _ACTIVE_STATUSES
        and job.current_stage == WAITING_FOR_SUPPLEMENTS_STAGE
        and (job.metadata or {}).get(JOB_KIND_KEY) in _FILE_JOB_KINDS
    )


def end_supplement_wait_for_delete(
    *,
    document_id: UUID | str,
    user_id: int,
    connection: object | None = None,
) -> bool:
    """A delete of the paper ends its supplement stage while it only waits for the provider.

    Finalizes the paper's active supplement-wait job as cancelled (the stage then
    writes nothing more) and returns True. While the stage is adding files, or for
    any other job, nothing changes and the delete keeps refusing.
    """
    from src.lib.document_files.paper_lock import open_paper_lock_session

    bound_session = open_paper_lock_session(connection)
    session = bound_session if bound_session is not None else SessionLocal()
    try:
        job = session.execute(
            select(PdfProcessingJob).where(
                PdfProcessingJob.document_id == _to_uuid(document_id),
                PdfProcessingJob.user_id == user_id,
                PdfProcessingJob.status.in_(tuple(_ACTIVE_STATUSES)),
            ).with_for_update()
        ).scalar_one_or_none()
        if (
            job is None
            or (job.metadata_json or {}).get(JOB_KIND_KEY) not in _FILE_JOB_KINDS
            or job.current_stage != WAITING_FOR_SUPPLEMENTS_STAGE
        ):
            session.rollback()
            return False
        job.cancel_requested = True
        _finalize_cancelled(session, job, now=datetime.now(timezone.utc))
        session.commit()
        if (job.metadata_json or {}).get("spool_cleanup_pending"):
            clean_terminal_wait_spool(session, job.id)
        return True
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_active_job_for_document(
    *,
    document_id: UUID | str,
    reconcile_stale: bool = False,
    connection: object | None = None,
) -> Optional[PdfJobResponse]:
    """Return the job holding the active slot for a document, including a paused wait."""
    from src.lib.document_files.paper_lock import open_paper_lock_session

    bound_session = open_paper_lock_session(connection)
    session = bound_session if bound_session is not None else SessionLocal()
    try:
        statement = select(PdfProcessingJob).where(
            PdfProcessingJob.document_id == _to_uuid(document_id),
            PdfProcessingJob.status.in_(tuple(_ACTIVE_STATUSES)),
        )
        if reconcile_stale:
            statement = statement.with_for_update()
        job = session.execute(statement).scalar_one_or_none()
        if job and reconcile_stale:
            now = datetime.now(timezone.utc)
            if _reconcile_stale_job(
                session,
                job,
                stale_after_seconds=_stale_timeout_seconds(),
                now=now,
            ):
                session.commit()
                session.refresh(job)
        return _to_response(job) if (job and job.status in _ACTIVE_STATUSES) else None
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_latest_job_for_document(
    *,
    document_id: UUID | str,
    user_id: int,
    reconcile_stale: bool = True,
    connection: object | None = None,
) -> Optional[PdfJobResponse]:
    """Return the most recent job of any kind for a document owned by user (the delete's check)."""
    return _latest_job(
        document_id=document_id,
        user_id=user_id,
        reconcile_stale=reconcile_stale,
        paper_jobs_only=False,
        connection=connection,
    )


def get_latest_paper_job_for_document(
    *,
    document_id: UUID | str,
    user_id: int,
    reconcile_stale: bool = True,
    connection: object | None = None,
) -> Optional[PdfJobResponse]:
    """The most recent job that processes the paper itself: jobs adding files to it are left out.

    Every reading of a paper's processing status uses this one, so an add (running,
    failed or cancelled) never shows the paper as processing, failed or cancelled.
    """
    return _latest_job(
        document_id=document_id,
        user_id=user_id,
        reconcile_stale=reconcile_stale,
        paper_jobs_only=True,
        connection=connection,
    )


def _latest_job(
    *,
    document_id: UUID | str,
    user_id: int,
    reconcile_stale: bool,
    paper_jobs_only: bool,
    connection: object | None = None,
) -> Optional[PdfJobResponse]:
    from src.lib.document_files.paper_lock import open_paper_lock_session

    bound_session = open_paper_lock_session(connection)
    session = bound_session if bound_session is not None else SessionLocal()
    try:
        statement = (
            select(PdfProcessingJob)
            .where(
                PdfProcessingJob.document_id == _to_uuid(document_id),
                PdfProcessingJob.user_id == user_id,
            )
            .order_by(*_JOB_CREATION_ORDERING)
            .limit(1)
        )
        if paper_jobs_only:
            statement = statement.where(_not_an_add_job())
        if reconcile_stale:
            statement = statement.with_for_update()
        job = session.execute(statement).scalar_one_or_none()
        if job and reconcile_stale:
            now = datetime.now(timezone.utc)
            if _reconcile_stale_job(
                session,
                job,
                stale_after_seconds=_stale_timeout_seconds(),
                now=now,
            ):
                session.commit()
                session.refresh(job)
        return _to_response(job) if job else None
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _observe_abandoned_snapshot(task: asyncio.Task) -> None:
    _pending_snapshots.discard(task)
    if task.cancelled():
        return
    try:
        task.result()
    except Exception:
        try:
            report_runtime_exception(
                sanitized_runtime_error("Abandoned PDF job snapshot failed"),
                component="pdf_jobs",
                operation="abandoned_snapshot_failed",
            )
        except Exception:
            logger.warning(
                "Failed to report abandoned PDF job snapshot failure",
                extra={"sentry_skip_event": True},
            )


async def snapshot_jobs_async(
    *, user_id: int, window_days: int = 7, limit: int = 50,
) -> list[PdfJobResponse]:
    """Let live callers own failures; observe workers abandoned by cancellation."""
    task = asyncio.create_task(asyncio.to_thread(
        snapshot_jobs, user_id=user_id, window_days=window_days, limit=limit,
    ))
    _pending_snapshots.add(task)
    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(_observe_abandoned_snapshot)
        raise
    except BaseException:
        _pending_snapshots.discard(task)
        raise
    else:
        _pending_snapshots.discard(task)
        return result


def snapshot_jobs(*, user_id: int, window_days: int = 7, limit: int = 50) -> list[PdfJobResponse]:
    """Read one bounded page without counts, reconciliation, or writes.

    The caller runs this entire operation in a worker: no session or ORM row
    escapes, including when querying or DTO conversion fails.
    """
    session = SessionLocal()
    try:
        since = datetime.now(timezone.utc) - timedelta(days=max(1, min(window_days, 90)))
        rows = session.execute(
            select(PdfProcessingJob).where(
                PdfProcessingJob.user_id == user_id,
                PdfProcessingJob.created_at >= since,
            ).order_by(*_JOB_CREATION_ORDERING).limit(max(1, min(limit, 200)))
        ).scalars().all()
        return [_to_response(row) for row in rows]
    finally:
        session.close()


def list_jobs(
    *,
    user_id: int,
    window_days: int = 7,
    statuses: Optional[Iterable[str]] = None,
    document_id: Optional[UUID | str] = None,
    limit: int = 50,
    offset: int = 0,
    reconcile_stale: bool = True,
) -> PdfJobListResponse:
    """List user jobs within a time window, newest first.

    When ``statuses`` requests strictly active statuses (``pending``, ``running``,
    ``cancel_requested``), the ``window_days`` creation cutoff is skipped so a long-lived
    active job is never hidden by the history window.
    """
    session = SessionLocal()
    try:
        window_days = max(1, min(window_days, 90))
        since = datetime.now(timezone.utc) - timedelta(days=window_days)
        status_values = [str(s).strip().lower() for s in (statuses or []) if str(s).strip()]
        active_only_query = bool(status_values) and set(status_values).issubset(_ACTIVE_STATUSES)
        document_uuid = _to_uuid(document_id) if document_id is not None else None

        if reconcile_stale:
            stale_after_seconds = _stale_timeout_seconds()
            now = datetime.now(timezone.utc)
            stale_stmt = select(PdfProcessingJob).where(
                PdfProcessingJob.user_id == user_id,
                PdfProcessingJob.status.in_(tuple(_ACTIVE_STATUSES)),
            )
            if not active_only_query:
                stale_stmt = stale_stmt.where(PdfProcessingJob.created_at >= since)
            if document_uuid is not None:
                stale_stmt = stale_stmt.where(PdfProcessingJob.document_id == document_uuid)
            active_rows = session.execute(stale_stmt.with_for_update()).scalars().all()
            changed = False
            for row in active_rows:
                changed = _reconcile_stale_job(
                    session,
                    row,
                    stale_after_seconds=stale_after_seconds,
                    now=now,
                ) or changed
            if changed:
                session.commit()

        stmt = select(PdfProcessingJob).where(PdfProcessingJob.user_id == user_id)
        count_stmt = select(func.count(PdfProcessingJob.id)).where(
            PdfProcessingJob.user_id == user_id
        )

        if not active_only_query:
            stmt = stmt.where(PdfProcessingJob.created_at >= since)
            count_stmt = count_stmt.where(PdfProcessingJob.created_at >= since)

        if document_uuid is not None:
            stmt = stmt.where(PdfProcessingJob.document_id == document_uuid)
            count_stmt = count_stmt.where(PdfProcessingJob.document_id == document_uuid)

        if status_values:
            stmt = stmt.where(PdfProcessingJob.status.in_(status_values))
            count_stmt = count_stmt.where(PdfProcessingJob.status.in_(status_values))

        total = session.execute(count_stmt).scalar_one()
        rows = session.execute(
            stmt.order_by(*_JOB_CREATION_ORDERING)
            .offset(max(0, offset))
            .limit(max(1, min(limit, 200)))
        ).scalars().all()

        return PdfJobListResponse(
            jobs=[_to_response(row) for row in rows],
            total=int(total),
            limit=max(1, min(limit, 200)),
            offset=max(0, offset),
        )
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def is_cancel_requested(
    *,
    job_id: UUID | str,
    document_id: Optional[UUID | str] = None,
) -> bool:
    """Check if cancellation has been requested for a job."""
    session = SessionLocal()
    try:
        job = session.execute(
            select(PdfProcessingJob).where(PdfProcessingJob.id == _to_uuid(job_id))
        ).scalar_one_or_none()
        if not job:
            return False
        if document_id is not None and job.document_id != _to_uuid(document_id):
            return False
        return bool(job.cancel_requested)
    finally:
        session.close()


def request_cancel(*, job_id: UUID | str, user_id: int) -> Optional[PdfJobResponse]:
    """Mark a job as cancel-requested (idempotent for terminal jobs)."""
    session = SessionLocal()
    try:
        job = session.execute(
            select(PdfProcessingJob).where(
                PdfProcessingJob.id == _to_uuid(job_id),
                PdfProcessingJob.user_id == user_id,
            ).with_for_update()
        ).scalar_one_or_none()
        if not job:
            return None

        if job.status not in _TERMINAL_STATUSES:
            now = datetime.now(timezone.utc)
            job.cancel_requested = True
            if job.status == PdfJobStatus.PAUSED.value or _polling_stopped(job, now=now):
                # No task will see the flag (a backend restart ended the
                # wait), so the cancel is finalized here, freeing the paper.
                _finalize_cancelled(session, job, now=now)
            else:
                if job.status != PdfJobStatus.CANCEL_REQUESTED.value:
                    job.status = PdfJobStatus.CANCEL_REQUESTED.value
                if not job.message:
                    job.message = "Cancellation requested"
            session.commit()
            session.refresh(job)

        if (job.metadata_json or {}).get("spool_cleanup_pending"):
            clean_terminal_wait_spool(session, job.id, defer_unlink_failure=True)
            session.refresh(job)
        return _to_response(job)
    finally:
        session.close()


def _polling_stopped(job: PdfProcessingJob, *, now: datetime) -> bool:
    """Whether a job in a polling stage has recorded no poll for too long."""
    if job.current_stage not in _POLLING_STAGES:
        return False
    # Each polling stage records activity at least once per its own interval.
    interval_seconds = (
        get_document_supplement_listing_poll_seconds()
        if job.current_stage == WAITING_FOR_SUPPLEMENTS_STAGE
        else get_document_source_poll_interval_seconds()
    )
    dead_after_seconds = get_document_source_dead_wait_polls() * (
        interval_seconds + 2 * get_document_source_request_timeout_seconds()
    )
    return (now - _last_activity_timestamp(job)).total_seconds() > dead_after_seconds


def _has_waiting_supplement_entries(job: PdfProcessingJob) -> bool:
    metadata = job.metadata_json
    if not isinstance(metadata, dict):
        return False
    entries = metadata.get("supplements")
    if not isinstance(entries, list):
        return False
    return any(isinstance(entry, dict) and entry.get("state") == "waiting" for entry in entries)


def is_stale_adding_supplement_job(job: PdfProcessingJob, *, now: datetime) -> bool:
    """Whether a job in ``adding_supplements`` has exceeded the stale-inactivity bound."""
    if job.current_stage != ADDING_SUPPLEMENTS_STAGE:
        return False
    stale_seconds = _stale_timeout_seconds()
    return stale_seconds > 0 and (now - _last_activity_timestamp(job)).total_seconds() > stale_seconds


def supplement_wait_active(session, document_id: UUID | str) -> bool:
    """Whether a living import is waiting for the provider to convert this paper's supplements.

    For the reading outline: a job of the paper in the supplement-wait stage,
    queued (``pending``: behind the limit on simultaneous stages, or before its
    first heartbeat) or polling (``running``), whose last activity is recent by
    the same test as the dead-wait cancel — or currently in ``adding_supplements``
    for an already-converted supplement while other chosen supplements are still
    in ``waiting`` and the adding worker is still live. A job asked to stop, or
    ended by any route, does not count. Uses the caller's session; never cached.
    """
    job = session.execute(
        select(PdfProcessingJob).where(
            PdfProcessingJob.document_id == _to_uuid(document_id),
            PdfProcessingJob.status.in_((PdfJobStatus.PENDING.value, PdfJobStatus.RUNNING.value)),
            PdfProcessingJob.current_stage.in_((WAITING_FOR_SUPPLEMENTS_STAGE, ADDING_SUPPLEMENTS_STAGE)),
        )
    ).scalar_one_or_none()
    if job is None:
        return False
    now = datetime.now(timezone.utc)
    if job.current_stage == ADDING_SUPPLEMENTS_STAGE:
        return _has_waiting_supplement_entries(job) and not is_stale_adding_supplement_job(job, now=now)
    return not _polling_stopped(job, now=now)


def _finalize_cancelled(session, job: PdfProcessingJob, *, now: datetime) -> None:
    """Make a user's cancel terminal in this transaction, as the task would."""
    if job.started_at is None:
        job.started_at = _last_activity_timestamp(job)
    job.status = PdfJobStatus.CANCELLED.value
    job.current_stage = "cancelled"
    job.completed_at = now
    job.error_message = None
    job.message = "Processing cancelled by user request"
    _close_open_supplement_entries(job, reason=FileReason.IMPORT_CANCELLED.value, now=now)
    _store_terminal_metadata(job, metadata=None, outcome="cancelled", completed_at=now)
    _reconcile_terminal_document(session, job)


def touch_pending_jobs(*, job_ids: Iterable[UUID | str]) -> int:
    """Record activity on jobs still queued (``pending``) behind a running one.

    A started job records its own activity; only queued ones are touched.
    Returns how many were touched.
    """
    ids = [_to_uuid(job_id) for job_id in job_ids]
    if not ids:
        return 0
    session = SessionLocal()
    try:
        result = session.execute(
            update(PdfProcessingJob)
            .where(
                PdfProcessingJob.id.in_(ids),
                PdfProcessingJob.status == PdfJobStatus.PENDING.value,
            )
            .values(updated_at=func.now())
            .execution_options(synchronize_session=False)
        )
        session.commit()
        return result.rowcount
    finally:
        session.close()


def set_process_id(*, job_id: UUID | str, process_id: str) -> Optional[PdfJobResponse]:
    """Persist upstream PDFX process ID for job tracing."""
    session = SessionLocal()
    try:
        job = session.execute(
            select(PdfProcessingJob).where(PdfProcessingJob.id == _to_uuid(job_id)).with_for_update()
        ).scalar_one_or_none()
        if not job:
            return None

        if process_id:
            job.process_id = process_id
            session.commit()
            session.refresh(job)

        return _to_response(job)
    finally:
        session.close()


def update_progress(
    *,
    job_id: UUID | str,
    stage: Optional[str] = None,
    progress_percentage: Optional[int] = None,
    message: Optional[str] = None,
    status: Optional[str] = None,
    metadata: Optional[dict] = None,
    document_id: Optional[UUID | str] = None,
) -> Optional[PdfJobResponse]:
    """Update job progress details while it is active."""
    session = SessionLocal()
    try:
        job = session.execute(
            select(PdfProcessingJob).where(PdfProcessingJob.id == _to_uuid(job_id)).with_for_update()
        ).scalar_one_or_none()
        if not job:
            return None
        if document_id is not None and job.document_id != _to_uuid(document_id):
            return None

        _require_current_attempt(job)
        if job.status in _TERMINAL_STATUSES:
            return _to_response(job)

        if stage:
            job.current_stage = str(stage)
        clamped = _clamp_progress(progress_percentage)
        if clamped is not None:
            job.progress_percentage = clamped
        if message:
            job.message = message
        if metadata is not None:
            current_metadata = dict(job.metadata_json or {})
            current_metadata.update(metadata)
            job.metadata_json = current_metadata

        requested_status = (status or "").strip().lower() or PdfJobStatus.RUNNING.value
        if job.cancel_requested and requested_status == PdfJobStatus.RUNNING.value:
            requested_status = PdfJobStatus.CANCEL_REQUESTED.value
        job.status = requested_status

        now = datetime.now(timezone.utc)
        if job.started_at is None and job.status in {PdfJobStatus.RUNNING.value, PdfJobStatus.CANCEL_REQUESTED.value}:
            job.started_at = now
        if job.current_stage in _POLLING_STAGES:
            # A provider wait's every poll is activity, even when no other
            # column changes (it repeats the same answer): ``onupdate`` alone
            # would not fire, and the dead-wait cancel and the stale sweep
            # would take a living wait for a dead one. Other stages keep
            # ``onupdate`` (a write only when something changed).
            job.updated_at = now

        session.commit()
        session.refresh(job)
        return _to_response(job)
    finally:
        session.close()


def mark_completed_in_session(
    session,
    *,
    job_id: UUID | str,
    message: Optional[str] = None,
    metadata: Optional[dict] = None,
    document_id: Optional[UUID | str] = None,
    reject_if_cancelled: bool = False,
) -> tuple[Optional[PdfProcessingJob], bool]:
    """Mark a job terminal success state inside the caller's open transaction.

    Returns ``(job, updated)`` where ``updated`` is True when an active job was
    transitioned to completed. When ``document_id`` is provided, a job owned by
    another document is left untouched. When ``reject_if_cancelled`` is True, an
    active job with ``cancel_requested=True`` is left untouched.
    """
    job = session.execute(
        select(PdfProcessingJob).where(PdfProcessingJob.id == _to_uuid(job_id)).with_for_update()
    ).scalar_one_or_none()
    if not job:
        return None, False
    if document_id is not None and job.document_id != _to_uuid(document_id):
        return job, False
    _require_current_attempt(job)
    if job.status in _TERMINAL_STATUSES:
        return job, False
    if reject_if_cancelled and job.cancel_requested:
        return job, False

    now = datetime.now(timezone.utc)
    if job.started_at is None:
        job.started_at = now
    job.completed_at = now
    job.status = PdfJobStatus.COMPLETED.value
    job.current_stage = "completed"
    job.progress_percentage = 100
    job.message = message or "Processing completed"
    job.error_message = None
    _store_terminal_metadata(
        job,
        metadata=metadata,
        outcome="completed",
        completed_at=now,
    )
    return job, True


def mark_completed(
    *,
    job_id: UUID | str,
    message: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> Optional[PdfJobResponse]:
    """Mark job terminal success state."""
    session = SessionLocal()
    try:
        job, updated = mark_completed_in_session(
            session,
            job_id=job_id,
            message=message,
            metadata=metadata,
        )
        if not job:
            return None
        if updated:
            session.commit()
            session.refresh(job)
        return _to_response(job)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def mark_failed(
    *,
    job_id: UUID | str,
    message: str,
    stage: Optional[str] = None,
    metadata: Optional[dict] = None,
    supplement_failure_reason: str = FileReason.SUPPLEMENT_STAGE_FAILED.value,
    document_id: Optional[UUID | str] = None,
    reconcile_document: bool = True,
    respect_cancel_requested: bool = False,
) -> Optional[PdfJobResponse]:
    """Mark job terminal failure state."""
    session = SessionLocal()
    try:
        job = session.execute(
            select(PdfProcessingJob).where(PdfProcessingJob.id == _to_uuid(job_id)).with_for_update()
        ).scalar_one_or_none()
        if not job:
            return None
        if document_id is not None and job.document_id != _to_uuid(document_id):
            return None
        _require_current_attempt(job)
        if job.status in _TERMINAL_STATUSES:
            if reconcile_document and _reconcile_terminal_document(session, job):
                session.commit()
                session.refresh(job)
            return _to_response(job)

        now = datetime.now(timezone.utc)
        if job.started_at is None:
            job.started_at = now
        job.completed_at = now
        if respect_cancel_requested and job.cancel_requested:
            job.status = PdfJobStatus.CANCELLED.value
            job.current_stage = "cancelled"
            job.message = "Cancelled by user"
            job.error_message = None
            _store_terminal_metadata(
                job,
                metadata=None,
                outcome="cancelled",
                completed_at=now,
            )
            _close_open_supplement_entries(
                job,
                reason=FileReason.IMPORT_CANCELLED.value,
                now=now,
            )
            if reconcile_document:
                _reconcile_terminal_document(session, job)
            session.commit()
            session.refresh(job)
            return _to_response(job)

        job.status = PdfJobStatus.FAILED.value
        job.current_stage = stage or job.current_stage or "failed"
        job.error_message = (message or "Processing failed")[
            :get_pdf_job_error_message_max_chars()
        ]
        job.message = job.error_message
        _store_terminal_metadata(
            job,
            metadata=metadata,
            outcome="failed",
            completed_at=now,
        )
        _close_open_supplement_entries(
            job,
            reason=supplement_failure_reason,
            now=now,
        )

        if reconcile_document:
            _reconcile_terminal_document(session, job)
        session.commit()
        session.refresh(job)
        return _to_response(job)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def mark_cancelled(
    *,
    job_id: UUID | str,
    reason: Optional[str] = None,
    metadata: Optional[dict] = None,
    document_id: Optional[UUID | str] = None,
    reconcile_document: bool = True,
) -> Optional[PdfJobResponse]:
    """Mark job terminal cancelled state."""
    session = SessionLocal()
    try:
        job = session.execute(
            select(PdfProcessingJob).where(PdfProcessingJob.id == _to_uuid(job_id)).with_for_update()
        ).scalar_one_or_none()
        if not job:
            return None
        if document_id is not None and job.document_id != _to_uuid(document_id):
            return None
        _require_current_attempt(job)
        if job.status in _TERMINAL_STATUSES:
            if reconcile_document and _reconcile_terminal_document(session, job):
                session.commit()
                session.refresh(job)
            return _to_response(job)

        now = datetime.now(timezone.utc)
        if job.started_at is None:
            job.started_at = now
        job.completed_at = now
        job.cancel_requested = True
        job.status = PdfJobStatus.CANCELLED.value
        job.current_stage = "cancelled"
        job.message = reason or "Cancelled by user"
        job.error_message = None
        _store_terminal_metadata(
            job,
            metadata=metadata,
            outcome="cancelled",
            completed_at=now,
        )
        _close_open_supplement_entries(
            job,
            reason=FileReason.IMPORT_CANCELLED.value,
            now=now,
        )

        if reconcile_document:
            _reconcile_terminal_document(session, job)
        session.commit()
        session.refresh(job)
        return _to_response(job)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
