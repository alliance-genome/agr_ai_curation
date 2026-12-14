"""Batch curation handoff helpers for on-the-fly opt-in and post-batch preparation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from contextlib import contextmanager
import logging
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.lib.curation_workspace.bootstrap_service import (
    _is_empty_prep_group_error,
    run_flow_curation_handoff,
)
from src.lib.curation_workspace.curation_prep_constants import CURATION_PREP_AGENT_ID
from src.lib.curation_workspace.curation_prep_service import materialize_curation_sources
from src.lib.curation_workspace.extraction_results import list_extraction_results
from src.lib.curation_workspace.models import CurationReviewSession as ReviewSessionModel
from src.lib.curation_workspace.removed_file_gate import ResultQuotesRemovedFile
from src.lib.curation_workspace.session_ownership import load_session_adapter_keys_for_system
from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
from src.models.sql.batch import BatchDocument, BatchDocumentStatus
from src.models.sql.database import SessionLocal
from src.schemas.batch import (
    BatchCurationSessionsResponse,
    BatchDocumentCurationSessionResult,
)
from src.schemas.curation_workspace import CurationExtractionResultRecord

logger = logging.getLogger(__name__)

NO_EXTRACTED_RECORDS_REASON = "No extracted records available for Review & Curate"
MISSING_REVIEW_SESSION_REASON = "Previously prepared Review & Curate sessions are no longer available."
REMOVED_FILE_REASON = (
    "This paper's extracted records reference a file that was removed "
    "after extraction. Re-run the paper before sending it to Review & Curate."
)
HANDOFF_FAILED_REASON = "Could not prepare a Review & Curate session for this paper."


def _set_curation_handoff_detail(
    batch_doc: BatchDocument,
    outcome: dict[str, Any] | None,
) -> None:
    """Update or clear ``review_details['curation_handoff']`` on a BatchDocument."""
    raw = getattr(batch_doc, "review_details", None)
    details = dict(raw) if isinstance(raw, dict) else {}
    if outcome is None:
        details.pop("curation_handoff", None)
    else:
        details["curation_handoff"] = outcome
    batch_doc.review_details = details or None


def _persist_document_handoff_outcome(
    paper_db: Session,
    *,
    batch_id: UUID,
    batch_doc_id: UUID,
    outcome: dict[str, Any],
    allow_existing_session_ids: bool = False,
) -> None:
    """Persist a terminal skip/failure handoff notice so reloads/reopens retain it."""
    try:
        doc = paper_db.scalars(
            select(BatchDocument)
            .where(
                BatchDocument.id == batch_doc_id,
                BatchDocument.batch_id == batch_id,
            )
            .with_for_update()
        ).first()
        if doc is None or (
            not allow_existing_session_ids
            and _normalized_session_ids(getattr(doc, "review_session_ids", None))
        ):
            paper_db.rollback()
            return
        _set_curation_handoff_detail(doc, outcome)
        paper_db.commit()
    except Exception as exc:
        if paper_db.in_transaction():
            paper_db.rollback()
        logger.warning(
            "Could not persist Review & Curate handoff outcome (%s): batch_id=%s, batch_doc_id=%s",
            type(exc).__name__,
            batch_id,
            batch_doc_id,
            extra={"sentry_skip_event": True},
        )
        try:
            report_runtime_exception(
                sanitized_runtime_error(
                    f"Batch Review & Curate outcome persistence failed ({type(exc).__name__})"
                ),
                component="batch",
                operation="curation_handoff_outcome_persist_failed",
                context={"batch_id": str(batch_id)},
                include_request=False,
            )
        except Exception:
            logger.warning(
                "Failed to report batch handoff outcome persistence failure to Sentry",
                extra={"sentry_skip_event": True},
            )


@contextmanager
def _open_session(session_factory: Callable[[], Session]):
    db = session_factory()
    try:
        yield db
    finally:
        close = getattr(db, "close", None)
        if callable(close):
            close()


def _normalized_session_ids(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return list(
        dict.fromkeys(
            normalized
            for item in raw
            if isinstance(item, str) and (normalized := item.strip())
        )
    )


def _eligible_extraction_results(
    records: Sequence[CurationExtractionResultRecord],
) -> list[CurationExtractionResultRecord]:
    """Filter persisted extraction results to adapter-scoped records with candidates."""
    eligible: list[CurationExtractionResultRecord] = []
    for record in records:
        if not (isinstance(record.adapter_key, str) and record.adapter_key.strip()):
            continue
        if int(record.candidate_count or 0) <= 0:
            continue
        eligible.append(record)
    return eligible


def _load_existing_batch_document_session_ids(
    db: Session,
    *,
    document_id: UUID,
    flow_run_id: str,
    runner_user_id: str,
) -> set[str]:
    rows = db.scalars(
        select(ReviewSessionModel.id).where(
            ReviewSessionModel.document_id == document_id,
            ReviewSessionModel.flow_run_id == flow_run_id,
            ReviewSessionModel.created_by_id == runner_user_id,
        )
    ).all()
    return {str(session_id) for session_id in rows}


def _session_adapter_map(db: Session, session_ids: Sequence[str]) -> dict[str, str]:
    parsed_uuids: list[UUID] = []
    for session_id in session_ids:
        try:
            parsed_uuids.append(UUID(session_id))
        except (TypeError, ValueError):
            continue
    if not parsed_uuids:
        return {}
    adapter_map = load_session_adapter_keys_for_system(db, parsed_uuids)
    return {str(uid): adapter_key for uid, adapter_key in adapter_map.items()}


def _report_handoff_failure(
    *,
    exc: Exception,
    batch_id: UUID,
    document_id: UUID,
    operation: str,
) -> None:
    safe_error = sanitized_runtime_error(
        f"Batch Review & Curate handoff failed ({type(exc).__name__})"
    )
    logger.error(
        "Batch Review & Curate handoff failed (%s): batch_id=%s, document_id=%s",
        type(exc).__name__,
        batch_id,
        document_id,
        extra={"sentry_skip_event": True},
    )
    report_runtime_exception(
        safe_error,
        component="batch",
        operation=operation,
        context={
            "batch_id": str(batch_id),
            "document_id": str(document_id),
        },
        include_request=False,
    )


def _lock_handoff_inputs(
    paper_db: Session,
    *,
    batch_id: UUID,
    batch_doc_id: UUID,
    document_id: UUID,
    flow_run_id: str,
    runner_user_id: str,
) -> BatchDocumentCurationSessionResult | tuple[BatchDocument, list[CurationExtractionResultRecord]]:
    """Resolve terminal outcomes or return the locked paper and its current sources."""
    batch_doc = paper_db.scalars(
        select(BatchDocument)
        .where(
            BatchDocument.id == batch_doc_id,
            BatchDocument.batch_id == batch_id,
            BatchDocument.document_id == document_id,
        )
        .with_for_update()
    ).first()

    if batch_doc is None:
        paper_db.rollback()
        return BatchDocumentCurationSessionResult(
            batch_document_id=batch_doc_id,
            document_id=document_id,
            status="skipped",
            reason="Batch document not found",
        )

    if batch_doc.status != BatchDocumentStatus.COMPLETED:
        status_label = batch_doc.status.value
        paper_db.rollback()
        return BatchDocumentCurationSessionResult(
            batch_document_id=batch_doc_id,
            document_id=document_id,
            status="skipped",
            reason=f"Document is {status_label}, not completed",
        )

    existing_session_ids = _normalized_session_ids(batch_doc.review_session_ids)
    if existing_session_ids:
        adapter_map = _session_adapter_map(paper_db, existing_session_ids)
        missing_session_ids = [
            sid for sid in existing_session_ids if sid not in adapter_map
        ]
        if missing_session_ids:
            paper_db.rollback()
            _persist_document_handoff_outcome(
                paper_db,
                batch_id=batch_id,
                batch_doc_id=batch_doc_id,
                outcome={
                    "status": "failed",
                    "reason": MISSING_REVIEW_SESSION_REASON,
                    "error_code": "missing_review_session",
                },
                allow_existing_session_ids=True,
            )
            return BatchDocumentCurationSessionResult(
                batch_document_id=batch_doc_id,
                document_id=document_id,
                status="failed",
                reason=MISSING_REVIEW_SESSION_REASON,
                error_code="missing_review_session",
            )
        existing_details = getattr(batch_doc, "review_details", None)
        if isinstance(existing_details, dict) and "curation_handoff" in existing_details:
            _set_curation_handoff_detail(batch_doc, None)
            paper_db.commit()
        else:
            paper_db.rollback()
        return BatchDocumentCurationSessionResult(
            batch_document_id=batch_doc_id,
            document_id=document_id,
            status="reused",
            review_session_ids=existing_session_ids,
            adapter_keys=[adapter_map[sid] for sid in existing_session_ids],
        )

    records = list_extraction_results(
        db=paper_db,
        document_id=str(batch_doc.document_id),
        flow_run_id=flow_run_id,
        user_id=runner_user_id,
        exclude_agent_keys=(CURATION_PREP_AGENT_ID,),
    )
    eligible = _eligible_extraction_results(records)
    if not eligible:
        paper_db.rollback()
        _persist_document_handoff_outcome(
            paper_db,
            batch_id=batch_id,
            batch_doc_id=batch_doc_id,
            outcome={
                "status": "skipped",
                "reason": NO_EXTRACTED_RECORDS_REASON,
            },
        )
        return BatchDocumentCurationSessionResult(
            batch_document_id=batch_doc_id,
            document_id=document_id,
            status="skipped",
            reason=NO_EXTRACTED_RECORDS_REASON,
        )
    return batch_doc, eligible


def _prepare_single_batch_document_sync(
    *,
    batch_id: UUID,
    batch_doc_id: UUID,
    document_id: UUID,
    flow_run_id: str,
    runner_user_id: str,
    active_groups: tuple[str, ...],
    flow_name: str | None,
    single_document_request: bool,
    session_factory: Callable[[], Session],
    operation: str = "prepare_curation_sessions",
) -> BatchDocumentCurationSessionResult:
    """Commit independent sources, then publish all sessions for one paper atomically."""
    with _open_session(session_factory) as paper_db:
        try:
            def lock_inputs():
                return _lock_handoff_inputs(
                    paper_db,
                    batch_id=batch_id,
                    batch_doc_id=batch_doc_id,
                    document_id=document_id,
                    flow_run_id=flow_run_id,
                    runner_user_id=runner_user_id,
                )

            initial = lock_inputs()
            if isinstance(initial, BatchDocumentCurationSessionResult):
                return initial
            _, sources = initial
            # Only detached schema values cross this boundary. Release both the
            # lock and the connection before taking independent source commits.
            paper_db.rollback()
            committed_sources = materialize_curation_sources(sources)

            current = lock_inputs()
            if isinstance(current, BatchDocumentCurationSessionResult):
                return current
            batch_doc, eligible = current
            if eligible != sources:
                raise ValueError("Batch extraction results changed during curation handoff.")

            preexisting_session_ids = _load_existing_batch_document_session_ids(
                paper_db,
                document_id=batch_doc.document_id,
                flow_run_id=flow_run_id,
                runner_user_id=runner_user_id,
            )
            doc_uuid = batch_doc.document_id
            origin_session_id = (
                eligible[0].origin_session_id
                or f"batch-{flow_run_id}-doc-{str(doc_uuid)[:8]}"
            )

            handoff_result = asyncio.run(
                run_flow_curation_handoff(
                    extraction_results=eligible,
                    committed_sources=committed_sources,
                    document_id=str(doc_uuid),
                    runner_user_id=runner_user_id,
                    active_groups=active_groups,
                    flow_run_id=flow_run_id,
                    origin_session_id=origin_session_id,
                    conversation_summary=f"Batch '{flow_name or flow_run_id}' curation handoff",
                    curation_layout=None,
                    db=paper_db,
                    manage_transaction=False,
                )
            )

            final_session_ids = _normalized_session_ids(handoff_result.review_session_ids)
            if not final_session_ids:
                paper_db.rollback()
                _persist_document_handoff_outcome(
                    paper_db,
                    batch_id=batch_id,
                    batch_doc_id=batch_doc_id,
                    outcome={
                        "status": "skipped",
                        "reason": NO_EXTRACTED_RECORDS_REASON,
                    },
                )
                return BatchDocumentCurationSessionResult(
                    batch_document_id=batch_doc_id,
                    document_id=doc_uuid,
                    status="skipped",
                    reason=NO_EXTRACTED_RECORDS_REASON,
                )

            batch_doc.review_session_ids = list(final_session_ids)
            _set_curation_handoff_detail(batch_doc, None)
            adapter_map = _session_adapter_map(paper_db, final_session_ids)
            adapter_keys = [
                adapter_map[sid] for sid in final_session_ids if sid in adapter_map
            ] or list(handoff_result.adapter_keys)
            paper_db.commit()

            was_reused = all(
                sid in preexisting_session_ids for sid in final_session_ids
            )
            return BatchDocumentCurationSessionResult(
                batch_document_id=batch_doc_id,
                document_id=doc_uuid,
                status="reused" if was_reused else "created",
                review_session_ids=final_session_ids,
                adapter_keys=adapter_keys,
            )
        except ResultQuotesRemovedFile as refused:
            if paper_db.in_transaction():
                paper_db.rollback()
            _persist_document_handoff_outcome(
                paper_db,
                batch_id=batch_id,
                batch_doc_id=batch_doc_id,
                outcome={
                    "status": "failed",
                    "reason": REMOVED_FILE_REASON,
                    "error_code": refused.code,
                },
            )
            if single_document_request:
                raise
            return BatchDocumentCurationSessionResult(
                batch_document_id=batch_doc_id,
                document_id=document_id,
                status="failed",
                reason=REMOVED_FILE_REASON,
                error_code=refused.code,
            )
        except ValueError as exc:
            if paper_db.in_transaction():
                paper_db.rollback()
            if _is_empty_prep_group_error(exc):
                _persist_document_handoff_outcome(
                    paper_db,
                    batch_id=batch_id,
                    batch_doc_id=batch_doc_id,
                    outcome={
                        "status": "skipped",
                        "reason": NO_EXTRACTED_RECORDS_REASON,
                    },
                )
                return BatchDocumentCurationSessionResult(
                    batch_document_id=batch_doc_id,
                    document_id=document_id,
                    status="skipped",
                    reason=NO_EXTRACTED_RECORDS_REASON,
                )
            _report_handoff_failure(
                exc=exc,
                batch_id=batch_id,
                document_id=document_id,
                operation=operation,
            )
            _persist_document_handoff_outcome(
                paper_db,
                batch_id=batch_id,
                batch_doc_id=batch_doc_id,
                outcome={
                    "status": "failed",
                    "reason": HANDOFF_FAILED_REASON,
                    "error_code": "handoff_validation_failed",
                },
            )
            return BatchDocumentCurationSessionResult(
                batch_document_id=batch_doc_id,
                document_id=document_id,
                status="failed",
                reason=HANDOFF_FAILED_REASON,
                error_code="handoff_validation_failed",
            )
        except Exception as exc:
            if paper_db.in_transaction():
                paper_db.rollback()
            _report_handoff_failure(
                exc=exc,
                batch_id=batch_id,
                document_id=document_id,
                operation=operation,
            )
            _persist_document_handoff_outcome(
                paper_db,
                batch_id=batch_id,
                batch_doc_id=batch_doc_id,
                outcome={
                    "status": "failed",
                    "reason": HANDOFF_FAILED_REASON,
                    "error_code": "handoff_failed",
                },
            )
            return BatchDocumentCurationSessionResult(
                batch_document_id=batch_doc_id,
                document_id=document_id,
                status="failed",
                reason=HANDOFF_FAILED_REASON,
                error_code="handoff_failed",
            )


def _aggregate_response(
    *,
    batch_id: UUID,
    flow_run_id: str,
    results: list[BatchDocumentCurationSessionResult],
) -> BatchCurationSessionsResponse:
    prepared_session_ids: list[str] = []
    created_count = 0
    reused_count = 0
    skipped_count = 0
    failed_count = 0

    for item in results:
        if item.status == "created":
            created_count += 1
            prepared_session_ids.extend(item.review_session_ids)
        elif item.status == "reused":
            reused_count += 1
            prepared_session_ids.extend(item.review_session_ids)
        elif item.status == "skipped":
            skipped_count += 1
        elif item.status == "failed":
            failed_count += 1

    return BatchCurationSessionsResponse(
        batch_id=batch_id,
        flow_run_id=flow_run_id,
        prepared_session_ids=list(dict.fromkeys(prepared_session_ids)),
        created_count=created_count,
        reused_count=reused_count,
        skipped_count=skipped_count,
        failed_count=failed_count,
        documents=results,
    )


def prepare_batch_curation_sessions_sync(
    *,
    batch_id: UUID,
    target_documents: Sequence[tuple[UUID, UUID]],
    runner_user_id: str,
    active_groups: tuple[str, ...],
    flow_name: str | None,
    single_document_request: bool,
    session_factory: Callable[[], Session] = SessionLocal,
    operation: str = "prepare_curation_sessions",
) -> BatchCurationSessionsResponse:
    """Synchronous entry point for batch worker threads with no running event loop."""
    flow_run_id = str(batch_id)
    results = [
        _prepare_single_batch_document_sync(
            batch_id=batch_id,
            batch_doc_id=batch_doc_id,
            document_id=document_id,
            flow_run_id=flow_run_id,
            runner_user_id=runner_user_id,
            active_groups=active_groups,
            flow_name=flow_name,
            single_document_request=single_document_request,
            session_factory=session_factory,
            operation=operation,
        )
        for batch_doc_id, document_id in target_documents
    ]
    return _aggregate_response(
        batch_id=batch_id,
        flow_run_id=flow_run_id,
        results=results,
    )


async def prepare_batch_curation_sessions(
    *,
    batch_id: UUID,
    target_documents: Sequence[tuple[UUID, UUID]],
    runner_user_id: str,
    active_groups: tuple[str, ...],
    flow_name: str | None,
    single_document_request: bool,
    session_factory: Callable[[], Session] = SessionLocal,
    operation: str = "prepare_curation_sessions",
) -> BatchCurationSessionsResponse:
    """Idempotently prepare Review & Curate sessions for completed batch papers.

    Each document publishes in its own isolated database transaction inside a
    worker thread so synchronous DB/lock work never blocks the FastAPI event loop
    and one document failure never rolls back another document's sessions.
    """
    flow_run_id = str(batch_id)
    results: list[BatchDocumentCurationSessionResult] = []
    for batch_doc_id, document_id in target_documents:
        item = await asyncio.to_thread(
            _prepare_single_batch_document_sync,
            batch_id=batch_id,
            batch_doc_id=batch_doc_id,
            document_id=document_id,
            flow_run_id=flow_run_id,
            runner_user_id=runner_user_id,
            active_groups=active_groups,
            flow_name=flow_name,
            single_document_request=single_document_request,
            session_factory=session_factory,
            operation=operation,
        )
        results.append(item)

    return _aggregate_response(
        batch_id=batch_id,
        flow_run_id=flow_run_id,
        results=results,
    )
