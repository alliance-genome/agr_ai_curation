"""Manual supplement upload onto any completed owned paper (local or upstream provider).

Supports:
- Local non-PDF uploads (``.xlsx``, ``.docx``, ``.csv``, ``.tsv``, ``.txt``, ``.md``):
  validated, converted to Markdown in pure Python, checked with the canonical R1-R7
  assessment rules, indexed into Weaviate, and committed to ``pdf_document_files``
  synchronously within the request.
- Local PDF uploads (``.pdf``):
  validated structurally synchronously, spooled to document storage, and extracted
  through the local PDFX service in a durable background ``supplement_add`` job so
  real page numbers are preserved without holding an HTTP request open.
- Upstream provider uploads (Option A: ``save_to_provider=True``):
  uploaded synchronously using the curator's own bearer token so HTTP 422/401
  rejections surface immediately with ``can_retry_local_only``. Formats the provider
  converts trigger a provider conversion request and finish in a background job;
  formats the provider stores raw without conversion are indexed locally while
  retaining the provider's artifact provenance.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import BackgroundTasks, UploadFile
from sqlalchemy import exists, select

from src.config import get_pdf_storage_path
from src.lib.curation_workspace.document_reference import effective_document_reference
from src.lib.document_files.paper_lock import try_lock_paper_for_add
from src.lib.document_files.service import (
    DocumentFileError,
    FileRangeMissingError,
    mark_files_ready,
)
from src.lib.document_files.supplement_converter import (
    ConvertedSupplementMarkdown,
    SupplementValidationError,
    ValidatedSupplementName,
    ValidatedUploadedPdf,
    convert_supplement_to_markdown,
    iter_allowed_extensions_with_dot,
    iter_legacy_extensions_with_dot,
    max_upload_bytes_for_extension,
    strip_element_page_numbers,
    validate_supplement_filename,
    validate_uploaded_pdf_bytes,
)
from src.lib.document_sources.access import DocumentSourceRequestContext
from src.lib.document_sources.file_assessment import (
    FileAssessment,
    FileProfile,
    OmittedSheet,
    SheetAssessmentSummary,
    assess_converted_file,
    filter_workbook_markdown,
    normalize_md5,
)
from src.lib.document_sources.file_listing import (
    ProviderFileDownloadFailure,
    converted_text_access_allowed,
    current_file_check_limits,
    download_provider_file,
    report_page_provenance_outage,
)
from src.lib.document_sources.file_reasons import FileReason, SupplementState
from src.lib.document_sources.import_selection import (
    page_provenance_artifact_for_converted_text,
    poll_conversion_status,
)
from src.lib.document_sources.ingestion import (
    DocumentSourceMarkdownValidationError,
    _save_processed_json,
    _save_source_markdown,
    prepare_file_pieces,
    provider_markdown_to_pipeline_elements,
    store_file_pieces,
    structural_sections,
)
from src.lib.document_sources.models import (
    DocumentSourceAccessDenied,
    DocumentSourceConfigError,
    DocumentSourceError,
    DocumentSourceLoginExpired,
    DocumentSourceProvider,
    DocumentSourceUnavailable,
    DocumentSourceUploadRejected,
    ProviderBearerKind,
    SourceArtifact,
    SourceArtifactFormat,
    SourceConversionFileStatus,
    SourceConversionResult,
    SourceConversionStatus,
    SourceSupplementUploadResult,
)
from src.lib.document_sources.registry import (
    get_configured_document_source_provider,
    get_document_source_provider_capabilities,
    get_document_source_provider_metadata,
)
from src.lib.document_sources.supplement_add import (
    _NOT_LIVE,
    _after_add,
    _cancel_checkpoint,
    _close_provider,
    _download_page_provenance,
    _drain_after_cancel,
    _finish_mutation,
    _Leftover,
    _remove_leftovers,
    _report_supplement_failure,
    _scoped_file_hash,
    _spool_directory,
    _undo,
    _write_job_terminal_state,
)
from src.lib.document_sources.supplement_wait import (
    UnclassifiableConversionAnswer,
    conversion_answer_is_final,
)
from src.lib.exceptions import PDFCancellationError
from src.lib.observability.background_tasks import add_observed_background_task
from src.lib.observability.cost_context import costed_document_processing
from src.lib.openai_agents.config import (
    get_document_file_max_pdf_bytes,
    get_document_max_files_per_paper,
    get_document_paper_max_text_bytes,
    get_document_source_import_timeout_seconds,
    get_document_source_listing_max_failed_reads,
    get_document_source_provider,
    get_document_supplement_listing_poll_seconds,
    get_document_supplement_upload_max_bytes,
    get_document_supplement_wait_timeout_seconds,
    get_document_supplement_wait_max_lifetime_seconds,
)
from src.lib.pdf_jobs import service as pdf_job_service
from src.lib.pdf_jobs.upload_intake_service import external_document_source_import_enabled
from src.lib.pdf_viewer.files import viewer_file_refs
from src.lib.pipeline.pdfx_parser import PDFXParser, markdown_to_pipeline_elements
from src.lib.pipeline.text_cleanup import run_text_cleanup
from src.lib.storage_permissions import ensure_writable_directory
from src.lib.weaviate_client.connection import get_connection
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import (
    DISPLAY_MODE_LOCAL_PDF,
    DISPLAY_MODE_TEXT,
    FILE_ROLE_SUPPLEMENT,
    FILE_STATUS_FAILED,
    FILE_STATUS_PENDING,
    FILE_STATUS_READY,
    FILE_STATUS_REMOVED,
    PDFDocumentFile,
)
from src.models.sql.pdf_processing_job import PdfJobStatus, PdfProcessingJob
from src.services.processing_status_policy import ACTIVE_PDF_JOB_STATUSES
from src.models.strategy import ChunkingStrategy
from src.schemas.pdf_jobs import PdfJobResponse
from src.schemas.viewer_files import ViewerFileRef
from src.services.document_access import require_owned_document

logger = logging.getLogger(__name__)

PAPER_STATUS_COMPLETED = "completed"
_UPLOAD_READ_CHUNK_BYTES = 65_536
_LOCAL_SPOOL_CLEANUP = "manual_pdf_supplement_spool_cleanup_failed"
_PROVIDER_SPOOL_CLEANUP = "manual_provider_supplement_spool_cleanup_failed"
_ASSESSMENT_REFUSAL_MESSAGES: dict[FileReason, str] = {
    FileReason.TOO_LARGE: "Converted supplement text exceeds the maximum allowed size.",
    FileReason.INVALID_TEXT: "Supplement text contains invalid characters or could not be decoded as UTF-8.",
    FileReason.TABLE_CELLS_MISMATCH: "A Markdown table in this supplement has rows with mismatched column counts.",
    FileReason.TABLE_ROW_TOO_WIDE: "A table row in this supplement exceeds the maximum embedding token limit.",
    FileReason.TABLE_STRAY_SEPARATOR: "A Markdown table in this supplement contains an unexpected separator row.",
    FileReason.TITLE_COUNT: "Supplement Markdown structure failed title validation.",
}


class ManualSupplementUploadError(RuntimeError):
    """Structured HTTP-mapped refusal for manual supplement upload requests."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        can_retry_local_only: bool = False,
        measured_value: int | None = None,
        limit_value: int | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.can_retry_local_only = can_retry_local_only
        self.measured_value = measured_value
        self.limit_value = limit_value
        self.details = dict(details or {})

    def to_http_detail(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": self.code,
            "code": self.code,
            "message": self.message,
        }
        if self.can_retry_local_only:
            payload["can_retry_local_only"] = True
        if self.measured_value is not None:
            payload["measured_value"] = self.measured_value
        if self.limit_value is not None:
            payload["limit_value"] = self.limit_value
        payload.update(self.details)
        return payload


@dataclass(frozen=True, slots=True)
class ProviderUploadOptionState:
    """Whether and how an upstream document-source provider can accept uploads for a paper."""

    supported: bool
    available: bool
    provider: str | None = None
    provider_short_label: str | None = None
    provider_display_label: str | None = None
    reference_curie: str | None = None
    reference_source: str | None = None
    eligible_groups: tuple[str, ...] = ()
    default_group: str | None = None
    default_checked: bool = False
    unavailable_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "supported": self.supported,
            "available": self.available,
            "provider": self.provider,
            "provider_short_label": self.provider_short_label,
            "provider_display_label": self.provider_display_label,
            "reference_curie": self.reference_curie,
            "reference_source": self.reference_source,
            "eligible_groups": list(self.eligible_groups),
            "default_group": self.default_group,
            "default_checked": self.default_checked,
            "unavailable_reason": self.unavailable_reason,
        }


@dataclass(frozen=True, slots=True)
class SupplementUploadOptions:
    """Server-computed upload eligibility and limits for one owned paper."""

    document_id: UUID
    can_upload: bool
    upload_disabled_reason: str | None
    allowed_extensions: tuple[str, ...]
    rejected_legacy_extensions: tuple[str, ...]
    max_files_per_paper: int
    current_file_count: int
    remaining_file_slots: int
    max_pdf_bytes: int
    max_upload_bytes: int
    provider_upload: ProviderUploadOptionState

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": str(self.document_id),
            "can_upload": self.can_upload,
            "upload_disabled_reason": self.upload_disabled_reason,
            "allowed_extensions": list(self.allowed_extensions),
            "rejected_legacy_extensions": list(self.rejected_legacy_extensions),
            "max_files_per_paper": self.max_files_per_paper,
            "current_file_count": self.current_file_count,
            "remaining_file_slots": self.remaining_file_slots,
            "max_pdf_bytes": self.max_pdf_bytes,
            "max_upload_bytes": self.max_upload_bytes,
            "provider_upload": self.provider_upload.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class ManualSupplementUploadResult:
    """Result returned by ``POST /api/weaviate/documents/{document_id}/files/upload``."""

    document_id: UUID
    status: str  # "ready" or "processing"
    filename: str
    conversion_source: str  # "local_markdown", "local_pdfx", or "provider_conversion"
    saved_to_provider: bool
    provider: str | None = None
    provider_file_id: str | None = None
    file: ViewerFileRef | None = None
    job: PdfJobResponse | None = None
    warnings: tuple[str, ...] = ()

    @property
    def http_status_code(self) -> int:
        return 201 if self.status == "ready" else 202

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": str(self.document_id),
            "status": self.status,
            "filename": self.filename,
            "conversion_source": self.conversion_source,
            "saved_to_provider": self.saved_to_provider,
            "provider": self.provider,
            "provider_file_id": self.provider_file_id,
            "file": self.file.model_dump(mode="json") if self.file is not None else None,
            "job_id": self.job.job_id if self.job is not None else None,
            "job": self.job.model_dump(mode="json") if self.job is not None else None,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class _PaperUploadSnapshot:
    status: str
    filename: str
    live_file_count: int
    ready_text_bytes: int
    reference_curie: str | None
    reference_source: str | None
    reference_provider: str | None
    live_provider_file_ids: frozenset[str]
    removed_provider_file_ids: frozenset[str]
    has_active_job: bool


@dataclass(frozen=True, slots=True)
class LocalPdfSupplementJobRequest:
    """Background job parameters for extracting a manually uploaded PDF via PDFX."""

    job_id: UUID
    document_id: UUID
    file_id: UUID
    user_id: str
    owner_user_id: int
    display_name: str
    spooled_pdf_path: Path
    pdf_sha256: str
    pdf_size: int
    page_count: int


@dataclass(frozen=True, slots=True)
class ProviderUploadedSupplementJobRequest:
    """Background job parameters for waiting on provider conversion after upload."""

    job_id: UUID
    document_id: UUID
    file_id: UUID
    user_id: str
    owner_user_id: int
    display_name: str
    file_extension: str
    reference_curie: str
    provider_file_id: str
    uploaded_md5: str
    context: DocumentSourceRequestContext
    spooled_pdf_path: Path | None = None
    pdf_sha256: str | None = None
    pdf_size: int | None = None
    pdf_page_count: int | None = None


def _load_paper_upload_snapshot(
    document_id: UUID,
    owner_user_id: int,
    *,
    reconcile_stale: bool = True,
) -> _PaperUploadSnapshot:
    if reconcile_stale:
        pdf_job_service.get_latest_job_for_document(
            document_id=document_id,
            user_id=owner_user_id,
            reconcile_stale=True,
        )
    with SessionLocal() as session:
        paper = require_owned_document(
            session,
            document_id,
            owner_user_id,
            include_reference_link=True,
        )
        live = [row for row in paper.files if row.status not in _NOT_LIVE]
        ready_bytes = 0
        for row in live:
            if row.status == FILE_STATUS_READY:
                if row.text_bytes is None:
                    raise FileRangeMissingError(f"Ready file {row.id} has no measured text size")
                ready_bytes += row.text_bytes
            elif row.text_bytes is not None:
                ready_bytes += row.text_bytes

        effective_ref = effective_document_reference(paper)
        if paper.source_provider_reference_curie:
            reference_provider = paper.source_provider
        elif paper.reference_link is not None:
            reference_provider = paper.reference_link.provider
        else:
            reference_provider = None

        has_active_job = bool(
            session.scalar(
                select(
                    exists().where(
                        PdfProcessingJob.document_id == document_id,
                        PdfProcessingJob.status.in_(ACTIVE_PDF_JOB_STATUSES),
                    )
                )
            )
        )
        live_provider_ids = frozenset(
            identifier
            for row in live
            for identifier in (row.source_provider_source_file_id, row.source_provider_pdf_artifact_id)
            if identifier
        )
        removed_provider_ids = frozenset(
            identifier
            for row in paper.files
            if row.status == FILE_STATUS_REMOVED
            for identifier in (row.source_provider_source_file_id, row.source_provider_pdf_artifact_id)
            if identifier
        )
        return _PaperUploadSnapshot(
            status=paper.status,
            filename=paper.filename,
            live_file_count=len(live),
            ready_text_bytes=ready_bytes,
            reference_curie=effective_ref.curie if effective_ref is not None else None,
            reference_source=effective_ref.source.value if effective_ref is not None else None,
            reference_provider=reference_provider,
            live_provider_file_ids=live_provider_ids,
            removed_provider_file_ids=removed_provider_ids,
            has_active_job=has_active_job,
        )


def _compute_provider_upload_options(
    snapshot: _PaperUploadSnapshot,
    context: DocumentSourceRequestContext,
) -> ProviderUploadOptionState:
    if not external_document_source_import_enabled():
        return ProviderUploadOptionState(
            supported=False,
            available=False,
            unavailable_reason="document_source_import_disabled",
        )

    provider_id = get_document_source_provider().strip().lower()
    capabilities = get_document_source_provider_capabilities(provider_id)
    metadata = get_document_source_provider_metadata(provider_id) or {}
    short_label = str(metadata.get("short_label") or metadata.get("display_label") or "").strip() or None
    display_label = str(metadata.get("display_label") or "").strip() or None
    supported = bool(capabilities.get("supplement_upload", False))
    eligible_groups = tuple(context.authorized_group_ids)
    default_group = eligible_groups[0] if len(eligible_groups) == 1 else None

    if not supported:
        return ProviderUploadOptionState(
            supported=False,
            available=False,
            provider=provider_id,
            provider_short_label=short_label,
            provider_display_label=display_label,
            reference_curie=snapshot.reference_curie,
            reference_source=snapshot.reference_source,
            eligible_groups=eligible_groups,
            default_group=default_group,
            default_checked=False,
            unavailable_reason="provider_upload_unsupported",
        )

    has_matching_ref = bool(
        snapshot.reference_curie
        and (snapshot.reference_provider is None or snapshot.reference_provider.strip().lower() == provider_id)
    )
    has_curator_token = (
        context.bearer_kind is ProviderBearerKind.CURATOR
        and bool((context.curator_token or "").strip())
    )

    if not has_matching_ref:
        reason = "no_reference_link"
    elif not has_curator_token:
        reason = "curator_token_unavailable"
    elif not eligible_groups:
        reason = "no_eligible_group"
    else:
        reason = None

    available = reason is None
    return ProviderUploadOptionState(
        supported=True,
        available=available,
        provider=provider_id,
        provider_short_label=short_label,
        provider_display_label=display_label,
        reference_curie=snapshot.reference_curie if has_matching_ref else None,
        reference_source=snapshot.reference_source if has_matching_ref else None,
        eligible_groups=eligible_groups,
        default_group=default_group,
        default_checked=available and default_group is not None,
        unavailable_reason=reason,
    )


async def get_supplement_upload_options(
    *,
    document_id: UUID,
    owner_user_id: int,
    context: DocumentSourceRequestContext,
) -> SupplementUploadOptions:
    """Return server-computed eligibility and limits for manually uploading supplements."""
    snapshot = await asyncio.to_thread(_load_paper_upload_snapshot, document_id, owner_user_id)
    max_files = get_document_max_files_per_paper()
    remaining_slots = max(0, max_files - snapshot.live_file_count)
    disabled_reason: str | None = None
    if snapshot.status != PAPER_STATUS_COMPLETED:
        disabled_reason = "paper_not_completed"
    elif snapshot.has_active_job:
        disabled_reason = "import_in_progress"
    elif remaining_slots <= 0:
        disabled_reason = "paper_file_limit"

    provider_state = _compute_provider_upload_options(snapshot, context)
    return SupplementUploadOptions(
        document_id=document_id,
        can_upload=disabled_reason is None,
        upload_disabled_reason=disabled_reason,
        allowed_extensions=tuple(iter_allowed_extensions_with_dot()),
        rejected_legacy_extensions=tuple(iter_legacy_extensions_with_dot()),
        max_files_per_paper=max_files,
        current_file_count=snapshot.live_file_count,
        remaining_file_slots=remaining_slots,
        max_pdf_bytes=get_document_file_max_pdf_bytes(),
        max_upload_bytes=get_document_supplement_upload_max_bytes(),
        provider_upload=provider_state,
    )


async def _read_upload_bytes_bounded(file: UploadFile, *, max_bytes: int, extension: str) -> bytes:
    buf = bytearray()
    while True:
        chunk = await file.read(_UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            break
        if len(buf) + len(chunk) > max_bytes:
            code = "pdf_too_large" if extension == "pdf" else "file_too_large"
            raise ManualSupplementUploadError(
                422,
                code,
                f"Uploaded file exceeds the maximum allowed size ({max_bytes} bytes).",
                measured_value=len(buf) + len(chunk),
                limit_value=max_bytes,
            )
        buf.extend(chunk)
    if not buf:
        raise ManualSupplementUploadError(400, "empty_file", "Uploaded file is empty.")
    return bytes(buf)


def _resolve_upload_group_id(
    *,
    requested_group_id: str | None,
    eligible_groups: tuple[str, ...],
) -> str:
    requested = (requested_group_id or "").strip()
    if requested:
        if requested not in eligible_groups:
            raise ManualSupplementUploadError(
                403,
                "unauthorized_group",
                "The selected group is not among your authorized groups.",
                details={"eligible_groups": list(eligible_groups)},
            )
        return requested
    if len(eligible_groups) == 1:
        return eligible_groups[0]
    if not eligible_groups:
        raise ManualSupplementUploadError(
            422,
            "missing_active_group",
            "Uploading to the upstream document source requires an active authorized group.",
        )
    raise ManualSupplementUploadError(
        422,
        "multiple_active_groups",
        "You belong to multiple authorized groups. Select which group should own this upload.",
        details={"eligible_groups": list(eligible_groups)},
    )


def _assessment_refusal_message(assessment: FileAssessment) -> str:
    assert assessment.reason is not None
    return _ASSESSMENT_REFUSAL_MESSAGES.get(
        assessment.reason,
        f"Supplement failed structural quality checks ({assessment.reason.value}).",
    )


def _write_spooled_pdf(file_id: UUID, content: bytes, *, cleanup_operation: str) -> Path:
    spool_dir = _spool_directory()
    target = spool_dir / f"{file_id}.pdf"
    tmp_path = spool_dir / f".{file_id}.pdf.tmp"
    try:
        tmp_path.write_bytes(content)
        os.replace(tmp_path, target)
    except BaseException:
        _safe_unlink(tmp_path, operation=cleanup_operation)
        _safe_unlink(target, operation=cleanup_operation)
        raise
    return target


def _safe_unlink(path: Path | None, *, operation: str) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        _report_supplement_failure(
            exc,
            operation=operation,
            message="Could not remove spooled supplement file",
            level="warning",
        )


async def _parse_supplement_pdf(
    file_path: Path,
    document_id: str,
    user_id: str,
    *,
    progress_callback: Any = None,
    process_id_callback: Any = None,
    cancel_requested_callback: Any = None,
) -> dict[str, Any]:
    """Parse a supplement PDF through PDFX without overwriting main-paper JSON artifacts."""
    return await PDFXParser().parse_pdf_document(
        file_path=file_path,
        document_id=document_id,
        user_id=user_id,
        progress_callback=progress_callback,
        process_id_callback=process_id_callback,
        cancel_requested_callback=cancel_requested_callback,
        save_artifacts=False,
    )


async def _write_spooled_pdf_shielded(
    spooled_holder: list[Path],
    file_id: UUID,
    content: bytes,
    *,
    cleanup_operation: str,
) -> Path:
    """Write spooled PDF bytes uninterruptibly and record the path in ``spooled_holder``."""

    async def _spool() -> Path:
        path = await asyncio.to_thread(_write_spooled_pdf, file_id, content, cleanup_operation=cleanup_operation)
        spooled_holder.append(path)
        return path

    return await _finish_mutation(
        _spool(),
        operation="manual_pdf_supplement_spool_write_cancelled_failed",
        message="Manual PDF supplement spool write failed during cancellation",
    )


async def preflight_manual_supplement_upload(
    *,
    document_id: UUID,
    owner_user_id: int,
) -> _PaperUploadSnapshot:
    """Verify ownership, completed status, idle job state, and file-count capacity before reading a request body."""
    snapshot = await asyncio.to_thread(_load_paper_upload_snapshot, document_id, owner_user_id)
    if snapshot.status != PAPER_STATUS_COMPLETED:
        raise ManualSupplementUploadError(
            409,
            "paper_not_completed",
            "Supplements can only be uploaded after the paper finishes processing.",
        )
    if snapshot.has_active_job:
        raise ManualSupplementUploadError(
            409,
            "import_in_progress",
            "Another operation on this paper is currently in progress. Please try again shortly.",
        )
    max_files = get_document_max_files_per_paper()
    if snapshot.live_file_count + 1 > max_files:
        raise ManualSupplementUploadError(
            422,
            "paper_file_limit",
            f"This paper already has the maximum of {max_files} files.",
            measured_value=snapshot.live_file_count + 1,
            limit_value=max_files,
        )
    return snapshot


def _start_manual_supplement_job(
    *,
    document_id: UUID,
    owner_user_id: int,
    filename: str,
    upload_mode: str,
    file_id: UUID | None = None,
    provider_file_id: str | None = None,
    provider: str | None = None,
    expected_reference_curie: str | None = None,
    expected_reference_provider: str | None = None,
    additional_text_bytes: int | None = None,
) -> PdfJobResponse:
    """Lock the paper row, verify readiness and capacity, and create a ``supplement_add`` job."""
    max_files = get_document_max_files_per_paper()
    max_text_bytes = get_document_paper_max_text_bytes()
    with SessionLocal() as session:
        if not try_lock_paper_for_add(session, document_id):
            session.rollback()
            raise ManualSupplementUploadError(
                409,
                "import_in_progress",
                "Another operation on this paper is currently in progress. Please try again shortly.",
            )
        paper = require_owned_document(
            session,
            document_id,
            owner_user_id,
            include_reference_link=expected_reference_curie is not None,
            for_update=True,
        )
        if paper.status != PAPER_STATUS_COMPLETED:
            session.rollback()
            raise ManualSupplementUploadError(
                409,
                "paper_not_completed",
                "Supplements can only be uploaded after the paper finishes processing.",
            )
        if expected_reference_curie is not None:
            effective_ref = effective_document_reference(paper)
            if paper.source_provider_reference_curie:
                ref_provider = paper.source_provider
            elif paper.reference_link is not None:
                ref_provider = paper.reference_link.provider
            else:
                ref_provider = None
            provider_matches = (
                expected_reference_provider is None
                or ref_provider is None
                or ref_provider.strip().lower() == expected_reference_provider.strip().lower()
            )
            if effective_ref is None or effective_ref.curie != expected_reference_curie or not provider_matches:
                session.rollback()
                raise ManualSupplementUploadError(
                    422,
                    "paper_missing_reference_link",
                    "Link this paper to an upstream reference before saving supplements to the document source.",
                    can_retry_local_only=True,
                )
        live = sum(1 for row in paper.files if row.status not in _NOT_LIVE)
        if live + 1 > max_files:
            session.rollback()
            raise ManualSupplementUploadError(
                422,
                "paper_file_limit",
                f"This paper already has the maximum of {max_files} files.",
                measured_value=live + 1,
                limit_value=max_files,
            )
        if additional_text_bytes is not None:
            reserved_text_bytes = 0
            for row in paper.files:
                if row.status == FILE_STATUS_READY:
                    if row.text_bytes is None:
                        session.rollback()
                        raise FileRangeMissingError(f"Ready file {row.id} has no measured text size")
                    reserved_text_bytes += row.text_bytes
                elif row.status not in _NOT_LIVE and row.text_bytes is not None:
                    reserved_text_bytes += row.text_bytes
            if reserved_text_bytes + additional_text_bytes > max_text_bytes:
                session.rollback()
                raise ManualSupplementUploadError(
                    422,
                    "paper_text_limit",
                    f"Adding this file would exceed the paper's text limit ({max_text_bytes} bytes).",
                    measured_value=reserved_text_bytes + additional_text_bytes,
                    limit_value=max_text_bytes,
                )
        if provider_file_id:
            if any(
                row.status == FILE_STATUS_REMOVED
                and (
                    row.source_provider_source_file_id == provider_file_id
                    or row.source_provider_pdf_artifact_id == provider_file_id
                )
                for row in paper.files
            ):
                session.rollback()
                raise ManualSupplementUploadError(
                    409,
                    "file_removal_unfinished",
                    "An earlier removal of this file has not finished yet. Try again shortly.",
                )
            if any(
                row.status not in _NOT_LIVE
                and (
                    row.source_provider_source_file_id == provider_file_id
                    or row.source_provider_pdf_artifact_id == provider_file_id
                )
                for row in paper.files
            ):
                session.rollback()
                raise ManualSupplementUploadError(
                    409,
                    "already_in_paper",
                    "This file is already attached to this paper.",
                    details={"provider_file_id": provider_file_id},
                )
        metadata: dict[str, Any] = {
            pdf_job_service.JOB_KIND_KEY: pdf_job_service.SUPPLEMENT_ADD_JOB_KIND,
            "upload_mode": upload_mode,
        }
        if provider_file_id:
            metadata["supplements"] = [
                {
                    "provider_file_id": provider_file_id,
                    "display_name": filename,
                    "state": SupplementState.QUEUED.value,
                    "reason_code": None,
                    "observed_at": None,
                    "file_id": None,
                    "measured_value": None,
                    "limit_value": None,
                }
            ]
        elif upload_mode == "local_pdfx":
            metadata["supplements"] = [
                {
                    "provider_file_id": None,
                    "display_name": filename,
                    "state": SupplementState.ADDING.value,
                    "reason_code": None,
                    "observed_at": None,
                    "file_id": str(file_id) if file_id is not None else None,
                    "measured_value": None,
                    "limit_value": None,
                }
            ]
        if provider:
            metadata["document_source"] = {"provider": provider}
        try:
            return pdf_job_service.create_job_in_session(
                session,
                document_id=document_id,
                user_id=owner_user_id,
                filename=paper.filename,
                metadata=metadata,
            )
        except pdf_job_service.ActiveJobExistsError:
            raise ManualSupplementUploadError(
                409,
                "import_in_progress",
                "Another operation on this paper is currently in progress. Please try again shortly.",
            ) from None


async def _create_manual_supplement_job_shielded(
    created_holder: list[PdfJobResponse],
    **kwargs: Any,
) -> PdfJobResponse:
    """Create a durable ``supplement_add`` job uninterruptibly and record it in ``created_holder``."""

    async def _create() -> PdfJobResponse:
        job = await asyncio.to_thread(_start_manual_supplement_job, **kwargs)
        created_holder.append(job)
        return job

    return await _finish_mutation(
        _create(),
        operation="manual_supplement_job_creation_cancelled_failed",
        message="Manual supplement job creation failed during cancellation",
    )


async def _finalize_aborted_job(
    job: PdfJobResponse | None,
    *,
    document_id: UUID,
    cancelled: bool,
    error_code: str,
    message: str,
) -> None:
    """Mark a reserved job cancelled or failed before propagating an abort/error."""
    if job is None:
        return
    job_id = UUID(job.job_id)
    if cancelled:
        await _drain_after_cancel(
            asyncio.to_thread(
                _write_job_terminal_state,
                lambda: pdf_job_service.mark_cancelled(
                    job_id=job_id,
                    document_id=document_id,
                    reconcile_document=False,
                ),
            ),
            operation="manual_supplement_cancelled_job_status_failed",
            message="Manual supplement job cancellation status write failed",
        )
    else:
        await _finish_mutation(
            asyncio.to_thread(
                _write_job_terminal_state,
                lambda: pdf_job_service.mark_failed(
                    job_id=job_id,
                    document_id=document_id,
                    message=message,
                    stage="failed",
                    metadata={"error_code": error_code},
                    reconcile_document=False,
                ),
            ),
            operation="manual_supplement_job_status_failed",
            message="Manual supplement failure status write failed",
        )


def _load_failed_supplement_leftovers(document_id: UUID, owner_user_id: int) -> tuple[_Leftover, ...]:
    with SessionLocal() as session:
        paper = require_owned_document(session, document_id, owner_user_id)
        return tuple(
            _Leftover.from_row(row)
            for row in paper.files
            if row.status == FILE_STATUS_FAILED and row.role == FILE_ROLE_SUPPLEMENT
        )


async def _cleanup_failed_supplement_leftovers(
    document_id: UUID,
    owner_user_id: int,
    owner_subject: str,
) -> None:
    """Clear failed supplement rows (and their chunks/files) left by an earlier crashed add."""
    leftovers = await asyncio.to_thread(_load_failed_supplement_leftovers, document_id, owner_user_id)
    if leftovers:
        await _finish_mutation(
            _remove_leftovers(
                document_id,
                owner_subject,
                leftovers,
                caller_reports_failure=True,
            ),
            operation="manual_supplement_leftover_cleanup_failed",
            message="Supplement leftover cleanup failed during cancellation",
        )


async def _store_supplement_pieces_safe(
    prepared: Any,
    *,
    document_id: UUID,
    file_id: UUID,
    owner_subject: str,
    weaviate_client: Any,
    outer_checkpoint: Callable[[str], Any] | None = None,
) -> None:
    """Reserve chunk indices uninterruptibly and drain chunk writes on cancellation."""
    storing = False
    cancelled = False

    async def range_reserved(stage: str) -> None:
        nonlocal storing
        if cancelled:
            raise asyncio.CancelledError
        if outer_checkpoint is not None:
            await outer_checkpoint(stage)
        storing = True

    task = asyncio.create_task(
        store_file_pieces(
            prepared,
            document_id=str(document_id),
            file_id=file_id,
            user_id=owner_subject,
            weaviate_client=weaviate_client,
            added_to_finished_paper=True,
            stage_checkpoint=range_reserved,
        )
    )
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled = True
        if storing:
            task.cancel()
        await _drain_after_cancel(task)
        raise


def _insert_supplement_row_atomic(
    *,
    document_id: UUID,
    owner_user_id: int,
    row: PDFDocumentFile,
    text_bytes: int,
) -> None:
    """Lock the paper row, re-check limits and duplicates, assign tab_order, and insert ``row``."""
    max_files = get_document_max_files_per_paper()
    max_text_bytes = get_document_paper_max_text_bytes()
    with SessionLocal() as session, session.begin():
        paper = require_owned_document(session, document_id, owner_user_id, for_update=True)
        if paper.status != PAPER_STATUS_COMPLETED:
            raise ManualSupplementUploadError(
                409,
                "paper_not_completed",
                "Supplements can only be uploaded after the paper finishes processing.",
            )

        existing = session.execute(
            select(
                PDFDocumentFile.id,
                PDFDocumentFile.status,
                PDFDocumentFile.source_provider_source_file_id,
                PDFDocumentFile.source_provider_pdf_artifact_id,
                PDFDocumentFile.tab_order,
                PDFDocumentFile.text_bytes,
            ).where(PDFDocumentFile.document_id == document_id)
        ).all()

        source_id = row.source_provider_source_file_id
        if source_id:
            removed_ids = {
                identifier
                for _, status, src_id, pdf_id, _, _ in existing
                if status == FILE_STATUS_REMOVED
                for identifier in (src_id, pdf_id)
                if identifier
            }
            if source_id in removed_ids:
                raise ManualSupplementUploadError(
                    409,
                    "file_removal_unfinished",
                    "An earlier removal of this file has not finished yet. Try again shortly.",
                )
            active_ids = {
                identifier
                for _, status, src_id, pdf_id, _, _ in existing
                if status not in _NOT_LIVE
                for identifier in (src_id, pdf_id)
                if identifier
            }
            if source_id in active_ids:
                raise ManualSupplementUploadError(
                    409,
                    "already_in_paper",
                    "This file is already attached to this paper.",
                    details={"provider_file_id": source_id},
                )

        live_count = sum(1 for _, status, _, _, _, _ in existing if status not in _NOT_LIVE)
        if live_count + 1 > max_files:
            raise ManualSupplementUploadError(
                422,
                "paper_file_limit",
                f"This paper already has the maximum of {max_files} files.",
                measured_value=live_count + 1,
                limit_value=max_files,
            )

        reserved_text_bytes = 0
        for existing_id, status, _, _, _, existing_bytes in existing:
            if status == FILE_STATUS_READY:
                if existing_bytes is None:
                    raise FileRangeMissingError(f"Ready file {existing_id} has no measured text size")
                reserved_text_bytes += existing_bytes
            elif status not in _NOT_LIVE and existing_bytes is not None:
                reserved_text_bytes += existing_bytes
        if reserved_text_bytes + text_bytes > max_text_bytes:
            raise ManualSupplementUploadError(
                422,
                "paper_text_limit",
                f"Adding this file would exceed the paper's text limit ({max_text_bytes} bytes).",
                measured_value=reserved_text_bytes + text_bytes,
                limit_value=max_text_bytes,
            )

        next_tab_order = max((tab_order for _, _, _, _, tab_order, _ in existing), default=-1) + 1
        row.tab_order = next_tab_order
        row.text_bytes = text_bytes
        session.add(row)


def _load_viewer_file_ref(document_id: UUID, owner_user_id: int, file_id: UUID) -> ViewerFileRef:
    with SessionLocal() as session:
        paper = require_owned_document(session, document_id, owner_user_id)
        for ref in viewer_file_refs(paper):
            if ref.file_id == file_id:
                return ref
    raise DocumentFileError(f"Committed file {file_id} not found on document {document_id}")


@dataclass(frozen=True, slots=True)
class _PreparedLocalMarkdown:
    file_id: UUID
    prepared: Any
    warnings: tuple[str, ...]
    markdown: str
    markdown_sha256: str
    markdown_size: int
    sheet_summary: SheetAssessmentSummary | None = None


def _merge_local_sheet_summary(
    converted: ConvertedSupplementMarkdown,
    assessment: FileAssessment,
) -> SheetAssessmentSummary | None:
    """Combine sheets skipped early during conversion with sheets omitted during R1–R7 assessment."""
    if not converted.pre_omitted_sheets:
        return assessment.sheet_summary
    assert converted.total_sheets is not None
    assessment_summary = assessment.sheet_summary
    remapped_omitted: list[OmittedSheet] = []
    if assessment_summary is not None:
        kept_sheets = assessment_summary.kept_sheets
        for item in assessment_summary.omitted_sheets:
            mapped_index = converted.sheet_index_map[item.index - 1]
            remapped_omitted.append(OmittedSheet(
                index=mapped_index,
                name=item.name,
                reason=item.reason,
                measured_value=item.measured_value,
                limit_value=item.limit_value,
            ))
    else:
        kept_sheets = len(converted.sheet_index_map)
    combined = sorted(
        [*converted.pre_omitted_sheets, *remapped_omitted],
        key=lambda sheet: sheet.index,
    )
    return SheetAssessmentSummary(
        total_sheets=converted.total_sheets,
        kept_sheets=kept_sheets,
        omitted_sheets=tuple(combined),
    )


async def _prepare_local_markdown_supplement(
    *,
    document_id: UUID,
    name: ValidatedSupplementName,
    converted: ConvertedSupplementMarkdown,
) -> _PreparedLocalMarkdown:
    """Run R1-R7 assessment, per-worksheet filtering, element extraction, page stripping, and chunk preparation."""
    limits = current_file_check_limits()
    profile = FileProfile(
        single_title_required=converted.single_title_required,
        per_worksheet_checks=converted.per_worksheet_checks,
    )
    assessment = assess_converted_file(converted.markdown_bytes, profile, limits)
    if assessment.refused:
        assert assessment.reason is not None
        raise ManualSupplementUploadError(
            422,
            assessment.reason.value,
            _assessment_refusal_message(assessment),
            measured_value=assessment.measured_value,
            limit_value=assessment.limit_value,
        )

    filtered_markdown = filter_workbook_markdown(converted.markdown, assessment)
    filtered_bytes = filtered_markdown.encode("utf-8")
    filtered_sha256 = (
        converted.sha256
        if filtered_markdown == converted.markdown
        else hashlib.sha256(filtered_bytes).hexdigest()
    )
    sheet_summary = _merge_local_sheet_summary(converted, assessment)

    warnings: list[str] = []
    if assessment.few_characters_count is not None:
        warnings.append("few_characters")

    file_id = uuid.uuid4()
    elements = await run_text_cleanup(
        markdown_to_pipeline_elements,
        filtered_markdown,
        log_id=str(file_id),
    )
    elements = strip_element_page_numbers(elements)
    if not elements:
        raise ManualSupplementUploadError(
            422,
            "empty_content",
            "Uploaded supplement produced no usable text elements.",
        )

    prepared = await prepare_file_pieces(
        elements,
        document_id=str(document_id),
        sectioning=structural_sections(
            file_title_is_first_heading=converted.single_title_required,
            fallback_section=name.filename,
        ),
        strategy=ChunkingStrategy.get_research_strategy(),
    )
    if not prepared.chunks:
        raise ManualSupplementUploadError(
            422,
            "empty_content",
            "Uploaded supplement produced no indexable chunks.",
        )
    return _PreparedLocalMarkdown(
        file_id=file_id,
        prepared=prepared,
        warnings=tuple(warnings),
        markdown=filtered_markdown,
        markdown_sha256=filtered_sha256,
        markdown_size=len(filtered_bytes),
        sheet_summary=sheet_summary,
    )


async def _commit_text_supplement_sync(
    *,
    document_id: UUID,
    owner_user_id: int,
    owner_subject: str,
    name: ValidatedSupplementName,
    converted: ConvertedSupplementMarkdown,
    provider_upload: SourceSupplementUploadResult | None,
    raw_content_md5: str | None,
    weaviate_client: Any,
    reserved_job: PdfJobResponse | None = None,
    pre_prepared: _PreparedLocalMarkdown | None = None,
) -> tuple[ViewerFileRef, tuple[str, ...]]:
    """Assess, chunk, store, and commit a locally converted non-PDF supplement synchronously.

    Uses ``reserved_job`` (or acquires a new durable ``supplement_add`` job) so concurrent
    paper deletes, file removals, and stale sweeps observe the active operation, and commits
    the ``ready`` file row and ``completed`` job row in the same Postgres transaction.
    """
    provider_file_id = provider_upload.artifact.artifact_id if provider_upload is not None else None
    provider_id = provider_upload.artifact.provider if provider_upload is not None else None
    created_job_holder: list[PdfJobResponse] = [reserved_job] if reserved_job is not None else []
    committed = False
    write_started = False
    file_id: UUID | None = None
    planned_paths: list[str] = []

    try:
        if pre_prepared is not None:
            prepared_local = pre_prepared
        else:
            prepared_local = await _prepare_local_markdown_supplement(
                document_id=document_id,
                name=name,
                converted=converted,
            )
        file_id = prepared_local.file_id
        prepared = prepared_local.prepared
        warnings = prepared_local.warnings

        markdown_path = f"{owner_subject}/source_markdown/{file_id}.md"
        processed_path = f"{owner_subject}/processed_json/{file_id}.json"
        planned_paths = [markdown_path, processed_path]

        row = PDFDocumentFile(
            id=file_id,
            document_id=document_id,
            role=FILE_ROLE_SUPPLEMENT,
            display_name=name.filename,
            status=FILE_STATUS_PENDING,
            tab_order=0,
            display_mode=DISPLAY_MODE_TEXT,
            file_path=markdown_path,
            file_hash=_scoped_file_hash(owner_user_id, prepared_local.markdown_sha256),
            file_size=prepared_local.markdown_size,
            page_count=None,
            processed_json_path=processed_path,
            source_markdown_path=markdown_path,
            source_provider_source_file_id=provider_file_id,
            source_provider_converted_artifact_id=None,
            source_provider_pdf_artifact_id=None,
            source_md5=normalize_md5(raw_content_md5) if provider_upload is not None else None,
            source_converted_artifact_sha256=None,
            source_file_class="supplement" if provider_upload is not None else "local_upload",
            source_file_extension=name.extension,
            source_artifact_status=(
                provider_upload.artifact.status.value if provider_upload is not None else None
            ),
            source_import_status="processing" if provider_upload is not None else None,
            source_imported_at=datetime.now(timezone.utc) if provider_upload is not None else None,
            source_access_scope=(
                provider_upload.artifact.access_policy.scope.value
                if provider_upload is not None
                else None
            ),
            source_access_group_ids=(
                list(provider_upload.artifact.access_policy.group_ids)
                if provider_upload is not None
                else None
            ),
            sheet_summary=(
                prepared_local.sheet_summary.to_dict()
                if prepared_local.sheet_summary is not None
                else None
            ),
        )

        if not created_job_holder:
            await _create_manual_supplement_job_shielded(
                created_job_holder,
                document_id=document_id,
                owner_user_id=owner_user_id,
                filename=name.filename,
                upload_mode="provider_raw_local_markdown" if provider_upload is not None else "local_markdown",
                provider_file_id=provider_file_id,
                provider=provider_id,
                additional_text_bytes=prepared.text_bytes,
            )
        job_id = UUID(created_job_holder[0].job_id)

        async def _commit_ready_and_job() -> None:
            nonlocal committed
            assert file_id is not None
            completion_metadata: dict[str, Any] = {"uploaded_file_id": str(file_id)}
            if provider_file_id is not None:
                completion_metadata["supplements"] = [
                    _supplement_job_entry(
                        provider_file_id=provider_file_id,
                        display_name=name.filename,
                        state=SupplementState.ADDED,
                        file_id=file_id,
                    )
                ]
            complete_cb = _complete_job_in_session_callback(
                job_id=job_id,
                document_id=document_id,
                message=f"Uploaded supplement {name.filename}.",
                metadata=completion_metadata,
            )
            await asyncio.to_thread(
                mark_files_ready,
                {file_id: prepared.text_bytes},
                on_ready_in_session=complete_cb,
            )
            committed = True

        await _cleanup_failed_supplement_leftovers(document_id, owner_user_id, owner_subject)

        write_started = True
        await _finish_mutation(
            asyncio.to_thread(
                _insert_supplement_row_atomic,
                document_id=document_id,
                owner_user_id=owner_user_id,
                row=row,
                text_bytes=prepared.text_bytes,
            )
        )

        saved_md = await _finish_mutation(
            _save_source_markdown(
                markdown=prepared_local.markdown,
                file_id=file_id,
                user_id=owner_subject,
            )
        )
        saved_json = await _finish_mutation(
            _save_processed_json(
                elements=prepared.elements,
                file_id=file_id,
                user_id=owner_subject,
            )
        )
        if (saved_md, saved_json) != (markdown_path, processed_path):
            raise DocumentFileError("Stored supplement path mismatch")

        await _store_supplement_pieces_safe(
            prepared,
            document_id=document_id,
            file_id=file_id,
            owner_subject=owner_subject,
            weaviate_client=weaviate_client,
        )
        await _finish_mutation(_commit_ready_and_job())
    except (asyncio.CancelledError, PDFCancellationError) as cancel_exc:
        if not committed:
            if write_started and file_id is not None:
                await _drain_after_cancel(
                    _undo(
                        document_id,
                        owner_subject,
                        [file_id],
                        planned_paths,
                        caller_reports_failure=True,
                    ),
                    operation="manual_supplement_cancelled_rollback_failed",
                    message="Manual supplement rollback failed during cancellation",
                )
            if created_job_holder:
                await _finalize_aborted_job(
                    created_job_holder[0],
                    document_id=document_id,
                    cancelled=True,
                    error_code="upload_cancelled",
                    message="Supplement upload was cancelled.",
                )
        if isinstance(cancel_exc, PDFCancellationError):
            raise ManualSupplementUploadError(
                409,
                "upload_cancelled",
                "Supplement upload was cancelled.",
            ) from None
        raise
    except BaseException as exc:
        if not committed:
            error_code = exc.code if isinstance(exc, ManualSupplementUploadError) else "manual_supplement_failed"
            error_message = (
                exc.message
                if isinstance(exc, ManualSupplementUploadError)
                else "Uploading this supplement failed."
            )

            async def _rollback_and_fail() -> None:
                try:
                    if write_started and file_id is not None:
                        try:
                            await _undo(
                                document_id,
                                owner_subject,
                                [file_id],
                                planned_paths,
                                caller_reports_failure=True,
                            )
                        except Exception as rollback_exc:  # noqa: BLE001
                            _report_supplement_failure(
                                rollback_exc,
                                operation="manual_supplement_rollback_failed",
                                message="Manual supplement rollback failed",
                                extra_context={"document_id": str(document_id)},
                            )
                finally:
                    if created_job_holder:
                        active_job_id = UUID(created_job_holder[0].job_id)
                        await asyncio.to_thread(
                            _write_job_terminal_state,
                            lambda: pdf_job_service.mark_failed(
                                job_id=active_job_id,
                                document_id=document_id,
                                message=error_message,
                                stage="failed",
                                metadata={"error_code": error_code},
                                reconcile_document=False,
                            ),
                        )

            try:
                await _finish_mutation(
                    _rollback_and_fail(),
                    operation="manual_supplement_rollback_failed",
                    message="Manual supplement rollback failed",
                )
            except asyncio.CancelledError:
                if isinstance(exc, Exception):
                    _report_supplement_failure(
                        exc,
                        operation="manual_supplement_displaced_write_failed",
                        message="Manual supplement write failed before cancellation",
                    )
                raise
        raise

    assert file_id is not None

    try:
        await _after_add(document_id, owner_subject, weaviate_client)
    except Exception as exc:  # noqa: BLE001 - committed file remains readable
        _report_supplement_failure(
            exc,
            operation="manual_supplement_upload_after_add_failed",
            message="Refreshing paper counts after manual supplement upload failed",
            level="warning",
            extra_context={"document_id": str(document_id)},
        )

    viewer_ref = await asyncio.to_thread(_load_viewer_file_ref, document_id, owner_user_id, file_id)
    return viewer_ref, warnings


def _copy_spooled_pdf_to_storage(spooled_pdf_path: Path, relative_path: str) -> Path:
    target = Path(get_pdf_storage_path()) / relative_path
    ensure_writable_directory(target.parent)
    shutil.copyfile(spooled_pdf_path, target)
    return target


class _StoredPdfIntegrityError(DocumentFileError):
    """The stored supplement differs from the PDF accepted at upload."""


def _copy_provider_pdf_and_measure(spooled_pdf_path: Path, relative_path: str) -> tuple[int, str]:
    # A paused upload can outlive its original spool contents. Measure the copy we will publish.
    target = _copy_spooled_pdf_to_storage(spooled_pdf_path, relative_path)
    with target.open("rb") as stored:
        return os.fstat(stored.fileno()).st_size, hashlib.file_digest(stored, "sha256").hexdigest()


async def upload_manual_supplement(
    *,
    document_id: UUID,
    owner_user_id: int,
    owner_subject: str,
    file: UploadFile,
    save_to_provider: bool,
    group_id: str | None,
    context: DocumentSourceRequestContext,
    background_tasks: BackgroundTasks,
    weaviate_client_factory: Callable[[], Any] | None = None,
    provider_factory: Callable[[], DocumentSourceProvider] | None = None,
    preloaded_snapshot: _PaperUploadSnapshot | None = None,
) -> ManualSupplementUploadResult:
    """Validate, optionally upload to the configured provider, and attach a supplement."""
    resolve_weaviate = weaviate_client_factory or (lambda: get_connection(caller_reports_failure=True))
    resolve_provider = provider_factory or get_configured_document_source_provider

    # Authorize ownership and verify paper readiness BEFORE reading or parsing upload bytes.
    snapshot = (
        preloaded_snapshot
        if preloaded_snapshot is not None
        else await preflight_manual_supplement_upload(
            document_id=document_id,
            owner_user_id=owner_user_id,
        )
    )

    try:
        name = validate_supplement_filename(file.filename)
    except SupplementValidationError as exc:
        raise ManualSupplementUploadError(
            exc.status_code,
            exc.code,
            exc.message,
            measured_value=exc.measured_value,
            limit_value=exc.limit_value,
        ) from None

    provider_options: ProviderUploadOptionState | None = None
    resolved_group: str | None = None
    if save_to_provider:
        provider_options = _compute_provider_upload_options(snapshot, context)
        if not provider_options.supported:
            status_code = (
                503
                if provider_options.unavailable_reason == "document_source_import_disabled"
                else 422
            )
            raise ManualSupplementUploadError(
                status_code,
                provider_options.unavailable_reason or "provider_upload_unsupported",
                "Uploading supplements to the upstream document source is not enabled.",
            )
        if not provider_options.reference_curie:
            raise ManualSupplementUploadError(
                422,
                "paper_missing_reference_link",
                "Link this paper to an upstream reference before saving supplements to the document source.",
                can_retry_local_only=True,
            )
        if context.bearer_kind is not ProviderBearerKind.CURATOR or not (context.curator_token or "").strip():
            raise ManualSupplementUploadError(
                401,
                "document_source_curator_token_unavailable",
                "Your curator sign-in is required to upload supplements to the upstream document source.",
            )
        resolved_group = _resolve_upload_group_id(
            requested_group_id=group_id,
            eligible_groups=provider_options.eligible_groups,
        )

    max_bytes = max_upload_bytes_for_extension(name.extension)
    content = await _read_upload_bytes_bounded(file, max_bytes=max_bytes, extension=name.extension)

    validated_pdf: ValidatedUploadedPdf | None = None
    converted_md: ConvertedSupplementMarkdown | None = None
    try:
        if name.extension == "pdf":
            validated_pdf = await asyncio.to_thread(validate_uploaded_pdf_bytes, content)
        else:
            converted_md = await asyncio.to_thread(
                convert_supplement_to_markdown,
                content,
                filename=name.filename,
                extension=name.extension,
                stem=name.stem,
            )
    except SupplementValidationError as exc:
        raise ManualSupplementUploadError(
            exc.status_code,
            exc.code,
            exc.message,
            measured_value=exc.measured_value,
            limit_value=exc.limit_value,
        ) from None

    if not save_to_provider:
        if name.extension == "pdf":
            assert validated_pdf is not None
            file_id = uuid.uuid4()
            spooled_local_paths: list[Path] = []
            created_local_jobs: list[PdfJobResponse] = []
            try:
                spooled_path = await _write_spooled_pdf_shielded(
                    spooled_local_paths,
                    file_id,
                    content,
                    cleanup_operation=_LOCAL_SPOOL_CLEANUP,
                )
                job = await _create_manual_supplement_job_shielded(
                    created_local_jobs,
                    document_id=document_id,
                    owner_user_id=owner_user_id,
                    filename=name.filename,
                    upload_mode="local_pdfx",
                    file_id=file_id,
                )
                add_observed_background_task(
                    background_tasks,
                    run_local_pdf_supplement_job,
                    LocalPdfSupplementJobRequest(
                        job_id=UUID(job.job_id),
                        document_id=document_id,
                        file_id=file_id,
                        user_id=owner_subject,
                        owner_user_id=owner_user_id,
                        display_name=name.filename,
                        spooled_pdf_path=spooled_path,
                        pdf_sha256=validated_pdf.sha256,
                        pdf_size=validated_pdf.size,
                        page_count=validated_pdf.page_count,
                    ),
                    task_name="manual_supplement_local_pdfx",
                    tags={"document_id": str(document_id), "job_id": job.job_id},
                )
            except BaseException as exc:
                await _finalize_aborted_job(
                    created_local_jobs[0] if created_local_jobs else None,
                    document_id=document_id,
                    cancelled=isinstance(exc, asyncio.CancelledError),
                    error_code="task_schedule_failed",
                    message="Could not schedule supplement processing.",
                )
                await _drain_after_cancel(
                    asyncio.to_thread(
                        _safe_unlink,
                        spooled_local_paths[0] if spooled_local_paths else None,
                        operation=_LOCAL_SPOOL_CLEANUP,
                    ),
                    operation=_LOCAL_SPOOL_CLEANUP,
                    message="Manual PDF supplement spool cleanup failed",
                )
                raise
            return ManualSupplementUploadResult(
                document_id=document_id,
                status="processing",
                filename=name.filename,
                conversion_source="local_pdfx",
                saved_to_provider=False,
                job=job,
            )

        if converted_md is None:
            raise ManualSupplementUploadError(
                422,
                "unsupported_file_type",
                "Uploaded file could not be converted locally.",
            )
        viewer_ref, warnings = await _commit_text_supplement_sync(
            document_id=document_id,
            owner_user_id=owner_user_id,
            owner_subject=owner_subject,
            name=name,
            converted=converted_md,
            provider_upload=None,
            raw_content_md5=None,
            weaviate_client=resolve_weaviate(),
        )
        return ManualSupplementUploadResult(
            document_id=document_id,
            status="ready",
            filename=name.filename,
            conversion_source="local_markdown",
            saved_to_provider=False,
            file=viewer_ref,
            warnings=warnings,
        )

    # Upstream provider upload path (Option A).
    assert provider_options is not None and provider_options.reference_curie is not None
    assert resolved_group is not None
    raw_md5 = validated_pdf.md5 if validated_pdf is not None else hashlib.md5(content).hexdigest()
    provider: DocumentSourceProvider | None = None
    reserved_provider_jobs: list[PdfJobResponse] = []
    job_handed_off = False
    spooled_provider_paths: list[Path] = []

    try:
        try:
            provider = resolve_provider()
        except DocumentSourceConfigError:
            raise ManualSupplementUploadError(
                503,
                "provider_unavailable",
                "The upstream document source is not properly configured for supplement uploads.",
                can_retry_local_only=True,
            ) from None
        upload_fn = getattr(provider, "upload_supplement_artifact", None)
        will_convert_fn = getattr(provider, "will_convert_uploaded_supplement", None)
        if not callable(upload_fn) or not callable(will_convert_fn):
            raise ManualSupplementUploadError(
                422,
                "provider_upload_unsupported",
                "The configured document source does not support supplement uploads.",
            )

        provider_id = provider.provider_id
        provider_converts_pre = bool(will_convert_fn(name.extension))
        pre_prepared: _PreparedLocalMarkdown | None = None
        if not provider_converts_pre:
            if converted_md is None:
                raise ManualSupplementUploadError(
                    422,
                    "provider_conversion_required",
                    "This file format cannot be indexed without upstream conversion.",
                )
            # Verify R1-R7 readability AND paper text-size limit BEFORE reserving a job
            # or sending bytes to the upstream provider.
            pre_prepared = await _prepare_local_markdown_supplement(
                document_id=document_id,
                name=name,
                converted=converted_md,
            )
            max_paper_text_bytes = get_document_paper_max_text_bytes()
            projected_text_bytes = snapshot.ready_text_bytes + pre_prepared.prepared.text_bytes
            if projected_text_bytes > max_paper_text_bytes:
                raise ManualSupplementUploadError(
                    422,
                    "paper_text_limit",
                    f"Adding this file would exceed the paper's text limit ({max_paper_text_bytes} bytes).",
                    measured_value=projected_text_bytes,
                    limit_value=max_paper_text_bytes,
                )

        # Reserve the paper's durable supplement_add job BEFORE sending bytes upstream so
        # concurrent requests cannot both mutate the upstream repository before one loses 409.
        reserved_job = await _create_manual_supplement_job_shielded(
            reserved_provider_jobs,
            document_id=document_id,
            owner_user_id=owner_user_id,
            filename=name.filename,
            upload_mode="provider_conversion" if provider_converts_pre else "provider_raw_local_markdown",
            provider=provider_id,
            expected_reference_curie=provider_options.reference_curie,
            expected_reference_provider=provider_id,
            additional_text_bytes=pre_prepared.prepared.text_bytes if pre_prepared is not None else None,
        )

        try:
            upload_result: SourceSupplementUploadResult = await upload_fn(
                reference_curie=provider_options.reference_curie,
                filename=name.filename,
                display_name=name.stem,
                file_extension=name.extension,
                content=content,
                content_type=name.content_type,
                group_id=resolved_group,
                request_bearer_token=(context.curator_token or "").strip(),
            )
        except DocumentSourceLoginExpired:
            raise ManualSupplementUploadError(
                401,
                "login_expired",
                "Your sign-in expired. Sign in again and retry.",
            ) from None
        except DocumentSourceUploadRejected as rejected:
            raise ManualSupplementUploadError(
                rejected.status_code,
                "provider_upload_rejected",
                str(rejected),
                can_retry_local_only=rejected.can_retry_local_only,
                details={
                    "provider": provider_id,
                    "provider_status_code": rejected.status_code,
                },
            ) from None
        except DocumentSourceAccessDenied as denied:
            raise ManualSupplementUploadError(
                403,
                "provider_access_denied",
                str(denied),
                can_retry_local_only=True,
                details={"provider": provider_id},
            ) from None
        except DocumentSourceUnavailable as unavailable:
            raise ManualSupplementUploadError(
                503,
                "provider_unavailable",
                str(unavailable),
                can_retry_local_only=True,
                details={"provider": provider_id},
            ) from None
        except (DocumentSourceConfigError, DocumentSourceError):
            raise ManualSupplementUploadError(
                502,
                "provider_upload_failed",
                "Uploading this supplement to the upstream document source failed. "
                "You can retry or upload locally only.",
                can_retry_local_only=True,
                details={"provider": provider_id},
            ) from None

        uploaded_artifact = upload_result.artifact
        provider_file_id = uploaded_artifact.artifact_id
        provider_converts = bool(upload_result.will_provider_convert)

        if provider_file_id in snapshot.live_provider_file_ids:
            raise ManualSupplementUploadError(
                409,
                "already_in_paper",
                "This file is already attached to this paper.",
                details={"provider_file_id": provider_file_id, "provider": provider_id},
            )
        if provider_file_id in snapshot.removed_provider_file_ids:
            raise ManualSupplementUploadError(
                409,
                "file_removal_unfinished",
                "An earlier removal of this file has not finished yet. Try again shortly.",
                details={"provider_file_id": provider_file_id, "provider": provider_id},
            )

        queued_entry = _supplement_job_entry(
            provider_file_id=provider_file_id,
            display_name=name.filename,
            state=SupplementState.QUEUED,
        )
        job_id = UUID(reserved_job.job_id)
        if provider_converts:
            file_id = uuid.uuid4()
            uploaded = {
                "file_id": str(file_id),
                "file_extension": name.extension,
                "reference_curie": provider_options.reference_curie,
                "uploaded_md5": raw_md5,
                "pdf_sha256": validated_pdf.sha256 if validated_pdf else None,
                "pdf_size": validated_pdf.size if validated_pdf else None,
                "pdf_page_count": validated_pdf.page_count if validated_pdf else None,
            }
            spooled_pdf_path = None
            if name.extension == "pdf":
                spooled_pdf_path = await _write_spooled_pdf_shielded(
                    spooled_provider_paths, job_id, content, cleanup_operation=_PROVIDER_SPOOL_CLEANUP,
                )
            effective_job = await asyncio.to_thread(
                pdf_job_service.update_progress, job_id=job_id, document_id=document_id,
                stage=pdf_job_service.WAITING_FOR_SUPPLEMENTS_STAGE,
                metadata={"supplements": [queued_entry], "uploaded_supplement": uploaded, "upload_mode": "provider_conversion"},
            )
            worker_request = ProviderUploadedSupplementJobRequest(
                job_id=job_id, document_id=document_id, file_id=file_id, user_id=owner_subject,
                owner_user_id=owner_user_id, display_name=name.filename, file_extension=name.extension,
                reference_curie=provider_options.reference_curie, provider_file_id=provider_file_id,
                uploaded_md5=uploaded["uploaded_md5"], context=context,
                spooled_pdf_path=spooled_pdf_path,
                pdf_sha256=uploaded["pdf_sha256"], pdf_size=uploaded["pdf_size"], pdf_page_count=uploaded["pdf_page_count"],
            )
            add_observed_background_task(
                background_tasks, run_provider_uploaded_supplement_job, worker_request,
                lifetime_ends_at=reserved_job.created_at.timestamp() + get_document_supplement_wait_max_lifetime_seconds(),
                task_name="manual_supplement_provider_conversion",
                tags={"document_id": str(document_id), "job_id": reserved_job.job_id},
            )
            job_handed_off = True
            return ManualSupplementUploadResult(
                document_id=document_id,
                status="processing",
                filename=name.filename,
                conversion_source="provider_conversion",
                saved_to_provider=True,
                provider=provider_id,
                provider_file_id=provider_file_id,
                job=effective_job,
            )

        await asyncio.to_thread(pdf_job_service.update_progress, job_id=job_id, document_id=document_id,
                                metadata={"supplements": [queued_entry]})
        if converted_md is None:
            raise ManualSupplementUploadError(
                422, "provider_conversion_required", "This file format cannot be indexed without upstream conversion.",
            )
        weaviate_client = resolve_weaviate()
        job_handed_off = True
        viewer_ref, warnings = await _commit_text_supplement_sync(
            document_id=document_id,
            owner_user_id=owner_user_id,
            owner_subject=owner_subject,
            name=name,
            converted=converted_md,
            provider_upload=upload_result,
            raw_content_md5=raw_md5,
            weaviate_client=weaviate_client,
            reserved_job=reserved_job,
            pre_prepared=pre_prepared,
        )
        return ManualSupplementUploadResult(
            document_id=document_id,
            status="ready",
            filename=name.filename,
            conversion_source="local_markdown",
            saved_to_provider=True,
            provider=provider_id,
            provider_file_id=provider_file_id,
            file=viewer_ref,
            warnings=warnings,
        )
    except BaseException as exc:
        if not job_handed_off:
            await _finalize_aborted_job(
                reserved_provider_jobs[0] if reserved_provider_jobs else None,
                document_id=document_id,
                cancelled=isinstance(exc, asyncio.CancelledError),
                error_code=(
                    exc.code if isinstance(exc, ManualSupplementUploadError) else "provider_upload_aborted"
                ),
                message=(
                    exc.message
                    if isinstance(exc, ManualSupplementUploadError)
                    else "Uploading this supplement to the upstream document source did not complete."
                ),
            )
            await _drain_after_cancel(
                asyncio.to_thread(
                    _safe_unlink,
                    spooled_provider_paths[0] if spooled_provider_paths else None,
                    operation=_PROVIDER_SPOOL_CLEANUP,
                ),
                operation=_PROVIDER_SPOOL_CLEANUP,
                message="Provider supplement spool cleanup failed",
            )
        raise
    finally:
        await _drain_after_cancel(
            _close_provider(provider),
            operation="manual_provider_supplement_provider_cleanup_failed",
            message="Provider supplement provider cleanup failed",
        )


def _complete_job_in_session_callback(
    *,
    job_id: UUID,
    document_id: UUID,
    message: str,
    metadata: dict[str, Any],
) -> Callable[[Any], None]:
    def complete_job_in_session(session: Any) -> None:
        job, updated = pdf_job_service.mark_completed_in_session(
            session,
            job_id=job_id,
            document_id=document_id,
            reject_if_cancelled=True,
            message=message,
            metadata=metadata,
        )
        if (
            job is not None
            and job.document_id == document_id
            and job.cancel_requested
            and job.status != PdfJobStatus.COMPLETED.value
        ):
            raise PDFCancellationError("Processing cancelled by user request")
        if job is None or job.document_id != document_id or not updated:
            raise DocumentFileError("Supplement upload job is not active")

    return complete_job_in_session


@costed_document_processing
async def run_local_pdf_supplement_job(
    request: LocalPdfSupplementJobRequest,
    *,
    weaviate_client_factory: Callable[[], Any] | None = None,
    pdf_parser: Callable[..., Any] | None = None,
) -> None:
    """Extract a manually uploaded PDF supplement through PDFX and attach it to the paper."""
    resolve_weaviate = weaviate_client_factory or (lambda: get_connection(caller_reports_failure=True))
    resolve_pdf_parser = pdf_parser or _parse_supplement_pdf
    job_id = request.job_id
    document_id = request.document_id
    file_id = request.file_id
    subject = request.user_id
    checkpoint = _cancel_checkpoint(job_id, document_id=document_id)

    pdf_rel_path = f"{subject}/{document_id}/supplement_pdf/{file_id}.pdf"
    processed_rel_path = f"{subject}/processed_json/{file_id}.json"
    planned_paths = [pdf_rel_path, processed_rel_path]
    write_started = False
    committed = False

    async def _rollback_safely() -> None:
        if not (write_started and not committed):
            return
        try:
            await _finish_mutation(
                _undo(document_id, subject, [file_id], planned_paths, caller_reports_failure=True),
                operation="manual_pdf_supplement_rollback_failed",
                message="Manual PDF supplement rollback failed",
            )
        except Exception as rollback_exc:  # noqa: BLE001
            _report_supplement_failure(
                rollback_exc,
                operation="manual_pdf_supplement_rollback_failed",
                message="Manual PDF supplement rollback failed",
                extra_context={"document_id": str(document_id)},
            )

    async def _cancel_requested() -> bool:
        return await asyncio.to_thread(
            pdf_job_service.is_cancel_requested,
            job_id=job_id,
            document_id=document_id,
        )

    async def _on_process_id(process_id: str) -> None:
        await asyncio.to_thread(
            pdf_job_service.set_process_id,
            job_id=job_id,
            process_id=process_id,
        )

    async def _on_progress(progress: Any) -> None:
        if await _cancel_requested():
            raise PDFCancellationError("Processing cancelled by user request")
        await asyncio.to_thread(
            pdf_job_service.update_progress,
            job_id=job_id,
            document_id=document_id,
            stage="parsing",
            message=getattr(progress, "message", "Extracting supplement PDF"),
            status="running",
        )

    try:
        await checkpoint("parsing")
        parse_result = await resolve_pdf_parser(
            request.spooled_pdf_path,
            str(document_id),
            subject,
            progress_callback=_on_progress,
            process_id_callback=_on_process_id,
            cancel_requested_callback=_cancel_requested,
        )
        elements = parse_result.get("elements") or []
        if not elements:
            raise ManualSupplementUploadError(
                422,
                "empty_content",
                "PDF extraction produced no usable text elements.",
            )

        await checkpoint("chunking")
        prepared = await prepare_file_pieces(
            elements,
            document_id=str(document_id),
            sectioning=structural_sections(
                file_title_is_first_heading=False,
                fallback_section=request.display_name,
            ),
            strategy=ChunkingStrategy.get_research_strategy(),
            stage_checkpoint=checkpoint,
        )
        if not prepared.chunks:
            raise ManualSupplementUploadError(
                422,
                "empty_content",
                "PDF extraction produced no indexable chunks.",
            )

        await checkpoint("saving_files")
        await _cleanup_failed_supplement_leftovers(document_id, request.owner_user_id, subject)
        row = PDFDocumentFile(
            id=file_id,
            document_id=document_id,
            role=FILE_ROLE_SUPPLEMENT,
            display_name=request.display_name,
            status=FILE_STATUS_PENDING,
            tab_order=0,
            display_mode=DISPLAY_MODE_LOCAL_PDF,
            file_path=pdf_rel_path,
            file_hash=_scoped_file_hash(request.owner_user_id, request.pdf_sha256),
            file_size=request.pdf_size,
            page_count=request.page_count,
            processed_json_path=processed_rel_path,
            source_markdown_path=None,
            source_file_class="local_upload",
            source_file_extension="pdf",
            source_import_status=None,
        )
        write_started = True
        await _finish_mutation(
            asyncio.to_thread(
                _insert_supplement_row_atomic,
                document_id=document_id,
                owner_user_id=request.owner_user_id,
                row=row,
                text_bytes=prepared.text_bytes,
            )
        )

        await _finish_mutation(
            asyncio.to_thread(_copy_spooled_pdf_to_storage, request.spooled_pdf_path, pdf_rel_path)
        )
        saved_json = await _finish_mutation(
            _save_processed_json(
                elements=prepared.elements,
                file_id=file_id,
                user_id=subject,
            )
        )
        if saved_json != processed_rel_path:
            raise DocumentFileError("Stored processed JSON path mismatch")

        await checkpoint("vector_storage")
        weaviate_client = resolve_weaviate()
        await _store_supplement_pieces_safe(
            prepared,
            document_id=document_id,
            file_id=file_id,
            owner_subject=subject,
            weaviate_client=weaviate_client,
            outer_checkpoint=checkpoint,
        )

        await checkpoint("finishing")

        async def _commit_local_pdf_ready() -> None:
            nonlocal committed
            complete_cb = _complete_job_in_session_callback(
                job_id=job_id,
                document_id=document_id,
                message=f"Uploaded supplement {request.display_name}.",
                metadata={
                    "uploaded_file_id": str(file_id),
                    "supplements": [
                        {
                            "provider_file_id": None,
                            "display_name": request.display_name,
                            "state": SupplementState.ADDED.value,
                            "reason_code": None,
                            "observed_at": None,
                            "file_id": str(file_id),
                            "measured_value": None,
                            "limit_value": None,
                        }
                    ],
                },
            )
            await asyncio.to_thread(
                mark_files_ready,
                {file_id: prepared.text_bytes},
                on_ready_in_session=complete_cb,
            )
            committed = True

        await _finish_mutation(_commit_local_pdf_ready())

        try:
            await _after_add(document_id, subject, weaviate_client)
        except Exception as exc:  # noqa: BLE001 - committed file remains readable
            _report_supplement_failure(
                exc,
                operation="manual_pdf_supplement_after_add_failed",
                message="Refreshing paper counts after local PDF supplement upload failed",
                level="warning",
                extra_context={"document_id": str(document_id)},
            )
    except asyncio.CancelledError:
        if write_started and not committed:
            await _drain_after_cancel(
                _undo(document_id, subject, [file_id], planned_paths, caller_reports_failure=True),
                operation="manual_pdf_supplement_cancelled_rollback_failed",
                message="Manual PDF supplement rollback failed during cancellation",
            )
        if not committed:
            await _drain_after_cancel(
                asyncio.to_thread(
                    _write_job_terminal_state,
                    lambda: pdf_job_service.mark_cancelled(
                        job_id=job_id,
                        document_id=document_id,
                        reconcile_document=False,
                    ),
                ),
                operation="manual_pdf_supplement_cancelled_job_status_failed",
                message="Manual PDF supplement job cancellation status write failed",
            )
        raise
    except PDFCancellationError:
        if write_started and not committed:
            await _drain_after_cancel(
                _undo(document_id, subject, [file_id], planned_paths, caller_reports_failure=True),
                operation="manual_pdf_supplement_cancelled_rollback_failed",
                message="Manual PDF supplement rollback failed during cancellation",
            )
        if not committed:
            await _drain_after_cancel(
                asyncio.to_thread(
                    _write_job_terminal_state,
                    lambda: pdf_job_service.mark_cancelled(
                        job_id=job_id,
                        document_id=document_id,
                        reconcile_document=False,
                    ),
                ),
                operation="manual_pdf_supplement_cancelled_job_status_failed",
                message="Manual PDF supplement job cancellation status write failed",
            )
    except ManualSupplementUploadError as refused:
        refused_message = refused.message
        refused_code = refused.code
        await _rollback_safely()
        if not committed:
            await _finish_mutation(
                asyncio.to_thread(
                    _write_job_terminal_state,
                    lambda: pdf_job_service.mark_failed(
                        job_id=job_id,
                        document_id=document_id,
                        message=refused_message,
                        stage="failed",
                        metadata={"error_code": refused_code},
                        reconcile_document=False,
                    ),
                ),
                operation="manual_pdf_supplement_job_status_failed",
                message="Manual PDF supplement failure status write failed",
            )
    except Exception as exc:  # noqa: BLE001
        await _rollback_safely()
        if not committed:
            await _finish_mutation(
                asyncio.to_thread(
                    _write_job_terminal_state,
                    lambda: pdf_job_service.mark_failed(
                        job_id=job_id,
                        document_id=document_id,
                        message="Processing the uploaded PDF supplement failed.",
                        stage="failed",
                        metadata={"error_code": "local_pdf_supplement_failed"},
                        reconcile_document=False,
                    ),
                ),
                operation="manual_pdf_supplement_job_status_failed",
                message="Manual PDF supplement failure status write failed",
            )
        _report_supplement_failure(
            exc,
            operation="manual_pdf_supplement_failed",
            message="Manual PDF supplement processing failed",
            extra_context={"document_id": str(document_id)},
        )
    finally:
        await _drain_after_cancel(
            asyncio.to_thread(_safe_unlink, request.spooled_pdf_path, operation=_LOCAL_SPOOL_CLEANUP),
            operation=_LOCAL_SPOOL_CLEANUP,
            message="Manual PDF supplement spool cleanup failed",
        )


def _find_converted_artifact_for_source(
    provider: DocumentSourceProvider,
    artifacts: list[SourceArtifact],
    *,
    provider_file_id: str,
    authorized_group_ids: tuple[str, ...],
) -> tuple[SourceArtifact | None, SourceArtifact | None]:
    source_artifact = next(
        (artifact for artifact in artifacts if artifact.artifact_id == provider_file_id),
        None,
    )
    if source_artifact is None:
        return None, None
    converted_candidates = [
        artifact
        for artifact in artifacts
        if provider.is_listed_converted_supplement_text(artifact)
        and artifact.parent_artifact_id == provider_file_id
        and converted_text_access_allowed(
            artifact,
            source_artifact,
            authorized_group_ids=authorized_group_ids,
        )
    ]
    if not converted_candidates:
        return source_artifact, None

    # Lowest sort key first; within same rank pick newest (highest artifact_id).
    best_rank = min(provider.supplement_text_artifact_sort_key(a) for a in converted_candidates)
    same_rank = [a for a in converted_candidates if provider.supplement_text_artifact_sort_key(a) == best_rank]
    chosen = max(same_rank, key=lambda a: (len(a.artifact_id), a.artifact_id))
    return source_artifact, chosen


def _supplement_job_entry(
    *,
    provider_file_id: str,
    display_name: str,
    state: SupplementState,
    reason_code: FileReason | None = None,
    file_id: UUID | None = None,
    measured_value: int | None = None,
    limit_value: int | None = None,
) -> dict[str, Any]:
    return {
        "provider_file_id": provider_file_id,
        "display_name": display_name,
        "state": state.value,
        "reason_code": reason_code.value if reason_code is not None else None,
        "observed_at": datetime.now(timezone.utc).isoformat() if reason_code is not None else None,
        "file_id": str(file_id) if file_id is not None else None,
        "measured_value": measured_value,
        "limit_value": limit_value,
    }


def _report_manual_provider_outage(exc: DocumentSourceUnavailable, *, phase: str) -> None:
    _report_supplement_failure(
        exc,
        operation="manual_supplement_provider_unavailable",
        message="Document source unavailable while processing an uploaded supplement",
        level="warning",
        phase=phase,
    )


def _report_manual_poll_outage(exc: DocumentSourceUnavailable, *, phase: str) -> None:
    _report_supplement_failure(
        exc,
        operation="manual_supplement_conversion_poll_unavailable",
        message="Provider unavailable while checking uploaded supplement conversion",
        level="warning",
        phase=phase,
    )


def _clean_provider_upload_spool(job_id: UUID) -> None:
    with SessionLocal() as session:
        pdf_job_service.clean_terminal_wait_spool(session, job_id)


@costed_document_processing
async def run_provider_uploaded_supplement_job(
    request: ProviderUploadedSupplementJobRequest,
    *,
    provider_factory: Callable[[], DocumentSourceProvider] | None = None,
    weaviate_client_factory: Callable[[], Any] | None = None,
    resume_attempt: str | None = None,
    lifetime_ends_at: float | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> None:
    """Trigger provider conversion once, poll until converted text appears, then ingest it."""
    resolve_provider = provider_factory or get_configured_document_source_provider
    resolve_weaviate = weaviate_client_factory or (lambda: get_connection(caller_reports_failure=True))
    job_id = request.job_id
    document_id = request.document_id
    file_id = request.file_id
    subject = request.user_id
    token = (request.context.curator_token or "").strip()
    authorized_groups = tuple(request.context.authorized_group_ids)
    checkpoint = _cancel_checkpoint(job_id, document_id=document_id)

    markdown_path = f"{subject}/source_markdown/{file_id}.md"
    processed_path = f"{subject}/processed_json/{file_id}.json"
    pdf_path = (
        f"{subject}/{document_id}/supplement_pdf/{file_id}.pdf"
        if request.spooled_pdf_path is not None
        else None
    )
    planned_paths = [markdown_path, processed_path] + ([pdf_path] if pdf_path else [])

    provider: DocumentSourceProvider | None = None
    attempt_token = pdf_job_service.wait_attempt.set(resume_attempt)
    resumed = resume_attempt is not None
    waiting = True
    write_started = False
    committed = False

    async def _rollback_safely() -> None:
        if not (write_started and not committed):
            return
        try:
            await _finish_mutation(
                _undo(document_id, subject, [file_id], planned_paths, caller_reports_failure=True),
                operation="manual_provider_supplement_rollback_failed",
                message="Provider-converted supplement rollback failed",
            )
        except Exception as rollback_exc:  # noqa: BLE001
            _report_supplement_failure(
                rollback_exc,
                operation="manual_provider_supplement_rollback_failed",
                message="Provider-converted supplement rollback failed",
                extra_context={"document_id": str(document_id)},
            )

    async def fail_with_reason(
        reason: FileReason,
        message: str,
        *,
        measured_value: int | None = None,
        limit_value: int | None = None,
    ) -> None:
        entry = _supplement_job_entry(
            provider_file_id=request.provider_file_id,
            display_name=request.display_name,
            state=SupplementState.LEFT_OUT,
            reason_code=reason,
            measured_value=measured_value,
            limit_value=limit_value,
        )
        await _finish_mutation(
            asyncio.to_thread(
                _write_job_terminal_state,
                lambda: pdf_job_service.mark_failed(
                    job_id=job_id,
                    document_id=document_id,
                    message=message,
                    stage="failed",
                    metadata={"error_code": reason.value, "supplements": [entry]},
                    reconcile_document=False,
                ),
            ),
            operation="manual_provider_supplement_job_status_failed",
            message="Provider-converted supplement failure status write failed",
        )

    try:
        if not token:
            raise DocumentSourceLoginExpired("Curator sign-in required")
        provider = resolve_provider()
        await checkpoint(pdf_job_service.WAITING_FOR_SUPPLEMENTS_STAGE)

        if lifetime_ends_at is None:
            lifetime_ends_at = clock() + get_document_supplement_wait_max_lifetime_seconds()
        if clock() >= lifetime_ends_at:
            await fail_with_reason(FileReason.NOT_CONVERTED_IN_TIME, "The supplement wait expired.")
            return
        conversion_answer: SourceConversionResult | None = None
        if not resumed:
            try:
                conversion_answer = await provider.request_conversion(
                    request.reference_curie, wait=False, request_bearer_token=token,
                )
            except DocumentSourceLoginExpired:
                raise
            except DocumentSourceError as exc:
                if isinstance(exc, DocumentSourceUnavailable):
                    _report_manual_provider_outage(exc, phase="conversion_request")
                await fail_with_reason(
                    FileReason.SOURCE_UNAVAILABLE,
                    "The upstream document source could not start conversion for this supplement.",
                )
                return

        resolved_reference = None
        poll_seconds = get_document_supplement_listing_poll_seconds()
        max_failed_reads = get_document_source_listing_max_failed_reads()
        deadline = clock() + min(
            get_document_supplement_wait_timeout_seconds(),
            get_document_source_import_timeout_seconds(),
        )
        failed_reads = 0
        source_artifact: SourceArtifact | None = None
        converted_artifact: SourceArtifact | None = None
        artifacts: list[SourceArtifact] = []

        deadline = min(deadline, lifetime_ends_at)
        poll_status = resumed
        confirming = False
        pending_outage_phase: str | None = None
        while True:
            await checkpoint(pdf_job_service.WAITING_FOR_SUPPLEMENTS_STAGE)
            if clock() >= lifetime_ends_at:
                if pending_outage_phase is not None:
                    _report_manual_poll_outage(DocumentSourceUnavailable(), phase=pending_outage_phase)
                await fail_with_reason(FileReason.NOT_CONVERTED_IN_TIME, "The supplement wait expired.")
                return
            read_phase = "reference_lookup"
            try:
                if resolved_reference is None:
                    resolved_reference = await provider.resolve_reference(request.reference_curie, request_bearer_token=token)
                poll_answer = None
                if poll_status and clock() < deadline:
                    read_phase = "conversion_status"
                    poll_answer = await poll_conversion_status(
                        provider, resolved_reference, request_bearer_token=token,
                        job_id=str(job_id), document_id=str(document_id),
                    )
                    if isinstance(poll_answer, DocumentSourceUnavailable):
                        # The listing can fail before we raise the deferred status outage.
                        pending_outage_phase = read_phase
                    else:
                        conversion_answer = poll_answer
                        if pending_outage_phase == "conversion_status":
                            pending_outage_phase = None
                poll_status = True
                # The fresh listing confirms availability for this upload, including a just-published file.
                read_phase = "artifact_listing"
                artifacts = await provider.list_artifacts(resolved_reference, request_bearer_token=token)
                source_artifact, converted_artifact = _find_converted_artifact_for_source(
                    provider,
                    artifacts,
                    provider_file_id=request.provider_file_id,
                    authorized_group_ids=authorized_groups,
                )
                if source_artifact is not None and converted_artifact is not None:
                    break
                if isinstance(poll_answer, DocumentSourceUnavailable):
                    read_phase = "conversion_status"
                    raise poll_answer
                # A listing alone cannot resolve a status outage when the deadline skipped the poll.
                if poll_answer is None and pending_outage_phase == "conversion_status":
                    _report_manual_poll_outage(DocumentSourceUnavailable(), phase=pending_outage_phase)
                failed_reads = 0
                pending_outage_phase = None
            except DocumentSourceLoginExpired:
                raise
            except DocumentSourceError as exc:
                if resolved_reference is None and not isinstance(exc, DocumentSourceUnavailable):
                    await fail_with_reason(FileReason.SOURCE_UNAVAILABLE, "The upstream document source could not resolve this reference.")
                    return
                failed_reads += 1
                remaining = deadline - clock()
                if isinstance(exc, DocumentSourceUnavailable):
                    pending_outage_phase = read_phase
                if pending_outage_phase is not None and (failed_reads >= max_failed_reads or remaining <= 0):
                    outage = exc if isinstance(exc, DocumentSourceUnavailable) else DocumentSourceUnavailable()
                    _report_manual_poll_outage(outage, phase=pending_outage_phase)
                if failed_reads >= max_failed_reads:
                    await fail_with_reason(
                        FileReason.SOURCE_UNAVAILABLE,
                        "The upstream document source became unavailable while waiting for conversion.",
                    )
                    return
                if remaining <= 0:
                    await fail_with_reason(
                        FileReason.NOT_CONVERTED_IN_TIME,
                        "The uploaded supplement was not converted before the wait limit elapsed.",
                    )
                    return
                await sleep(min(poll_seconds, remaining))
                continue

            if conversion_answer is None or (resumed and poll_answer is None):
                await fail_with_reason(FileReason.NOT_CONVERTED_IN_TIME, "The supplement wait expired.")
                return
            if resumed and conversion_answer.status in (SourceConversionStatus.FAILED, SourceConversionStatus.NOT_CONVERTED) and not confirming:
                confirming = True
                remaining = deadline - clock()
                if remaining <= 0:
                    await fail_with_reason(FileReason.NOT_CONVERTED_IN_TIME, "The supplement wait expired.")
                    return
                await sleep(min(poll_seconds, remaining))
                continue
            confirming = False
            try:
                final = conversion_answer_is_final(conversion_answer.status)
            except UnclassifiableConversionAnswer:
                await fail_with_reason(
                    FileReason.PROVIDER_ANSWER_UNKNOWN,
                    "The upstream document source returned an unknown conversion status for this supplement.",
                )
                return
            file_statuses = provider.conversion_file_statuses(conversion_answer)
            if file_statuses.get(request.provider_file_id) is SourceConversionFileStatus.FAILED:
                await fail_with_reason(
                    FileReason.PROVIDER_CONVERSION_FAILED,
                    "The upstream document source could not convert this supplement.",
                )
                return
            if final:
                await fail_with_reason(
                    FileReason.PROVIDER_NOT_CONVERTED,
                    "No converted text is available for this supplement.",
                )
                return

            remaining = deadline - clock()
            if remaining <= 0:
                await fail_with_reason(
                    FileReason.NOT_CONVERTED_IN_TIME,
                    "The uploaded supplement was not converted before the wait limit elapsed.",
                )
                return
            await sleep(min(poll_seconds, remaining))

        if clock() >= lifetime_ends_at:
            await fail_with_reason(FileReason.NOT_CONVERTED_IN_TIME, "The supplement wait expired.")
            return
        waiting = False
        await checkpoint(pdf_job_service.ADDING_SUPPLEMENTS_STAGE)
        if normalize_md5(source_artifact.md5sum) != request.uploaded_md5:
            await fail_with_reason(
                FileReason.FILE_CHANGED_SINCE_LISTED,
                "The upstream source file no longer matches the uploaded supplement.",
            )
            return
        expected_converted_md5 = normalize_md5(converted_artifact.md5sum)
        if not expected_converted_md5:
            await fail_with_reason(
                FileReason.FILE_NOT_TICKABLE,
                "The upstream document source did not provide a valid checksum for the converted supplement text.",
            )
            return

        limits = current_file_check_limits()
        single_title_required = provider.converted_text_has_single_title(source_artifact)
        per_worksheet_checks = provider.converted_text_uses_per_worksheet_checks(source_artifact)
        profile = FileProfile(
            single_title_required=single_title_required,
            per_worksheet_checks=per_worksheet_checks,
        )
        download_cap = limits.download_cap_for(profile)

        def _assess(content_bytes: bytes):
            if hashlib.md5(content_bytes).hexdigest() != expected_converted_md5:
                return None
            return (
                content_bytes,
                hashlib.sha256(content_bytes).hexdigest(),
                assess_converted_file(content_bytes, profile, limits),
            )

        try:
            outcome = await download_provider_file(
                provider,
                converted_artifact.artifact_id,
                request_bearer_token=token,
                max_bytes=download_cap,
                use=_assess,
            )
        except DocumentSourceLoginExpired:
            raise
        except DocumentSourceError as exc:
            if isinstance(exc, DocumentSourceUnavailable):
                _report_manual_provider_outage(exc, phase="converted_text_download")
            await fail_with_reason(FileReason.SOURCE_DOWNLOAD_FAILED, "Could not download converted supplement text.")
            return

        if outcome.failure is not None:
            if outcome.failure is ProviderFileDownloadFailure.UNAVAILABLE:
                _report_manual_provider_outage(DocumentSourceUnavailable(), phase="converted_text_download")
            failure_map = {
                ProviderFileDownloadFailure.TOO_LARGE: FileReason.TOO_LARGE,
                ProviderFileDownloadFailure.MISSING: FileReason.SOURCE_FILE_MISSING,
                ProviderFileDownloadFailure.UNAVAILABLE: FileReason.SOURCE_UNAVAILABLE,
                ProviderFileDownloadFailure.ACCESS_DENIED: FileReason.ACCESS_DENIED,
            }
            await fail_with_reason(
                failure_map[outcome.failure],
                "Could not download converted supplement text from the upstream document source.",
                limit_value=outcome.limit_value,
            )
            return

        if outcome.result is None:
            await fail_with_reason(
                FileReason.FILE_CHANGED_SINCE_LISTED,
                "The converted supplement text changed before download completed.",
            )
            return

        converted_bytes, markdown_sha256, assessment = outcome.result
        if assessment.refused:
            assert assessment.reason is not None
            await fail_with_reason(
                assessment.reason,
                _assessment_refusal_message(assessment),
                measured_value=assessment.measured_value,
                limit_value=assessment.limit_value,
            )
            return

        raw_markdown_text = converted_bytes.decode("utf-8")
        markdown_text = filter_workbook_markdown(raw_markdown_text, assessment)
        stored_markdown_bytes = markdown_text.encode("utf-8")
        stored_markdown_sha256 = (
            markdown_sha256
            if markdown_text == raw_markdown_text
            else hashlib.sha256(stored_markdown_bytes).hexdigest()
        )
        sheet_summary = assessment.sheet_summary
        page_provenance_raw: bytes | None = None
        if (
            request.spooled_pdf_path is not None
            and source_artifact.artifact_format is SourceArtifactFormat.PDF
        ):
            provenance_artifact = page_provenance_artifact_for_converted_text(
                provider=provider,
                source_artifact=source_artifact,
                converted_artifact=converted_artifact,
                artifacts=artifacts,
                conversion_result=conversion_answer,
                authorized_group_ids=authorized_groups,
                bearer_kind=request.context.bearer_kind,
            )
            if provenance_artifact is not None:
                page_provenance_raw, is_outage = await _download_page_provenance(
                    provider,
                    provenance_artifact,
                    token=token,
                    context_id=request.provider_file_id,
                )
                if is_outage:
                    report_page_provenance_outage(1)

        try:
            if page_provenance_raw is not None:
                elements, _warnings = await run_text_cleanup(
                    provider_markdown_to_pipeline_elements,
                    markdown_text,
                    (),
                    provider=provider,
                    page_provenance=page_provenance_raw,
                    expected_pdf_sha256=request.pdf_sha256,
                    context_id=request.provider_file_id,
                    log_id=request.provider_file_id,
                )
            else:
                elements, _warnings = await run_text_cleanup(
                    provider_markdown_to_pipeline_elements,
                    markdown_text,
                    (),
                    provider=provider,
                    log_id=request.provider_file_id,
                )
        except DocumentSourceMarkdownValidationError:
            await fail_with_reason(FileReason.MARKDOWN_INVALID, "Provider converted Markdown failed validation.")
            return

        if request.spooled_pdf_path is None:
            elements = strip_element_page_numbers(elements)

        prepared = await prepare_file_pieces(
            elements,
            document_id=str(document_id),
            sectioning=structural_sections(
                file_title_is_first_heading=single_title_required,
                fallback_section=request.display_name,
            ),
            strategy=ChunkingStrategy.get_research_strategy(),
            stage_checkpoint=checkpoint,
        )
        if not prepared.chunks:
            await fail_with_reason(
                FileReason.MARKDOWN_INVALID,
                "Provider converted Markdown produced no indexable chunks.",
            )
            return

        await checkpoint("saving_files")
        await _cleanup_failed_supplement_leftovers(document_id, request.owner_user_id, subject)
        if request.spooled_pdf_path is not None:
            assert pdf_path is not None and request.pdf_sha256 is not None
            assert request.pdf_size is not None and request.pdf_page_count is not None
            stored_fields: dict[str, Any] = {
                "display_mode": DISPLAY_MODE_LOCAL_PDF,
                "file_path": pdf_path,
                "file_hash": _scoped_file_hash(request.owner_user_id, request.pdf_sha256),
                "file_size": request.pdf_size,
                "page_count": request.pdf_page_count,
                "source_provider_pdf_artifact_id": source_artifact.artifact_id,
            }
        else:
            stored_fields = {
                "display_mode": DISPLAY_MODE_TEXT,
                "file_path": markdown_path,
                "file_hash": _scoped_file_hash(request.owner_user_id, stored_markdown_sha256),
                "file_size": len(stored_markdown_bytes),
                "page_count": None,
                "source_provider_pdf_artifact_id": None,
            }

        row = PDFDocumentFile(
            id=file_id,
            document_id=document_id,
            role=FILE_ROLE_SUPPLEMENT,
            display_name=request.display_name,
            status=FILE_STATUS_PENDING,
            tab_order=0,
            **stored_fields,
            processed_json_path=processed_path,
            source_markdown_path=markdown_path,
            source_provider_source_file_id=source_artifact.artifact_id,
            source_provider_converted_artifact_id=converted_artifact.artifact_id,
            source_md5=request.uploaded_md5,
            source_converted_artifact_sha256=markdown_sha256,
            source_file_class=str(
                converted_artifact.metadata.get("file_class") or converted_artifact.role.value
            ),
            source_file_extension=request.file_extension,
            source_artifact_status=converted_artifact.status.value,
            source_import_status="processing",
            source_imported_at=datetime.now(timezone.utc),
            source_access_scope=source_artifact.access_policy.scope.value,
            source_access_group_ids=list(source_artifact.access_policy.group_ids),
            sheet_summary=sheet_summary.to_dict() if sheet_summary is not None else None,
        )
        write_started = True
        await _finish_mutation(
            asyncio.to_thread(
                _insert_supplement_row_atomic,
                document_id=document_id,
                owner_user_id=request.owner_user_id,
                row=row,
                text_bytes=prepared.text_bytes,
            )
        )

        saved_md = await _finish_mutation(
            _save_source_markdown(markdown=markdown_text, file_id=file_id, user_id=subject)
        )
        saved_json = await _finish_mutation(
            _save_processed_json(elements=prepared.elements, file_id=file_id, user_id=subject)
        )
        if (saved_md, saved_json) != (markdown_path, processed_path):
            raise DocumentFileError("Stored supplement path mismatch")
        if request.spooled_pdf_path is not None and pdf_path is not None:
            stored_size, stored_sha256 = await _finish_mutation(
                asyncio.to_thread(_copy_provider_pdf_and_measure, request.spooled_pdf_path, pdf_path)
            )
            if stored_size != request.pdf_size or stored_sha256 != request.pdf_sha256:
                raise _StoredPdfIntegrityError("Stored supplement PDF integrity mismatch")

        await checkpoint("vector_storage")
        weaviate_client = resolve_weaviate()
        await _store_supplement_pieces_safe(
            prepared,
            document_id=document_id,
            file_id=file_id,
            owner_subject=subject,
            weaviate_client=weaviate_client,
            outer_checkpoint=checkpoint,
        )

        await checkpoint("finishing")

        async def _commit_provider_supplement_ready() -> None:
            nonlocal committed
            added_entry = _supplement_job_entry(
                provider_file_id=request.provider_file_id,
                display_name=request.display_name,
                state=SupplementState.ADDED,
                file_id=file_id,
            )
            complete_cb = _complete_job_in_session_callback(
                job_id=job_id,
                document_id=document_id,
                message=f"Uploaded and converted supplement {request.display_name}.",
                metadata={"supplements": [added_entry], "uploaded_file_id": str(file_id)},
            )
            await asyncio.to_thread(
                mark_files_ready,
                {file_id: prepared.text_bytes},
                on_ready_in_session=complete_cb,
            )
            committed = True

        await _finish_mutation(_commit_provider_supplement_ready())

        try:
            await _after_add(document_id, subject, weaviate_client)
        except Exception as exc:  # noqa: BLE001 - committed file remains readable
            _report_supplement_failure(
                exc,
                operation="manual_provider_supplement_after_add_failed",
                message="Refreshing paper counts after provider-converted supplement upload failed",
                level="warning",
                extra_context={"document_id": str(document_id)},
            )
    except pdf_job_service.WaitAttemptEnded:
        return
    except asyncio.CancelledError:
        if waiting:
            await asyncio.to_thread(_write_job_terminal_state, lambda: pdf_job_service.pause_supplement_wait(
                job_id=job_id, reason="backend_restart",
            ))
            raise
        if write_started and not committed:
            await _drain_after_cancel(
                _undo(document_id, subject, [file_id], planned_paths, caller_reports_failure=True),
                operation="manual_provider_supplement_cancelled_rollback_failed",
                message="Provider-converted supplement rollback failed during cancellation",
            )
        if not committed:
            await _drain_after_cancel(
                asyncio.to_thread(
                    _write_job_terminal_state,
                    lambda: pdf_job_service.mark_cancelled(
                        job_id=job_id,
                        document_id=document_id,
                        reconcile_document=False,
                    ),
                ),
                operation="manual_provider_supplement_cancelled_job_status_failed",
                message="Provider-converted supplement job cancellation status write failed",
            )
        raise
    except PDFCancellationError:
        if write_started and not committed:
            await _drain_after_cancel(
                _undo(document_id, subject, [file_id], planned_paths, caller_reports_failure=True),
                operation="manual_provider_supplement_cancelled_rollback_failed",
                message="Provider-converted supplement rollback failed during cancellation",
            )
        if not committed:
            await _drain_after_cancel(
                asyncio.to_thread(
                    _write_job_terminal_state,
                    lambda: pdf_job_service.mark_cancelled(
                        job_id=job_id,
                        document_id=document_id,
                        reconcile_document=False,
                    ),
                ),
                operation="manual_provider_supplement_cancelled_job_status_failed",
                message="Provider-converted supplement job cancellation status write failed",
            )
    except DocumentSourceLoginExpired:
        await _rollback_safely()
        if not committed:
            await asyncio.to_thread(_write_job_terminal_state, lambda: pdf_job_service.pause_supplement_wait(
                job_id=job_id, reason="auth_expired",
            ))
    except ManualSupplementUploadError as refused:
        await _rollback_safely()
        if not committed:
            reason = (
                FileReason(refused.code)
                if refused.code in {member.value for member in FileReason}
                else FileReason.SOURCE_UNAVAILABLE
            )
            await fail_with_reason(
                reason,
                refused.message,
                measured_value=refused.measured_value,
                limit_value=refused.limit_value,
            )
    except Exception as exc:  # noqa: BLE001
        await _rollback_safely()
        if not committed:
            await _finish_mutation(
                asyncio.to_thread(
                    _write_job_terminal_state,
                    lambda: pdf_job_service.mark_failed(
                        job_id=job_id,
                        document_id=document_id,
                        message="Processing the uploaded supplement failed.",
                        stage="failed",
                        metadata={"error_code": "provider_supplement_upload_failed"},
                        reconcile_document=False,
                    ),
                ),
                operation="manual_provider_supplement_job_status_failed",
                message="Provider-converted supplement failure status write failed",
            )
        _report_supplement_failure(
            exc,
            operation="manual_provider_supplement_failed",
            message="Provider-converted manual supplement upload job failed",
            extra_context={"document_id": str(document_id)},
        )
    finally:
        pdf_job_service.wait_attempt.reset(attempt_token)
        await _drain_after_cancel(
            _close_provider(provider),
            operation="manual_provider_supplement_provider_cleanup_failed",
            message="Provider-converted supplement provider cleanup failed",
        )
        if request.spooled_pdf_path is not None:
            await _drain_after_cancel(
                asyncio.to_thread(_clean_provider_upload_spool, job_id),
                operation=_PROVIDER_SPOOL_CLEANUP,
                message="Provider-converted supplement spool cleanup failed",
            )


__all__ = [
    "LocalPdfSupplementJobRequest",
    "ManualSupplementUploadError",
    "ManualSupplementUploadResult",
    "ProviderUploadOptionState",
    "ProviderUploadedSupplementJobRequest",
    "SupplementUploadOptions",
    "get_supplement_upload_options",
    "preflight_manual_supplement_upload",
    "run_local_pdf_supplement_job",
    "run_provider_uploaded_supplement_job",
    "upload_manual_supplement",
]
