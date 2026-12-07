"""Runtime service for upload intake choreography.

The intake output contract is `UploadIntakeResult`, which includes:
- `document_id`
- `job_id`
- initial `status` (always `PENDING`)
- ownership and tenant metadata used by the upload response
"""

# Provider and cross-store cleanup boundaries deliberately catch failures.
# ruff: noqa: BLE001

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, UploadFile
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from src.config import get_pdf_storage_path
from src.lib.document_cleanup import (
    can_start_committed_compensation,
    cleanup_document_curation_dependencies,
    compensate_document_index,
    drain_shielded,
    report_compensation_abort,
    report_compensation_file_cleanup_failure,
    report_sql_cleanup_failure,
    run_thread_drained,
)
from src.lib.document_files.paper_lock import (
    PaperOperationInProgress,
    open_paper_lock_session,
    paper_operation_lock,
)
from src.lib.document_files.service import (
    owned_paper_by_main_file_hash,
    remove_committed_paper_stored_files,
    remove_staged_paper_artifacts,
)
from src.lib.document_sources.access import DocumentSourceRequestContext
from src.lib.document_sources.import_selection import (
    ChecksumImportCandidate,
    ChecksumImportDecision,
    ChecksumImportDecisionStatus,
    select_checksum_import_candidate,
)
from src.lib.document_sources.models import (
    DocumentSourceConfigError,
    DocumentSourceError,
    DocumentSourceProvider,
    ProviderBearerKind,
    SourceAccessScope,
    SourceArtifact,
    SourceConversionResult,
    SourceReference,
    ViewerMode,
)
from src.lib.document_sources.provenance import (
    find_existing_document_by_source,
    sanitize_document_source_provenance,
)
from src.lib.document_sources.registry import (
    LOCAL_PDF_PROVIDER_ID,
    get_configured_document_source_provider,
    get_document_source_provider_metadata,
)
from src.lib.observability import runtime
from src.lib.observability.sentry import hash_sentry_identifier
from src.lib.openai_agents.config import (
    get_document_source_import_enabled,
    get_document_source_provider,
    get_pdf_upload_max_page_count,
)
from src.lib.pdf_jobs.upload_execution_service import (
    ProviderConversionExecutionRequest,
    ProviderMarkdownExecutionRequest,
    UploadExecutionRequest,
    UploadExecutionService,
)
from src.lib.pdf_limits import (
    MAX_PDF_FILE_SIZE_BYTES,
    pdf_file_size_limit_message,
)
from src.lib.pipeline.upload import (
    PDFUploadHandler,
    UploadError,
    generate_checksum,
    is_safe_pdf_filename,
)
from src.lib.storage_permissions import ensure_writable_directory
from src.lib.weaviate_client.documents import (
    create_document,
    delete_document,
    get_document,
)
from src.lib.weaviate_helpers import get_tenant_name
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import (
    DOCUMENT_KIND_LIBRARY,
    FILE_ROLE_MAIN,
    FILE_STATUS_PENDING,
    PDFDocument as ViewerPDFDocument,
    PDFDocumentFile,
)
from src.services.user_service import principal_from_claims, provision_user_async, ProvisionedUser

from . import service as pdf_job_service

logger = logging.getLogger(__name__)

_PDF_DOCUMENT_DUPLICATE_CONSTRAINTS = frozenset(
    {
        "uq_pdf_document_files_main_file_hash",
        "uq_pdf_document_files_file_path",
    }
)

_CHECKSUM_DECISION_ERROR_FIELDS: dict[
    ChecksumImportDecisionStatus,
    tuple[int, str, str, str],
] = {
    ChecksumImportDecisionStatus.NO_MATCH: (
        404,
        "document_source_no_match",
        "No matching source document was found for this PDF.",
        "Choose a PDF already available from the configured document source.",
    ),
    ChecksumImportDecisionStatus.NO_SOURCE_ARTIFACT: (
        422,
        "document_source_no_source_artifact",
        "The document source match did not include an importable source PDF.",
        "Contact support with the uploaded paper details.",
    ),
    # Intentional product behavior (ALL-1343): keep ACCESS_DENIED (HTTP 403)
    # distinct from NO_MATCH (which continues to local PDF processing) even when
    # an authenticated curator has no authorized groups on a restricted paper, so
    # curators know to verify group access and restricted uploads never fall
    # through to local processing.
    ChecksumImportDecisionStatus.ACCESS_DENIED: (
        403,
        "document_source_access_denied",
        "No matching source document is accessible to this curator.",
        "Confirm you are signed in with an account authorized by {provider_label}.",
    ),
    ChecksumImportDecisionStatus.AMBIGUOUS_MATCH: (
        409,
        "document_source_ambiguous_match",
        "Multiple accessible source documents matched this PDF.",
        "Import by reference identifier when selection is available.",
    ),
    ChecksumImportDecisionStatus.NO_CONVERTED_TEXT: (
        409,
        "document_source_no_converted_text",
        "The source document does not have converted Markdown available.",
        "Try again after the document source has converted text for this paper.",
    ),
    ChecksumImportDecisionStatus.CONVERSION_RUNNING: (
        409,
        "document_source_conversion_running",
        "The source document conversion is still running.",
        "Try again after conversion completes.",
    ),
    ChecksumImportDecisionStatus.CONVERSION_FAILED: (
        422,
        "document_source_conversion_failed",
        "The source document conversion failed.",
        "Contact support with the uploaded paper details.",
    ),
    ChecksumImportDecisionStatus.LOCAL_PDF_REQUIRED: (
        503,
        "document_source_local_pdf_import_unavailable",
        "The uploaded PDF must be processed locally, but no local import candidate was selected.",
        "Try uploading the PDF again or contact support.",
    ),
    ChecksumImportDecisionStatus.READY: (
        503,
        "document_source_ready_import_unavailable",
        "The source document has converted Markdown, but upload import is not fully enabled yet.",
        "Try again after provider Markdown upload import is enabled.",
    ),
}


@dataclass(frozen=True)
class ProviderChecksumImportPlan:
    """Ready provider-backed import selected during upload intake."""

    provider: str
    checksum: str
    source_artifact: SourceArtifact
    converted_artifact: SourceArtifact | None
    source_provenance: dict[str, Any]
    curator_token: str = field(repr=False)
    bearer_kind: ProviderBearerKind
    wait_for_conversion: bool = False
    figure_metadata_artifact_ids: tuple[str, ...] = ()
    page_provenance_artifact_id: str | None = None
    page_provenance_resolved: bool = False
    authorized_group_ids: tuple[str, ...] = ()
    source_reference: SourceReference | None = None
    # The provider's answer when the checksum decision sent its on-demand request,
    # and when it was sent.
    conversion_answer: SourceConversionResult | None = None
    conversion_requested_at: datetime | None = None


class UploadIntakeValidationError(ValueError):
    """Raised when an upload request fails validation checks."""

    def __init__(self, message: str, *, client_detail: object | None = None):
        super().__init__(message)
        self.client_detail = client_detail


class UploadIntakeDuplicateError(Exception):
    """Raised when upload intake detects a duplicate document."""

    def __init__(self, detail: dict[str, Any]):
        super().__init__("duplicate upload")
        self.detail = detail


class UploadIntakeProviderDecisionError(Exception):
    """Raised when provider-backed upload intake cannot continue locally."""

    def __init__(self, *, status_code: int, detail: dict[str, Any]):
        super().__init__(str(detail.get("message") or "provider import unavailable"))
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class UploadIntakeResult:
    """Intake output contract consumed by the HTTP endpoint layer."""

    document_id: str
    job_id: str
    user_id: int
    filename: str
    status: str
    upload_timestamp: datetime
    processing_started_at: datetime | None
    processing_completed_at: datetime | None
    file_size_bytes: int
    weaviate_tenant: str
    chunk_count: int | None
    error_message: str | None


def external_document_source_import_enabled() -> bool:
    """Return whether upload intake should use an external source provider."""

    return (
        get_document_source_import_enabled()
        and get_document_source_provider().strip().lower() != LOCAL_PDF_PROVIDER_ID
    )


def _enum_or_string(value: object) -> str | None:
    if isinstance(value, Enum):
        return str(value.value)
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


class UploadIntakeService:
    """Orchestrate upload intake from file receipt through durable job dispatch."""

    def __init__(
        self,
        *,
        upload_execution_service: UploadExecutionService,
        session_factory: Callable[[], Session] = SessionLocal,
        storage_path_provider: Callable[[], Path] = get_pdf_storage_path,
        upload_handler_factory: Callable[[Path], PDFUploadHandler] | None = None,
        principal_from_claims_fn: Callable[[dict[str, Any]], Any] = principal_from_claims,
        provision_user_fn: Callable[[Any], Awaitable[ProvisionedUser]] = provision_user_async,
        create_document_fn: Callable[[str, Any], Any] = create_document,
        get_document_fn: Callable[..., Any] = get_document,
        delete_document_fn: Callable[..., Awaitable[dict[str, Any]]] = delete_document,
        create_job_fn: Callable[..., Any] = pdf_job_service.create_job,
        tenant_name_resolver: Callable[[str], str] = get_tenant_name,
        cleanup_document_dependencies_fn: Callable[[Session, uuid.UUID], Any] = cleanup_document_curation_dependencies,
        document_source_import_enabled_fn: Callable[[], bool] = external_document_source_import_enabled,
        document_source_provider_factory: Callable[[], DocumentSourceProvider] = get_configured_document_source_provider,
        checksum_import_selector: Callable[
            ...,
            Awaitable[ChecksumImportDecision],
        ] = select_checksum_import_candidate,
        find_existing_source_document_fn: Callable[..., Any] = find_existing_document_by_source,
        max_page_count_provider: Callable[[], int] = get_pdf_upload_max_page_count,
        get_active_job_fn: Callable[..., Any] | None = None,
        paper_operation_lock_fn: Callable[[uuid.UUID | str], Any] | None = None,
    ) -> None:
        self.upload_execution_service = upload_execution_service
        self._session_factory = session_factory
        self._storage_path_provider = storage_path_provider
        self._upload_handler_factory = upload_handler_factory or self._default_upload_handler_factory
        self._principal_from_claims = principal_from_claims_fn
        self._provision_user = provision_user_fn
        self._create_document = create_document_fn
        self._get_document = get_document_fn
        self._delete_document = delete_document_fn
        self._create_job = create_job_fn
        self._tenant_name_resolver = tenant_name_resolver
        self._cleanup_document_dependencies = cleanup_document_dependencies_fn
        self._document_source_import_enabled = document_source_import_enabled_fn
        self._document_source_provider_factory = document_source_provider_factory
        self._checksum_import_selector = checksum_import_selector
        self._find_existing_source_document = find_existing_source_document_fn
        self._max_page_count_provider = max_page_count_provider
        self._get_active_job_fn = get_active_job_fn
        self._paper_operation_lock_fn = paper_operation_lock_fn

    @staticmethod
    def _default_upload_handler_factory(storage_path: Path) -> PDFUploadHandler:
        return PDFUploadHandler(storage_path=storage_path)

    async def intake_upload(
        self,
        *,
        background_tasks: BackgroundTasks,
        file: UploadFile,
        user: dict[str, Any],
        document_source_context: DocumentSourceRequestContext | None = None,
    ) -> UploadIntakeResult:
        """Execute upload intake choreography and return response-ready output."""
        self._validate_pdf_filename(file.filename)

        user_sub = user["sub"]
        base_storage = self._storage_path_provider()
        user_storage_path = ensure_writable_directory(base_storage / user_sub)

        upload_handler = self._upload_handler_factory(user_storage_path)
        try:
            saved_path, document = await upload_handler.save_uploaded_pdf(file)
        except UploadError as upload_error:
            raise UploadIntakeValidationError(str(upload_error)) from upload_error
        document_id_str = str(document.id)
        file_size_bytes = saved_path.stat().st_size
        self._validate_saved_pdf_size(
            saved_path,
            file_size_bytes,
            base_storage=base_storage,
            user_sub=user_sub,
            document_id=document_id_str,
        )
        page_count = document.metadata.page_count
        self._validate_pdf_page_count(
            saved_path,
            page_count=page_count,
            max_page_count=self._max_page_count_provider(),
            base_storage=base_storage,
            user_sub=user_sub,
            document_id=document_id_str,
        )

        try:
            db_user = await self._provision_user(self._principal_from_claims(user))
        except Exception:
            # Provisioning owns a separate transaction. Its failures must not
            # enter the PDF duplicate-row recovery path below.
            await self._compensate_persistence_failure(
                user_sub=user_sub,
                document_id=document_id_str,
                saved_path=saved_path,
                weaviate_document_created=False,
            )
            raise

        raw_checksum = document.metadata.checksum
        scoped_file_hash = hashlib.sha256(f"{db_user.id}:{raw_checksum}".encode()).hexdigest()
        session = self._session_factory()
        weaviate_document_created = False

        try:
            existing = (
                session.execute(
                    owned_paper_by_main_file_hash(db_user.id, (scoped_file_hash, raw_checksum))
                )
                .scalars()
                .first()
            )

            if existing:
                existing = await self._resolve_phantom_duplicate(
                    session=session,
                    existing=existing,
                    user_sub=user_sub,
                )

            if existing:
                if not self._cleanup_saved_file_artifacts(
                    saved_path,
                    base_storage=base_storage,
                    user_sub=user_sub,
                    document_id=document_id_str,
                ):
                    report_compensation_file_cleanup_failure(
                        component="pdf_jobs",
                        document_id=document_id_str,
                        sql_record_committed=False,
                        weaviate_document_created=False,
                    )
                raise UploadIntakeDuplicateError(self._duplicate_detail(existing))

            provider_import_plan: ProviderChecksumImportPlan | None = None
            if self._document_source_import_enabled():
                provider_checksum = await generate_checksum(saved_path, algorithm="md5")
                provider_import_plan = await self._select_provider_checksum_import_or_raise(
                    checksum=provider_checksum,
                    document_source_context=document_source_context,
                    saved_path=saved_path,
                    session=session,
                    owner_user_id=db_user.id,
                    base_storage=base_storage,
                    user_sub=user_sub,
                    document_id=document_id_str,
                )
                if provider_import_plan is not None:
                    document.source_provenance = provider_import_plan.source_provenance

            await self._create_document(user_sub, document)
            weaviate_document_created = True

            relative_path = saved_path.relative_to(base_storage)
            relative_path_string = str(relative_path).replace("\\", "/")
            source_provenance = (
                provider_import_plan.source_provenance
                if provider_import_plan is not None
                else {}
            )

            record = ViewerPDFDocument(
                id=uuid.UUID(str(document.id)),
                filename=document.filename,
                user_id=db_user.id,
                document_kind=DOCUMENT_KIND_LIBRARY,
                next_chunk_index=0,
                source_provider=source_provenance.get("provider"),
                source_provider_reference_id=source_provenance.get("reference_id"),
                source_provider_reference_curie=source_provenance.get("reference_curie"),
                source_external_ids=source_provenance.get("external_ids"),
            )
            # Every upload is a stored local PDF and becomes the paper's main file.
            record.files.append(PDFDocumentFile(
                role=FILE_ROLE_MAIN,
                display_name=document.filename,
                status=FILE_STATUS_PENDING,
                tab_order=0,
                display_mode=ViewerMode.LOCAL_PDF.value,
                file_path=relative_path_string,
                file_hash=scoped_file_hash,
                file_size=file_size_bytes,
                page_count=page_count,
                source_provider_source_file_id=source_provenance.get("source_file_id"),
                source_provider_pdf_artifact_id=source_provenance.get("pdf_artifact_id"),
                source_provider_converted_artifact_id=source_provenance.get(
                    "converted_artifact_id"
                ),
                source_md5=source_provenance.get("source_md5"),
                source_file_class=source_provenance.get("file_class"),
                source_file_extension=source_provenance.get("file_extension"),
                source_artifact_status=source_provenance.get("artifact_status"),
                source_import_status=(
                    "pending"
                    if provider_import_plan is not None
                    and (
                        provider_import_plan.converted_artifact is not None
                        or provider_import_plan.wait_for_conversion
                    )
                    else None
                ),
                source_access_scope=source_provenance.get("access_scope"),
                source_access_group_ids=source_provenance.get("access_group_ids"),
            ))
            session.add(record)
            session.commit()

        except UploadIntakeDuplicateError:
            raise
        except UploadIntakeProviderDecisionError:
            raise
        except IntegrityError as integrity_error:
            session.rollback()
            logger.warning(
                "Integrity error persisting PDF metadata for document %s (user_id=%s): %s",
                document.id,
                getattr(db_user, "id", "unknown"),
                integrity_error,
            )
            await self._compensate_persistence_failure(
                user_sub=user_sub,
                document_id=str(document.id),
                saved_path=saved_path,
                weaviate_document_created=weaviate_document_created,
            )
            constraint_name = self._extract_integrity_constraint_name(integrity_error)
            if self._is_duplicate_integrity_error(integrity_error, constraint_name):
                existing_after_conflict = (
                    session.execute(
                        owned_paper_by_main_file_hash(
                            db_user.id, (scoped_file_hash, raw_checksum)
                        )
                    )
                    .scalars()
                    .first()
                )
                if existing_after_conflict:
                    raise UploadIntakeDuplicateError(
                        self._duplicate_detail(existing_after_conflict)
                    ) from integrity_error
                raise UploadIntakeDuplicateError(
                    {
                        "error": "duplicate_file",
                        "message": "This file appears to have already been uploaded for your account.",
                        "suggestion": "Refresh Documents and search by filename to load the existing document instead of deleting and re-uploading it.",
                    }
                ) from integrity_error
            raise
        except Exception:
            session.rollback()
            await self._compensate_persistence_failure(
                user_sub=user_sub,
                document_id=str(document.id),
                saved_path=saved_path,
                weaviate_document_created=weaviate_document_created,
            )
            raise
        finally:
            session.close()

        job_values: dict[str, Any] = {}
        if (
            provider_import_plan is not None
            and provider_import_plan.wait_for_conversion
            and provider_import_plan.conversion_answer is not None
        ):
            # The checksum decision sent the provider's on-demand request: the job
            # keeps that fact, so the wait never sends it again (KANBAN-2191 / ALL-1725).
            job_values["metadata"] = {
                pdf_job_service.CONVERSION_REQUESTS_KEY: {
                    "on_demand_sent_at": provider_import_plan.conversion_requested_at.isoformat(),
                },
            }
        try:
            job = self._create_job(
                document_id=document.id,
                user_id=db_user.id,
                filename=document.filename,
                **job_values,
            )
        except Exception:
            await self._compensate_job_creation_failure(
                user_sub=user_sub,
                document_id=str(document.id),
                saved_path=saved_path,
                weaviate_document_created=weaviate_document_created,
            )
            raise
        job_id = job.job_id

        if provider_import_plan is not None and provider_import_plan.converted_artifact is not None:
            provider_execution_request = ProviderMarkdownExecutionRequest(
                document_id=document.id,
                job_id=job_id,
                user_id=user_sub,
                owner_user_id=db_user.id,
                filename=document.filename,
                converted_artifact_id=provider_import_plan.converted_artifact.artifact_id,
                curator_token=provider_import_plan.curator_token,
                bearer_kind=provider_import_plan.bearer_kind,
                source_provenance=provider_import_plan.source_provenance,
                figure_metadata_artifact_ids=provider_import_plan.figure_metadata_artifact_ids,
                page_provenance_artifact_id=provider_import_plan.page_provenance_artifact_id,
                page_provenance_resolved=provider_import_plan.page_provenance_resolved,
                expected_pdf_sha256=raw_checksum,
                authorized_group_ids=provider_import_plan.authorized_group_ids,
                source_reference=provider_import_plan.source_reference,
                file_path=saved_path,
                conversion_requested=provider_import_plan.conversion_answer is not None,
                last_conversion_answer=provider_import_plan.conversion_answer,
            )
            await self.upload_execution_service.dispatch_provider_markdown_execution(
                background_tasks=background_tasks,
                request=provider_execution_request,
            )
        elif provider_import_plan is not None and provider_import_plan.wait_for_conversion:
            await self.upload_execution_service.dispatch_provider_conversion_execution(
                background_tasks=background_tasks,
                request=ProviderConversionExecutionRequest(
                    document_id=document.id,
                    job_id=job_id,
                    user_id=user_sub,
                    owner_user_id=db_user.id,
                    filename=document.filename,
                    reference=_provider_reference_from_provenance(
                        provider_import_plan.source_provenance
                    ),
                    source_artifact_id=provider_import_plan.source_artifact.artifact_id,
                    curator_token=provider_import_plan.curator_token,
                    bearer_kind=provider_import_plan.bearer_kind,
                    source_provenance=provider_import_plan.source_provenance,
                    figure_metadata_artifact_ids=provider_import_plan.figure_metadata_artifact_ids,
                    expected_pdf_sha256=raw_checksum,
                    authorized_group_ids=provider_import_plan.authorized_group_ids,
                    source_reference=provider_import_plan.source_reference,
                    file_path=saved_path,
                    conversion_answer=provider_import_plan.conversion_answer,
                ),
            )
        else:
            execution_request = UploadExecutionRequest(
                document_id=document.id,
                job_id=job_id,
                user_id=user_sub,
                file_path=saved_path,
            )
            await self.upload_execution_service.dispatch_upload_execution(
                background_tasks=background_tasks,
                request=execution_request,
            )

        return UploadIntakeResult(
            document_id=document.id,
            job_id=job_id,
            user_id=db_user.id,
            filename=document.filename,
            status="PENDING",
            upload_timestamp=datetime.now(timezone.utc),
            processing_started_at=None,
            processing_completed_at=None,
            file_size_bytes=file_size_bytes,
            weaviate_tenant=self._tenant_name_resolver(user_sub),
            chunk_count=None,
            error_message=None,
        )

    async def _select_provider_checksum_import_or_raise(
        self,
        *,
        checksum: str,
        document_source_context: DocumentSourceRequestContext | None,
        saved_path: Path,
        session: Session,
        owner_user_id: int,
        base_storage: Path,
        user_sub: str,
        document_id: str,
    ) -> ProviderChecksumImportPlan | None:
        def _cleanup_staged() -> None:
            if not self._cleanup_saved_file_artifacts(
                saved_path,
                base_storage=base_storage,
                user_sub=user_sub,
                document_id=document_id,
            ):
                report_compensation_file_cleanup_failure(
                    component="pdf_jobs",
                    document_id=document_id,
                    sql_record_committed=False,
                    weaviate_document_created=False,
                )

        if document_source_context is None:
            _cleanup_staged()
            raise UploadIntakeProviderDecisionError(
                status_code=503,
                detail={
                    "error": "document_source_context_unavailable",
                    "message": (
                        "Document-source import is enabled, but request authorization "
                        "context is unavailable."
                    ),
                    "suggestion": "Refresh the page and try the upload again.",
                },
            )
        curator_token = (document_source_context.curator_token or "").strip()

        provider: DocumentSourceProvider | None = None
        try:
            provider = self._document_source_provider_factory()
            decision = await self._checksum_import_selector(
                provider=provider,
                checksum=checksum,
                authorized_group_ids=document_source_context.authorized_group_ids,
                bearer_kind=document_source_context.bearer_kind,
                request_bearer_token=curator_token or None,
                allow_conversion_request=bool(curator_token),
            )
        except (DocumentSourceConfigError, DocumentSourceError) as exc:
            _cleanup_staged()
            try:
                runtime.report_runtime_exception(
                    runtime.sanitized_runtime_error("Document-source checksum lookup failed"),
                    component="upload_intake",
                    operation="checksum_lookup_failed",
                    context={"exception_type": type(exc).__name__},
                )
            except Exception:
                logger.warning("Failed to report checksum lookup failure", extra={"sentry_skip_event": True})
            raise UploadIntakeProviderDecisionError(
                status_code=503,
                detail={
                    "error": "document_source_unavailable",
                    "message": "Document-source lookup is unavailable.",
                    "suggestion": "Try again later or contact support if this persists.",
                },
            ) from exc
        finally:
            if provider is not None:
                try:
                    await provider.aclose()
                except Exception as cleanup_err:
                    logger.warning(
                        "Best-effort document-source provider cleanup failed: %s",
                        cleanup_err,
                    )

        if decision.status is ChecksumImportDecisionStatus.NO_MATCH:
            logger.info(
                "Document-source checksum lookup found no match for uploaded PDF; "
                "continuing with local PDF processing."
            )
            return None

        use_local_pdf_with_provenance = False
        if decision.status is ChecksumImportDecisionStatus.LOCAL_PDF_REQUIRED:
            if decision.selected is None:
                _cleanup_staged()
                raise self._provider_decision_error(decision)
            if not decision.preserve_source_provenance:
                logger.info(
                    "Document-source checksum match requires exact uploaded PDF bytes; "
                    "continuing with local PDF processing provider=%s source_artifact=%s",
                    decision.provider,
                    decision.selected.source_artifact.artifact_id,
                )
                return None
            logger.info(
                "Document-source checksum match requires local PDF parsing while preserving "
                "matched paper provenance provider=%s source_artifact=%s",
                decision.provider,
                decision.selected.source_artifact.artifact_id,
            )
            use_local_pdf_with_provenance = True

        wait_for_conversion = (
            decision.status is ChecksumImportDecisionStatus.CONVERSION_RUNNING
            and decision.selected is not None
        )
        if not decision.is_ready and not wait_for_conversion and not use_local_pdf_with_provenance:
            _cleanup_staged()
            raise self._provider_decision_error(decision)
        if decision.selected is None:
            _cleanup_staged()
            raise self._provider_decision_error(decision)
        if (
            decision.selected.converted_artifact is None
            and not wait_for_conversion
            and not use_local_pdf_with_provenance
        ):
            provider_label = _provider_display_label(decision.provider)
            _cleanup_staged()
            raise UploadIntakeProviderDecisionError(
                status_code=409,
                detail={
                    "error": "document_source_no_converted_text",
                    "message": (
                        f"The {provider_label} match does not have converted Markdown "
                        "available for import."
                    ),
                    "provider": decision.provider,
                    "status": decision.status.value,
                    "suggestion": (
                        f"Try again after {provider_label} conversion completes for this paper."
                    ),
                },
            )
        if (
            (decision.selected.converted_artifact is not None or wait_for_conversion)
            and not curator_token
        ):
            _cleanup_staged()
            raise UploadIntakeProviderDecisionError(
                status_code=503,
                detail={
                    "error": "document_source_curator_token_unavailable",
                    "message": (
                        "Document-source import requires a request curator token for "
                        "provider conversion or download."
                    ),
                    "provider": decision.provider,
                    "status": decision.status.value,
                    "suggestion": "Refresh the page and try the upload again.",
                },
            )

        try:
            source_provenance = self._build_provider_source_provenance(
                provider=decision.provider,
                checksum=decision.checksum,
                selected=decision.selected,
            )
        except UploadIntakeProviderDecisionError:
            _cleanup_staged()
            raise
        existing_source_document = self._find_existing_source_document(
            session,
            user_id=owner_user_id,
            source_provider=decision.provider,
            reference_id=source_provenance.get("reference_id"),
            reference_curie=source_provenance.get("reference_curie"),
            converted_artifact_id=source_provenance.get("converted_artifact_id"),
            source_md5=source_provenance.get("source_md5"),
        )
        if existing_source_document:
            _cleanup_staged()
            raise UploadIntakeDuplicateError(
                {
                    "error": "duplicate_file",
                    "message": (
                        "This provider document has already been imported on "
                        f"{existing_source_document.upload_timestamp.strftime('%B %d, %Y at %I:%M %p')}"
                    ),
                    "existing_document_id": str(existing_source_document.id),
                    "uploaded_at": existing_source_document.upload_timestamp.isoformat(),
                    "suggestion": (
                        "If you want to re-process this file, delete the existing document "
                        "first and then upload again."
                    ),
                }
            )

        source_reference: SourceReference | None = None
        if source_provenance.get("reference_curie") or source_provenance.get("reference_id"):
            source_reference = SourceReference(
                provider=decision.provider,
                reference_id=source_provenance.get("reference_id"),
                reference_curie=source_provenance.get("reference_curie"),
                external_ids=source_provenance.get("external_ids") or {},
                open_access=(
                    decision.selected.source_artifact.access_policy.scope
                    is SourceAccessScope.GLOBAL
                ),
            )

        return ProviderChecksumImportPlan(
            provider=decision.provider,
            checksum=decision.checksum,
            source_artifact=decision.selected.source_artifact,
            converted_artifact=decision.selected.converted_artifact,
            source_provenance=source_provenance,
            curator_token=curator_token,
            bearer_kind=document_source_context.bearer_kind,
            wait_for_conversion=wait_for_conversion,
            figure_metadata_artifact_ids=tuple(
                artifact.artifact_id
                for artifact in decision.selected.provider_metadata_artifacts
            ),
            page_provenance_artifact_id=(
                decision.selected.page_provenance_artifact.artifact_id
                if decision.selected.page_provenance_artifact is not None
                else None
            ),
            page_provenance_resolved=(
                decision.selected.page_provenance_artifact is not None
                or decision.conversion_answer is not None
            ),
            authorized_group_ids=tuple(document_source_context.authorized_group_ids),
            source_reference=source_reference,
            conversion_answer=decision.conversion_answer,
            conversion_requested_at=decision.conversion_requested_at,
        )

    @staticmethod
    def _build_provider_source_provenance(
        *,
        provider: str,
        checksum: str,
        selected: ChecksumImportCandidate,
    ) -> dict[str, Any]:
        source_artifact = selected.source_artifact
        converted_artifact = selected.converted_artifact
        raw_provenance = {
            "provider": provider,
            "reference_id": source_artifact.reference_id
            or (converted_artifact.reference_id if converted_artifact is not None else None),
            "reference_curie": source_artifact.reference_curie
            or (converted_artifact.reference_curie if converted_artifact is not None else None),
            "source_file_id": source_artifact.metadata.get("source_file_id")
            or source_artifact.artifact_id,
            "pdf_artifact_id": source_artifact.artifact_id,
            "source_md5": source_artifact.md5sum or checksum,
            "file_class": source_artifact.metadata.get("file_class")
            or _enum_or_string(source_artifact.role),
            "file_extension": source_artifact.metadata.get("file_extension")
            or _enum_or_string(source_artifact.artifact_format),
            "artifact_status": _enum_or_string(source_artifact.status),
            "access_scope": _enum_or_string(source_artifact.access_policy.scope),
            "access_group_ids": list(source_artifact.access_policy.group_ids),
            "viewer_mode": ViewerMode.LOCAL_PDF.value,
        }
        if converted_artifact is not None:
            raw_provenance.update(
                {
                    "converted_artifact_id": converted_artifact.artifact_id,
                    "file_class": converted_artifact.metadata.get("file_class")
                    or _enum_or_string(converted_artifact.role),
                    "file_extension": converted_artifact.metadata.get("file_extension")
                    or _enum_or_string(converted_artifact.artifact_format),
                    "artifact_status": _enum_or_string(converted_artifact.status),
                }
            )
        external_ids = source_artifact.metadata.get("external_ids")
        if external_ids:
            raw_provenance["external_ids"] = external_ids
        sanitized = sanitize_document_source_provenance(raw_provenance)
        if not sanitized:
            raise UploadIntakeProviderDecisionError(
                status_code=503,
                detail={
                    "error": "document_source_provenance_unavailable",
                    "message": "Document-source import could not build safe source provenance.",
                    "provider": provider,
                    "status": ChecksumImportDecisionStatus.READY.value,
                    "suggestion": "Try again later or contact support if this persists.",
                },
            )
        return sanitized

    @staticmethod
    def _provider_decision_error(
        decision: ChecksumImportDecision,
    ) -> UploadIntakeProviderDecisionError:
        status_code, error, message, suggestion = _provider_decision_error_fields(
            decision.status,
            provider=decision.provider,
        )
        detail: dict[str, Any] = {
            "error": error,
            "message": message,
            "provider": decision.provider,
            "status": decision.status.value,
            "suggestion": suggestion,
        }
        if decision.status is ChecksumImportDecisionStatus.AMBIGUOUS_MATCH:
            detail["match_count"] = decision.metadata.get("match_count")
        return UploadIntakeProviderDecisionError(
            status_code=status_code,
            detail=detail,
        )

    def _remove_committed_paper_files(
        self,
        *,
        document_id: str,
        user_sub: str,
        saved_path: Path,
        lock_conn: Any,
        document_id_hash: str | None,
    ) -> bool:
        bound_session = open_paper_lock_session(lock_conn)
        session = bound_session if bound_session is not None else self._session_factory()
        base_storage = self._storage_path_provider()
        try:
            return remove_committed_paper_stored_files(
                session,
                document_id=document_id,
                user_sub=user_sub,
                base_storage=base_storage,
                fallback_cleanup=lambda: self._cleanup_saved_file_artifacts(
                    saved_path,
                    base_storage=base_storage,
                    user_sub=user_sub,
                    document_id=document_id,
                ),
            )
        except Exception as cleanup_err:
            session.rollback()
            logger.warning(
                "Failed to snapshot/remove committed PDF artifacts (%s, document_id_hash=%s)",
                type(cleanup_err).__name__,
                document_id_hash,
                extra={"sentry_skip_event": True},
            )
            return False
        finally:
            session.close()

    def _delete_committed_sql_row(
        self,
        *,
        document_id: str,
        lock_conn: Any,
    ) -> None:
        bound_session = open_paper_lock_session(lock_conn)
        cleanup_session = bound_session if bound_session is not None else self._session_factory()
        try:
            persisted = (
                cleanup_session.execute(
                    select(ViewerPDFDocument).where(
                        ViewerPDFDocument.id == uuid.UUID(document_id),
                    )
                )
                .scalars()
                .first()
            )
            if persisted:
                cleanup_session.delete(persisted)
                cleanup_session.commit()
        except Exception as cleanup_err:
            cleanup_session.rollback()
            report_sql_cleanup_failure(
                component="pdf_jobs",
                document_id=document_id,
                exception_type=type(cleanup_err).__name__,
            )
        finally:
            cleanup_session.close()

    async def _compensate_job_creation_failure(
        self,
        *,
        user_sub: str,
        document_id: str,
        saved_path: Path,
        weaviate_document_created: bool,
    ) -> None:
        lock_fn = self._paper_operation_lock_fn or paper_operation_lock
        get_active_job = self._get_active_job_fn or pdf_job_service.get_active_job_for_document
        document_id_hash = hash_sentry_identifier(document_id)

        step = "paper_lock_acquire"
        try:
            async with lock_fn(document_id) as lock_conn:
                step = "committed_cleanup"
                if not await can_start_committed_compensation(
                    get_active_job,
                    document_id=document_id,
                    connection=lock_conn,
                    component="pdf_jobs",
                ):
                    return

                compensation_started = False

                def _mark_compensation_started() -> None:
                    nonlocal compensation_started
                    compensation_started = True

                async def _complete_committed_compensation() -> None:
                    # Snapshot and remove live SQL-owned stored files under the paper row lock
                    # first; if any private PDF cannot be removed, retain SQL and Weaviate ownership.
                    files_removed = await run_thread_drained(
                        self._remove_committed_paper_files,
                        document_id=document_id,
                        user_sub=user_sub,
                        saved_path=saved_path,
                        lock_conn=lock_conn,
                        document_id_hash=document_id_hash,
                        cancellable_before_start=False,
                        on_submit=_mark_compensation_started,
                    )
                    if not files_removed:
                        report_compensation_file_cleanup_failure(
                            component="pdf_jobs",
                            document_id=document_id,
                            sql_record_committed=True,
                            weaviate_document_created=weaviate_document_created,
                        )
                        return

                    if weaviate_document_created:
                        delete_sql_row = await compensate_document_index(
                            self._delete_document,
                            user_sub,
                            document_id,
                            component="pdf_jobs",
                            sql_record_committed=True,
                            connection=lock_conn,
                        )
                        if not delete_sql_row:
                            return

                    await run_thread_drained(
                        self._delete_committed_sql_row,
                        document_id=document_id,
                        lock_conn=lock_conn,
                        cancellable_before_start=False,
                    )

                await drain_shielded(
                    _complete_committed_compensation(),
                    started=lambda: compensation_started,
                )
        except PaperOperationInProgress:
            return
        except Exception as exc:
            report_compensation_abort(
                component="pdf_jobs",
                document_id=document_id,
                step=step,
                exception_type=type(exc).__name__,
            )

    async def _resolve_phantom_duplicate(
        self,
        *,
        session: Session,
        existing: ViewerPDFDocument,
        user_sub: str,
    ) -> ViewerPDFDocument | None:
        try:
            existing_weaviate_doc = await self._get_document(user_sub, str(existing.id), include_chunks=False)
            if existing_weaviate_doc:
                return existing

            logger.warning(
                "Phantom document detected (hash match in PG, missing in Weaviate): %s. Cleaning up old record.",
                existing.id,
            )
            self._cleanup_document_dependencies(session, existing.id)
            session.delete(existing)
            session.commit()
            return None
        except ValueError as not_found_err:
            logger.warning(
                "Phantom document detected (ValueError - not in Weaviate): %s. Cleaning up: %s",
                existing.id,
                not_found_err,
            )
            self._cleanup_document_dependencies(session, existing.id)
            session.delete(existing)
            session.commit()
            return None
        except Exception as check_err:
            logger.error("Error checking phantom status: %s", check_err)
            return existing

    async def _compensate_persistence_failure(
        self,
        *,
        user_sub: str,
        document_id: str,
        saved_path: Path,
        weaviate_document_created: bool,
    ) -> None:
        """Best-effort compensation for partial persistence failures."""
        # Remove staged file artifacts strictly inside the trusted paper folder before
        # deleting Weaviate ownership so cancellation or unlink failure never strands a PDF.
        if not self._cleanup_saved_file_artifacts(
            saved_path,
            base_storage=self._storage_path_provider(),
            user_sub=user_sub,
            document_id=document_id,
        ):
            report_compensation_file_cleanup_failure(
                component="pdf_jobs",
                document_id=document_id,
                sql_record_committed=False,
                weaviate_document_created=weaviate_document_created,
            )
            return
        if weaviate_document_created:
            await compensate_document_index(
                self._delete_document,
                user_sub,
                document_id,
                component="pdf_jobs",
                sql_record_committed=False,
            )

    @staticmethod
    def _cleanup_saved_file_artifacts(
        saved_path: Path,
        *,
        base_storage: Path,
        user_sub: str,
        document_id: str,
    ) -> bool:
        return remove_staged_paper_artifacts(
            saved_path,
            base_storage=base_storage,
            user_sub=user_sub,
            document_id=document_id,
        )

    @staticmethod
    def _duplicate_detail(existing: ViewerPDFDocument) -> dict[str, Any]:
        return {
            "error": "duplicate_file",
            "message": (
                "This file has already been uploaded on "
                f"{existing.upload_timestamp.strftime('%B %d, %Y at %I:%M %p')}"
            ),
            "existing_document_id": str(existing.id),
            "existing_filename": existing.filename,
            "uploaded_at": existing.upload_timestamp.isoformat(),
            "suggestion": (
                f'The existing document is available in Documents as "{existing.filename}". '
                "Search for that filename to load it."
            ),
        }

    @staticmethod
    def _validate_pdf_filename(filename: str | None) -> None:
        if not filename or not filename.lower().endswith(".pdf"):
            raise UploadIntakeValidationError(f"File must be a PDF. Got: {filename}")
        if not is_safe_pdf_filename(filename):
            raise UploadIntakeValidationError(
                "Invalid PDF filename: must not contain path separators or traversal segments"
            )

    @classmethod
    def _validate_saved_pdf_size(
        cls,
        saved_path: Path,
        file_size_bytes: int,
        *,
        base_storage: Path,
        user_sub: str,
        document_id: str,
    ) -> None:
        if file_size_bytes <= MAX_PDF_FILE_SIZE_BYTES:
            return

        cls._cleanup_saved_file_artifacts(
            saved_path,
            base_storage=base_storage,
            user_sub=user_sub,
            document_id=document_id,
        )
        raise UploadIntakeValidationError(pdf_file_size_limit_message(file_size_bytes))

    @classmethod
    def _validate_pdf_page_count(
        cls,
        saved_path: Path,
        *,
        page_count: int,
        max_page_count: int,
        base_storage: Path,
        user_sub: str,
        document_id: str,
    ) -> None:
        if 1 <= page_count <= max_page_count:
            return

        cls._cleanup_saved_file_artifacts(
            saved_path,
            base_storage=base_storage,
            user_sub=user_sub,
            document_id=document_id,
        )
        message = (
            f"PDF page count ({page_count}) exceeds the configured maximum "
            f"({max_page_count})."
        )
        raise UploadIntakeValidationError(
            message,
            client_detail={
                "error": "pdf_page_count_exceeded",
                "message": message,
                "actual_page_count": page_count,
                "max_page_count": max_page_count,
            },
        )

    @staticmethod
    def _extract_integrity_constraint_name(error: IntegrityError) -> str | None:
        diag = getattr(getattr(error, "orig", None), "diag", None)
        constraint_name = getattr(diag, "constraint_name", None)
        if isinstance(constraint_name, str) and constraint_name.strip():
            return constraint_name

        error_text = " ".join(
            str(part)
            for part in (error, getattr(error, "orig", None))
            if part is not None
        )
        for known_name in _PDF_DOCUMENT_DUPLICATE_CONSTRAINTS:
            if known_name in error_text:
                return known_name
        return None

    @staticmethod
    def _is_duplicate_integrity_error(
        error: IntegrityError,
        constraint_name: str | None,
    ) -> bool:
        if constraint_name in _PDF_DOCUMENT_DUPLICATE_CONSTRAINTS:
            return True

        error_text = " ".join(
            str(part).lower()
            for part in (error, getattr(error, "orig", None))
            if part is not None
        )
        return "duplicate key" in error_text or "unique constraint" in error_text


def _provider_decision_error_fields(
    status: ChecksumImportDecisionStatus,
    *,
    provider: str,
) -> tuple[int, str, str, str]:
    status_code, error, message, suggestion = _CHECKSUM_DECISION_ERROR_FIELDS[status]
    if "{provider_label}" not in message and "{provider_label}" not in suggestion:
        return status_code, error, message, suggestion

    provider_label = _provider_display_label(provider)
    return (
        status_code,
        error,
        message.replace("{provider_label}", provider_label),
        suggestion.replace("{provider_label}", provider_label),
    )


def _provider_display_label(provider: str) -> str:
    metadata = get_document_source_provider_metadata(provider)
    display_label = metadata.get("display_label") if metadata is not None else None
    if not isinstance(display_label, str) or not display_label.strip():
        raise DocumentSourceConfigError(
            f"Document-source provider '{provider}' has no presentation display label"
        )
    return display_label.strip()


def _provider_reference_from_provenance(source_provenance: dict[str, Any]) -> str:
    reference = (
        source_provenance.get("reference_curie")
        or source_provenance.get("reference_id")
        or ""
    )
    normalized = str(reference).strip()
    if not normalized:
        raise UploadIntakeProviderDecisionError(
            status_code=503,
            detail={
                "error": "document_source_reference_unavailable",
                "message": "Document-source conversion could not determine a reference to poll.",
                "suggestion": "Try again later or contact support if this persists.",
            },
        )
    return normalized
