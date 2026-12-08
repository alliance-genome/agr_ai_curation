"""Find, link and read a document's reference in its literature source.

A document's reference comes from one of two places. An import (or MD5
auto-match) records where the file came from in the ``source_provider_*``
columns. A curator link says which paper an uploaded file is, and is kept apart
so the file still reads as an upload everywhere that cares about its origin.
Linking and unlinking refuse imported or MD5-auto-matched documents, so a
document never has both.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Any, Literal, Mapping
from uuid import UUID

from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.lib.curation_workspace.models import (
    CurationActionLogEntry as SessionActionLogModel,
    CurationReviewSession as ReviewSessionModel,
)
from src.lib.curation_workspace.session_common import (
    _normalize_uuid,
    actor_user_id as actor_subject_from_claims,
    build_actor_claims_payload,
)
from src.lib.curation_workspace.session_ownership import owned_by
from src.lib.document_sources.access import build_document_source_request_context
from src.lib.document_sources.identifier_import import normalize_source_identifier
from src.lib.document_sources.models import (
    DocumentSourceAccessDenied,
    DocumentSourceError,
    DocumentSourceLoginExpired,
    DocumentSourceReferenceNotFound,
    ProviderBearerKind,
)
from src.lib.document_sources.provenance import sanitize_external_ids
from src.lib.document_sources.registry import get_configured_document_source_provider
from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
from src.lib.packages.document_source_provider_models import DevelopmentReaderUnavailable
from src.models.sql.pdf_document import (
    DOCUMENT_REFERENCE_AUDIT_ACTION_LINKED,
    DOCUMENT_REFERENCE_AUDIT_ACTION_UNLINKED,
    DocumentReferenceAuditLog,
    DocumentReferenceLink,
    FILE_ROLE_SUPPLEMENT,
    FILE_STATUS_FAILED,
    FILE_STATUS_REMOVED,
    PDFDocument,
)
from src.models.sql.user import User
from src.schemas.curation_workspace import (
    CurationActionType,
    CurationActorType,
    CurationDocumentReferenceResult,
    CurationDocumentReferenceSource,
    CurationDocumentReferenceStatus,
)
from src.services.document_access import require_owned_document

logger = logging.getLogger(__name__)

_NOT_FOUND_MESSAGE = (
    "We could not find this paper in the literature source. "
    "Check the identifier. If it is right, the paper may need to be added there first."
)
_TOKEN_UNAVAILABLE_MESSAGE = (
    "Your sign-in could not be used to reach the literature source. "
    "Sign in again and retry."
)
_SOURCE_UNAVAILABLE_MESSAGE = "The literature source is unavailable. Try again later."
_ACCESS_DENIED_MESSAGE = "You do not have access to this paper in the literature source."
_IMPORTED_DETAIL = "This paper came from the literature source, so its reference cannot be changed."
_ALREADY_LINKED_DETAIL = "This paper is already linked. Unlink it before linking another paper."
_NOT_LINKED_DETAIL = "This paper has no link to remove."


@dataclass(frozen=True)
class EffectiveDocumentReference:
    curie: str
    source: CurationDocumentReferenceSource


def effective_document_reference(document: Any) -> EffectiveDocumentReference | None:
    """Return the document's reference and where it came from, if it has one."""

    if document.source_provider_reference_curie:
        return EffectiveDocumentReference(
            curie=document.source_provider_reference_curie,
            source=CurationDocumentReferenceSource.IMPORTED,
        )
    link = getattr(document, "reference_link", None)
    if link is not None:
        return EffectiveDocumentReference(
            curie=link.reference_curie,
            source=CurationDocumentReferenceSource.CURATOR_LINK,
        )
    return None


def provider_supplement_count(document: Any) -> int:
    """Count live supplements backed by provider-converted artifacts on a document.

    Locally converted curator uploads saved to the provider only carry
    ``source_provider_source_file_id`` and are not counted as supplements pulled
    from the provider.
    """

    files = getattr(document, "files", None) or ()
    return sum(
        1
        for file_row in files
        if getattr(file_row, "role", None) == FILE_ROLE_SUPPLEMENT
        and getattr(file_row, "status", None) not in (FILE_STATUS_REMOVED, FILE_STATUS_FAILED)
        and bool(getattr(file_row, "source_provider_converted_artifact_id", None))
    )


def build_document_reference_link_summary(document: Any) -> dict[str, Any] | None:
    """Serialize a document's curator-managed reference link for Documents API responses."""

    link = getattr(document, "reference_link", None)
    if link is None:
        return None
    linked_at = link.linked_at
    return {
        "provider": link.provider,
        "reference_curie": link.reference_curie,
        "reference_source": CurationDocumentReferenceSource.CURATOR_LINK.value,
        "reference_title": getattr(link, "reference_title", None),
        "external_ids": sanitize_external_ids(getattr(link, "external_ids", None)),
        "linked_at": (
            linked_at.isoformat() if isinstance(linked_at, datetime) else linked_at
        ),
        "provider_supplement_count": provider_supplement_count(document),
    }


def _has_imported_reference(document: PDFDocument) -> bool:
    if document.source_provider_reference_id or document.source_provider_reference_curie:
        return True
    main_file = getattr(document, "main_file_or_none", None)
    return bool(main_file is not None and getattr(main_file, "source_md5", None))


def _session_or_404(db: Session, session_id: str | UUID, owner_sub: str | None) -> ReviewSessionModel:
    session = db.scalars(
        select(ReviewSessionModel)
        .where(ReviewSessionModel.id == _normalize_uuid(session_id, field_name="session_id"))
        .where(owned_by(owner_sub))
    ).first()
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Curation review session {session_id} not found",
        )
    return session


def _refuse_link(document: PDFDocument) -> None:
    if _has_imported_reference(document):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_IMPORTED_DETAIL)
    if document.reference_link is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_ALREADY_LINKED_DETAIL)


def _require_actor_db_user_id(
    db: Session,
    *,
    actor_db_user_id: int | None,
    actor_sub: str | None,
) -> int:
    resolved = _resolve_actor_db_user_id(
        db,
        actor_db_user_id=actor_db_user_id,
        actor_sub=actor_sub,
    )
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access this document",
        )
    return resolved


def require_owned_document_can_be_linked(
    db: Session,
    document_id: str | UUID,
    *,
    owner_user_id: int,
) -> None:
    """Refuse before a lookup when an owned document cannot take a curator link."""

    document_uuid = _normalize_uuid(document_id, field_name="document_id")
    document = require_owned_document(
        db,
        document_uuid,
        owner_user_id,
        include_reference_link=True,
    )
    _refuse_link(document)


def require_document_can_be_linked(
    db: Session,
    session_id: str | UUID,
    *,
    owner_sub: str | None,
    owner_user_id: int | None = None,
) -> None:
    """Refuse before a lookup when the session's owned document cannot take a link."""

    session = _session_or_404(db, session_id, owner_sub)
    resolved_owner_id = _require_actor_db_user_id(
        db,
        actor_db_user_id=owner_user_id,
        actor_sub=owner_sub,
    )
    require_owned_document_can_be_linked(
        db,
        session.document_id,
        owner_user_id=resolved_owner_id,
    )


def _report_reference_failure(
    message: str,
    *,
    operation: str,
    exception_type: str,
    level: Literal["error", "warning"] = "error",
    tags: Mapping[str, str] | None = None,
) -> None:
    logger.warning(message, extra={"sentry_skip_event": True})
    try:
        report_runtime_exception(
            sanitized_runtime_error(message),
            component="document_reference",
            operation=operation,
            level=level,
            tags=tags,
            context={"exception_type": exception_type},
            include_request=False,
        )
    except Exception:
        # Capture is best effort. The lookup still owes the curator its result.
        pass


async def find_document_reference(
    identifier: str,
    *,
    request: Request | None,
    user_claims: Mapping[str, Any],
) -> CurationDocumentReferenceResult:
    """Look up one identifier in the configured source. Saves nothing."""

    try:
        context = await build_document_source_request_context(
            request=request,
            user_claims=user_claims,
        )
    except DevelopmentReaderUnavailable as exc:
        _report_reference_failure(
            "Development document-source reader unavailable for reference lookup",
            operation="development_reader_authentication_failed",
            exception_type=type(exc).__name__,
            tags={"failure_category": "development_reader_unavailable"},
        )
        return _failure(
            CurationDocumentReferenceStatus.TOKEN_UNAVAILABLE,
            _TOKEN_UNAVAILABLE_MESSAGE,
        )
    token = (context.curator_token or "").strip()
    provider = None
    try:
        provider = get_configured_document_source_provider()
        normalized = normalize_source_identifier(identifier, provider=provider)
        if not normalized.is_valid or normalized.normalized is None:
            return _failure(
                CurationDocumentReferenceStatus.INVALID_IDENTIFIER,
                normalized.error or "This does not look like a valid identifier.",
            )
        if not token:
            return _failure(
                CurationDocumentReferenceStatus.TOKEN_UNAVAILABLE,
                _TOKEN_UNAVAILABLE_MESSAGE,
            )
        reference = await provider.resolve_reference(
            normalized.normalized,
            request_bearer_token=token,
        )
    except DocumentSourceReferenceNotFound:
        return _failure(CurationDocumentReferenceStatus.NOT_FOUND, _NOT_FOUND_MESSAGE)
    except DocumentSourceAccessDenied:
        return _failure(CurationDocumentReferenceStatus.ACCESS_DENIED, _ACCESS_DENIED_MESSAGE)
    except DocumentSourceLoginExpired as exc:
        if context.bearer_kind is ProviderBearerKind.CURATOR:
            return _failure(CurationDocumentReferenceStatus.TOKEN_UNAVAILABLE, _TOKEN_UNAVAILABLE_MESSAGE)
        _report_reference_failure(
            "Document-source reference lookup service bearer was rejected",
            operation="reference_lookup_service_bearer_rejected",
            exception_type=type(exc).__name__,
        )
        return _failure(CurationDocumentReferenceStatus.SOURCE_UNAVAILABLE, _SOURCE_UNAVAILABLE_MESSAGE)
    except DocumentSourceError as exc:
        _report_reference_failure(
            "Document-source reference lookup failed",
            operation="find_document_reference",
            exception_type=type(exc).__name__,
        )
        return _failure(
            CurationDocumentReferenceStatus.SOURCE_UNAVAILABLE,
            _SOURCE_UNAVAILABLE_MESSAGE,
        )
    finally:
        if provider is not None:
            try:
                await provider.aclose()
            except Exception as cleanup_err:
                _report_reference_failure(
                    "Document-source provider cleanup failed",
                    operation="provider_cleanup_failed",
                    exception_type=type(cleanup_err).__name__,
                    level="warning",
                )

    # A provider can know an identifier from elsewhere (such as PubMed) without
    # holding the paper. Only a reference id means the source has it.
    if not reference.reference_curie:
        return _failure(CurationDocumentReferenceStatus.NOT_FOUND, _NOT_FOUND_MESSAGE)
    return CurationDocumentReferenceResult(
        status=CurationDocumentReferenceStatus.FOUND,
        message="Check that this is the same paper before linking it.",
        reference_curie=reference.reference_curie,
        reference_title=reference.title,
        provider=reference.provider,
        external_ids=sanitize_external_ids(reference.external_ids),
    )


def _failure(
    result_status: CurationDocumentReferenceStatus,
    message: str,
) -> CurationDocumentReferenceResult:
    return CurationDocumentReferenceResult(status=result_status, message=message)


def _resolve_actor_db_user_id(
    db: Session,
    *,
    actor_db_user_id: int | None,
    actor_sub: str | None,
) -> int | None:
    if actor_db_user_id is not None:
        return actor_db_user_id
    if not actor_sub:
        return None
    return db.scalar(select(User.id).where(User.auth_sub == actor_sub))


def _record_audit_and_fan_out_sessions(
    db: Session,
    *,
    document_id: UUID,
    audit_action: str,
    session_action_type: CurationActionType,
    provider: str,
    reference_curie: str,
    external_ids: dict[str, str | list[str]] | None,
    occurred_at: datetime,
    actor_claims: dict[str, Any],
    actor_db_user_id: int | None,
    message: str,
    metadata: dict[str, Any],
) -> None:
    actor_sub = actor_subject_from_claims(actor_claims)
    resolved_actor_id = _resolve_actor_db_user_id(
        db,
        actor_db_user_id=actor_db_user_id,
        actor_sub=actor_sub,
    )
    db.add(
        DocumentReferenceAuditLog(
            document_id=document_id,
            action=audit_action,
            provider=provider,
            reference_curie=reference_curie,
            external_ids=external_ids,
            actor_user_id=resolved_actor_id,
            created_at=occurred_at,
        )
    )

    owned_sessions = list(
        db.scalars(
            select(ReviewSessionModel)
            .where(ReviewSessionModel.document_id == document_id)
            .where(owned_by(actor_sub))
            .order_by(ReviewSessionModel.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    actor_payload = build_actor_claims_payload(actor_claims)
    for review_session in owned_sessions:
        review_session.session_version += 1
        review_session.updated_at = occurred_at
        review_session.last_worked_at = occurred_at
        db.add(review_session)
        db.add(
            SessionActionLogModel(
                session_id=review_session.id,
                action_type=session_action_type,
                actor_type=CurationActorType.USER,
                actor=dict(actor_payload),
                occurred_at=occurred_at,
                message=message,
                action_metadata=dict(metadata),
            )
        )
    db.flush()


def _link_locked_document(
    db: Session,
    *,
    document: PDFDocument,
    found: CurationDocumentReferenceResult,
    actor_claims: dict[str, Any],
    actor_db_user_id: int | None,
) -> CurationDocumentReferenceResult:
    _refuse_link(document)
    now = datetime.now(timezone.utc)
    external_ids = sanitize_external_ids(found.external_ids)
    actor_sub = actor_subject_from_claims(actor_claims)
    resolved_actor_id = _resolve_actor_db_user_id(
        db,
        actor_db_user_id=actor_db_user_id,
        actor_sub=actor_sub,
    )
    document.reference_link = DocumentReferenceLink(
        provider=found.provider,
        reference_curie=found.reference_curie,
        reference_title=found.reference_title,
        external_ids=external_ids,
        linked_by_user_id=resolved_actor_id,
        linked_at=now,
    )
    db.add(document)
    metadata: dict[str, Any] = {
        "reference_curie": found.reference_curie,
        "reference_title": found.reference_title,
        "provider": found.provider,
    }
    if external_ids:
        metadata["external_ids"] = external_ids
    _record_audit_and_fan_out_sessions(
        db,
        document_id=document.id,
        audit_action=DOCUMENT_REFERENCE_AUDIT_ACTION_LINKED,
        session_action_type=CurationActionType.DOCUMENT_REFERENCE_LINKED,
        provider=found.provider,
        reference_curie=found.reference_curie,
        external_ids=external_ids,
        occurred_at=now,
        actor_claims=actor_claims,
        actor_db_user_id=resolved_actor_id,
        message=f"Linked this paper to {found.reference_curie}",
        metadata=metadata,
    )
    return found.model_copy(
        update={
            "status": CurationDocumentReferenceStatus.LINKED,
            "message": f"Linked this paper to {found.reference_curie}.",
            "external_ids": external_ids,
        }
    )


def _unlink_locked_document(
    db: Session,
    *,
    document: PDFDocument,
    actor_claims: dict[str, Any],
    actor_db_user_id: int | None,
) -> CurationDocumentReferenceResult:
    if _has_imported_reference(document):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_IMPORTED_DETAIL)
    link = document.reference_link
    if link is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_NOT_LINKED_DETAIL)
    removed_curie = link.reference_curie
    removed_provider = link.provider
    removed_external_ids = sanitize_external_ids(link.external_ids)
    now = datetime.now(timezone.utc)
    document.reference_link = None
    db.add(document)
    metadata: dict[str, Any] = {
        "reference_curie": removed_curie,
        "provider": removed_provider,
    }
    if removed_external_ids:
        metadata["external_ids"] = removed_external_ids
    _record_audit_and_fan_out_sessions(
        db,
        document_id=document.id,
        audit_action=DOCUMENT_REFERENCE_AUDIT_ACTION_UNLINKED,
        session_action_type=CurationActionType.DOCUMENT_REFERENCE_UNLINKED,
        provider=removed_provider,
        reference_curie=removed_curie,
        external_ids=removed_external_ids,
        occurred_at=now,
        actor_claims=actor_claims,
        actor_db_user_id=actor_db_user_id,
        message=f"Removed this paper's link to {removed_curie}",
        metadata=metadata,
    )
    return CurationDocumentReferenceResult(
        status=CurationDocumentReferenceStatus.UNLINKED,
        message=f"Removed this paper's link to {removed_curie}.",
    )


def link_owned_document_reference(
    db: Session,
    document_id: str | UUID,
    found: CurationDocumentReferenceResult,
    *,
    owner_user_id: int,
    actor_claims: dict[str, Any],
) -> CurationDocumentReferenceResult:
    """Save a resolved reference for an owned document under row lock, without committing ``db``."""

    document_uuid = _normalize_uuid(document_id, field_name="document_id")
    document = require_owned_document(
        db,
        document_uuid,
        owner_user_id,
        for_update=True,
        include_reference_link=True,
    )
    return _link_locked_document(
        db,
        document=document,
        found=found,
        actor_claims=actor_claims,
        actor_db_user_id=owner_user_id,
    )


def unlink_owned_document_reference(
    db: Session,
    document_id: str | UUID,
    *,
    owner_user_id: int,
    actor_claims: dict[str, Any],
) -> CurationDocumentReferenceResult:
    """Remove a curator link from an owned document under row lock, without committing ``db``."""

    document_uuid = _normalize_uuid(document_id, field_name="document_id")
    document = require_owned_document(
        db,
        document_uuid,
        owner_user_id,
        for_update=True,
        include_reference_link=True,
    )
    return _unlink_locked_document(
        db,
        document=document,
        actor_claims=actor_claims,
        actor_db_user_id=owner_user_id,
    )


def link_document_reference(
    db: Session,
    session_id: str | UUID,
    found: CurationDocumentReferenceResult,
    *,
    actor_claims: dict[str, Any],
    actor_user_id: int | None = None,
) -> CurationDocumentReferenceResult:
    """Save a reference the server just resolved for a session's owned document, without committing ``db``."""

    actor_sub = actor_subject_from_claims(actor_claims)
    session = _session_or_404(db, session_id, actor_sub)
    resolved_owner_id = _require_actor_db_user_id(
        db,
        actor_db_user_id=actor_user_id,
        actor_sub=actor_sub,
    )
    return link_owned_document_reference(
        db,
        session.document_id,
        found,
        owner_user_id=resolved_owner_id,
        actor_claims=actor_claims,
    )


def unlink_document_reference(
    db: Session,
    session_id: str | UUID,
    *,
    actor_claims: dict[str, Any],
    actor_user_id: int | None = None,
) -> CurationDocumentReferenceResult:
    """Remove a curator link from a session's owned document, without committing ``db``."""

    actor_sub = actor_subject_from_claims(actor_claims)
    session = _session_or_404(db, session_id, actor_sub)
    resolved_owner_id = _require_actor_db_user_id(
        db,
        actor_db_user_id=actor_user_id,
        actor_sub=actor_sub,
    )
    return unlink_owned_document_reference(
        db,
        session.document_id,
        owner_user_id=resolved_owner_id,
        actor_claims=actor_claims,
    )


__all__ = [
    "EffectiveDocumentReference",
    "build_document_reference_link_summary",
    "effective_document_reference",
    "find_document_reference",
    "link_document_reference",
    "link_owned_document_reference",
    "provider_supplement_count",
    "require_document_can_be_linked",
    "require_owned_document_can_be_linked",
    "unlink_document_reference",
    "unlink_owned_document_reference",
]
