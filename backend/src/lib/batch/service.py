"""Batch processing service layer."""
from collections import defaultdict
from collections.abc import Sequence
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, List
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, selectinload

from src.models.sql.batch import Batch, BatchDocument, BatchStatus, BatchDocumentStatus
from src.models.sql.curation_flow import CurationFlow
from src.models.sql.pdf_document import (
    DOCUMENT_KIND_LIBRARY,
    FILE_STATUS_READY,
    PDFDocument,
    PDFDocumentFile,
)
from src.lib.curation_workspace.curation_prep_constants import CURATION_PREP_AGENT_ID
from src.lib.curation_workspace.models import (
    CurationExtractionResultRecord,
)
from src.lib.curation_workspace.session_ownership import load_session_adapter_keys_for_system
from src.schemas.batch import (
    BatchDocumentInput,
    BatchResponse,
    BatchDocumentResponse,
    BatchListResponse,
)
from .result_files import canonical_result_files
from .summaries import BatchFilter, list_summaries
from src.lib.openai_agents.config import get_batch_metadata_chunk_size
from .status import (
    require_batch_status_transition,
)

logger = logging.getLogger(__name__)

DEFAULT_SKIP_REASON = "No files selected"


class BatchValidationError(ValueError):
    """Invalid batch creation input (unaccessible documents, invalid/unready files, or all skipped)."""


class BatchService:
    """Service for batch processing operations."""

    def __init__(self, db: Session):
        self.db = db

    def list_batches(
        self,
        user_id: int,
        limit: int | None = None,
        cursor: str | None = None,
        status: BatchFilter | None = None,
    ) -> BatchListResponse:
        """Return bounded, column-only history summaries."""
        return list_summaries(self.db, user_id, limit, cursor, status)

    def active_totals(self, user_id: int) -> dict[str, int]:
        """Exact all-active totals, independent of displayed pages."""
        running, pending = self.db.execute(
            select(
                func.count(Batch.id),
                func.coalesce(
                    func.sum(
                        Batch.total_documents
                        - Batch.completed_documents
                        - Batch.failed_documents
                        - Batch.skipped_documents
                        - Batch.review_pending_documents
                        - Batch.review_exhausted_documents
                        - Batch.interrupted_documents
                    ),
                    0,
                ),
            ).where(
                Batch.user_id == user_id,
                Batch.status.in_([BatchStatus.PENDING, BatchStatus.RUNNING]),
            )
        ).one()
        return {"running_count": running, "pending_documents": pending}

    def get_batch(self, batch_id: UUID, user_id: int) -> Optional[Batch]:
        """Get a batch by ID, verifying ownership."""
        logger.debug("Getting batch_id=%s for user_id=%s", batch_id, user_id)
        stmt = (
            select(Batch)
            .where(Batch.id == batch_id, Batch.user_id == user_id)
            .options(selectinload(Batch.documents))
        )
        batch = self.db.scalars(stmt).first()
        if batch:
            logger.debug("Found batch_id=%s with status=%s", batch_id, batch.status)
        else:
            logger.debug("Batch not found: batch_id=%s, user_id=%s", batch_id, user_id)
        return batch

    def _validate_and_prepare_documents(
        self,
        user_id: int,
        documents: Sequence[BatchDocumentInput],
    ) -> list[tuple[UUID, list[str], dict[str, str]]]:
        """Validate document ownership, file readiness, and runnable-document invariants."""
        if not documents:
            raise BatchValidationError("At least one document is required")

        seen_doc_ids: set[UUID] = set()
        duplicate_doc_ids: list[str] = []
        for item in documents:
            if item.document_id in seen_doc_ids:
                duplicate_doc_ids.append(str(item.document_id))
            else:
                seen_doc_ids.add(item.document_id)
        if duplicate_doc_ids:
            raise BatchValidationError(
                f"Duplicate document IDs in batch request: {', '.join(sorted(set(duplicate_doc_ids)))}"
            )

        requested_doc_ids = [item.document_id for item in documents]
        found_doc_ids = set(
            self.db.scalars(
                select(PDFDocument.id).where(
                    PDFDocument.id.in_(requested_doc_ids),
                    PDFDocument.user_id == user_id,
                    PDFDocument.document_kind == DOCUMENT_KIND_LIBRARY,
                )
            ).all()
        )
        missing_doc_ids = [
            str(doc_id) for doc_id in requested_doc_ids if doc_id not in found_doc_ids
        ]
        if missing_doc_ids:
            raise BatchValidationError(
                f"Documents not found or not accessible: {', '.join(missing_doc_ids)}"
            )

        if all(not item.selected_file_ids for item in documents):
            raise BatchValidationError(
                "Cannot start batch: all documents have no files selected. "
                "Select at least one ready file on at least one document."
            )

        all_requested_file_ids = list(
            dict.fromkeys(
                file_id
                for item in documents
                for file_id in item.selected_file_ids
            )
        )
        ready_rows = self.db.execute(
            select(
                PDFDocumentFile.document_id,
                PDFDocumentFile.id,
                PDFDocumentFile.display_name,
            )
            .join(PDFDocument, PDFDocument.id == PDFDocumentFile.document_id)
            .where(
                PDFDocumentFile.document_id.in_(requested_doc_ids),
                PDFDocumentFile.id.in_(all_requested_file_ids),
                PDFDocumentFile.status == FILE_STATUS_READY,
                PDFDocument.user_id == user_id,
                PDFDocument.document_kind == DOCUMENT_KIND_LIBRARY,
            )
            .order_by(
                PDFDocumentFile.document_id.asc(),
                PDFDocumentFile.tab_order.asc(),
                PDFDocumentFile.id.asc(),
            )
        ).all()

        ready_by_doc: dict[UUID, list[tuple[UUID, str]]] = defaultdict(list)
        for row in ready_rows:
            ready_by_doc[row.document_id].append(
                (row.id, str(getattr(row, "display_name", "") or ""))
            )

        invalid_file_ids: list[str] = []
        prepared: list[tuple[UUID, list[str], dict[str, str]]] = []
        for item in documents:
            requested_for_doc = list(dict.fromkeys(item.selected_file_ids))
            if not requested_for_doc:
                prepared.append((item.document_id, [], {}))
                continue
            ordered_ready = ready_by_doc.get(item.document_id, [])
            ready_set = {file_id for file_id, _name in ordered_ready}
            missing_for_doc = [
                str(file_id)
                for file_id in requested_for_doc
                if file_id not in ready_set
            ]
            if missing_for_doc:
                invalid_file_ids.extend(missing_for_doc)
                continue
            requested_set = set(requested_for_doc)
            canonical_selected = [
                str(file_id)
                for file_id, _name in ordered_ready
                if file_id in requested_set
            ]
            selected_names = {
                str(file_id): display_name
                for file_id, display_name in ordered_ready
                if file_id in requested_set and display_name
            }
            prepared.append((item.document_id, canonical_selected, selected_names))

        if invalid_file_ids:
            raise BatchValidationError(
                "Selected files are not ready or do not belong to the requested documents: "
                f"{', '.join(sorted(set(invalid_file_ids)))}"
            )

        return prepared

    def create_batch(
        self,
        user_id: int,
        flow_id: UUID,
        documents: Sequence[BatchDocumentInput],
        active_group_ids: List[str],
        send_to_curation: bool = False,
    ) -> Batch:
        """Create a new batch with per-document file selections and SKIPPED rows.

        Args:
            user_id: Owner user ID
            flow_id: Flow to execute
            documents: Ordered per-document inputs with explicit selected_file_ids
            active_group_ids: Authenticated internal-group snapshot for delayed execution
            send_to_curation: Whether completed documents should also run curation handoff

        Returns:
            Created batch with documents

        Raises:
            BatchValidationError: If any document/file is invalid, unowned, unready,
                or if all documents have empty selected_file_ids.
        """
        prepared = self._validate_and_prepare_documents(user_id, documents)
        skipped_count = sum(1 for _doc_id, selected, _names in prepared if not selected)

        logger.info(
            "Creating batch: user_id=%s, flow_id=%s, doc_count=%d, skipped_count=%d, send_to_curation=%s",
            user_id, flow_id, len(prepared), skipped_count, bool(send_to_curation)
        )

        # Create batch record
        batch = Batch(
            user_id=user_id,
            flow_id=flow_id,
            status=BatchStatus.PENDING,
            total_documents=len(prepared),
            completed_documents=0,
            failed_documents=0,
            skipped_documents=skipped_count,
            active_group_ids=list(active_group_ids),
            send_to_curation=bool(send_to_curation),
        )
        self.db.add(batch)
        self.db.flush()  # Get batch.id for foreign key

        # Create batch document records
        for position, (doc_id, selected_file_ids, selected_file_names) in enumerate(prepared):
            is_skipped = not selected_file_ids
            batch_doc = BatchDocument(
                batch_id=batch.id,
                document_id=doc_id,
                position=position,
                status=(
                    BatchDocumentStatus.SKIPPED
                    if is_skipped
                    else BatchDocumentStatus.PENDING
                ),
                selected_file_ids=selected_file_ids,
                selected_file_names=selected_file_names,
                files_read=None,
                skip_reason=DEFAULT_SKIP_REASON if is_skipped else None,
            )
            self.db.add(batch_doc)

        self.db.commit()
        self.db.refresh(batch)

        logger.info(
            "Created batch_id=%s with %d documents (%d skipped)",
            batch.id, len(prepared), skipped_count,
        )
        return batch

    def update_batch_status(
        self,
        batch_id: UUID,
        status: BatchStatus,
        started_at: Optional[datetime] = None,
        completed_at: Optional[datetime] = None,
    ) -> None:
        """Update batch status and timestamps."""
        batch = self.db.query(Batch).filter(Batch.id == batch_id).first()
        if batch:
            require_batch_status_transition(batch.status, status)
            batch.status = status
            if started_at:
                batch.started_at = started_at
            if completed_at:
                batch.completed_at = completed_at
            self.db.commit()
            logger.debug("Updated batch_id=%s status to %s", batch_id, status)

    def recompute_batch_counters(self, batch: Batch) -> None:
        """Derive progress counters from durable terminal document rows."""
        self.db.flush()
        counts = dict(self.db.execute(select(BatchDocument.status, func.count(BatchDocument.id))
            .where(BatchDocument.batch_id == batch.id).group_by(BatchDocument.status)).all())
        batch.total_documents = sum(counts.values())
        for status, name in ((BatchDocumentStatus.COMPLETED, "completed_documents"),
                             (BatchDocumentStatus.FAILED, "failed_documents"),
                             (BatchDocumentStatus.SKIPPED, "skipped_documents"),
                             (BatchDocumentStatus.REVIEW_PENDING, "review_pending_documents"),
                             (BatchDocumentStatus.REVIEW_EXHAUSTED, "review_exhausted_documents"),
                             (BatchDocumentStatus.INTERRUPTED, "interrupted_documents")):
            setattr(batch, name, counts.get(status, 0))

    def is_batch_cancelled(self, batch_id: UUID) -> bool:
        """Check if batch has been cancelled."""
        status = self.db.scalar(select(Batch.status).where(Batch.id == batch_id))
        return status == BatchStatus.CANCELLED

    def claim_recoverable_batch(
        self,
        batch_id: UUID,
        lease_owner: UUID,
        lease_seconds: int,
    ) -> Optional[Batch]:
        """Atomically claim pending or stale running work for one worker.

        A stale ``PROCESSING`` document is failed rather than re-executed because
        its external flow side effects may already have occurred. Terminal rows
        and their artifact/review references are never modified.
        """
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=lease_seconds)
        claimed_id = self.db.execute(
            update(Batch)
            .where(
                Batch.id == batch_id,
                or_(
                    Batch.status == BatchStatus.PENDING,
                    (
                        (Batch.status == BatchStatus.RUNNING)
                        & or_(
                            Batch.lease_expires_at.is_(None),
                            Batch.lease_expires_at <= now,
                        )
                    ),
                ),
            )
            .values(
                status=BatchStatus.RUNNING,
                started_at=func.coalesce(Batch.started_at, now),
                lease_owner=lease_owner,
                lease_expires_at=expires_at,
                lease_heartbeat_at=now,
            )
            .returning(Batch.id)
            .execution_options(synchronize_session=False)
        ).scalar_one_or_none()

        if claimed_id is None:
            self.db.rollback()
            return None

        batch = self.db.scalars(
            select(Batch)
            .where(Batch.id == claimed_id)
            .with_for_update()
            .options(selectinload(Batch.documents))
        ).first()
        assert batch is not None

        interrupted_at = datetime.now(timezone.utc)
        for document in batch.documents:
            if document.status == BatchDocumentStatus.PROCESSING:
                document.status = BatchDocumentStatus.INTERRUPTED
                document.error_message = (
                    "Worker lease expired during processing; document was not re-run"
                )
                document.processed_at = interrupted_at
        self.recompute_batch_counters(batch)
        self.db.commit()
        return self.db.scalars(
            select(Batch)
            .where(Batch.id == claimed_id)
            .options(selectinload(Batch.documents))
        ).one()

    def heartbeat_batch_lease(
        self,
        batch_id: UUID,
        lease_owner: UUID,
        lease_seconds: int,
    ) -> bool:
        """Extend a lease only while the caller remains the exclusive owner."""
        now = datetime.now(timezone.utc)
        renewed_id = self.db.execute(
            update(Batch)
            .where(
                Batch.id == batch_id,
                Batch.status == BatchStatus.RUNNING,
                Batch.lease_owner == lease_owner,
                Batch.lease_expires_at > now,
            )
            .values(
                lease_heartbeat_at=now,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
            )
            .returning(Batch.id)
            .execution_options(synchronize_session=False)
        ).scalar_one_or_none()
        self.db.commit()
        return renewed_id is not None

    def release_batch_lease_for_recovery(
        self,
        batch_id: UUID,
        lease_owner: UUID,
    ) -> bool:
        """Expire an owned running lease on graceful shutdown so restart recovery reclaims immediately."""
        now = datetime.now(timezone.utc)
        released_id = self.db.execute(
            update(Batch)
            .where(
                Batch.id == batch_id,
                Batch.status == BatchStatus.RUNNING,
                Batch.lease_owner == lease_owner,
            )
            .values(
                lease_owner=None,
                lease_expires_at=now,
                lease_heartbeat_at=now,
            )
            .returning(Batch.id)
            .execution_options(synchronize_session=False)
        ).scalar_one_or_none()
        self.db.commit()
        return released_id is not None

    def list_recoverable_batch_ids(self) -> list[UUID]:
        """Return durable pending and expired-running work for startup dispatch."""
        now = datetime.now(timezone.utc)
        return list(
            self.db.scalars(
                select(Batch.id)
                .where(
                    or_(
                        Batch.status == BatchStatus.PENDING,
                        (
                            (Batch.status == BatchStatus.RUNNING)
                            & or_(
                                Batch.lease_expires_at.is_(None),
                                Batch.lease_expires_at <= now,
                            )
                        ),
                    )
                )
                .order_by(Batch.created_at)
            ).all()
        )

    def _interrupt_processing_documents(self, batch_id):
        """Cancellation atomically removes PROCESSING rows without erasing history."""
        self.db.execute(update(BatchDocument).where(BatchDocument.batch_id == batch_id,
            BatchDocument.status == BatchDocumentStatus.PROCESSING).values(
                status=BatchDocumentStatus.INTERRUPTED,
                error_message="Batch cancelled; saved extraction and review history are retained",
                processed_at=datetime.now(timezone.utc)))
        batch = self.db.get(Batch, batch_id)
        if batch is not None:
            self.db.expire(batch)
        self.recompute_batch_counters(batch)

    def cancel_running_batch_for_lease(
        self,
        batch_id: UUID,
        lease_owner: UUID,
    ) -> bool:
        """Cancel a running batch only while the caller owns its live lease."""
        now = datetime.now(timezone.utc)
        cancelled_id = self.db.execute(
            update(Batch)
            .where(
                Batch.id == batch_id,
                Batch.status == BatchStatus.RUNNING,
                Batch.lease_owner == lease_owner,
                Batch.lease_expires_at > now,
            )
            .values(
                status=BatchStatus.CANCELLED,
                completed_at=now,
                lease_owner=None,
                lease_expires_at=None,
                lease_heartbeat_at=None,
            )
            .returning(Batch.id)
            .execution_options(synchronize_session=False)
        ).scalar_one_or_none()
        if cancelled_id is not None:
            self._interrupt_processing_documents(cancelled_id)
        self.db.commit()
        return cancelled_id is not None

    def complete_running_batch(self, batch_id: UUID, lease_owner: UUID) -> bool:
        """Complete a fully terminal batch only for its current lease owner."""
        now = datetime.now(timezone.utc)
        batch = self.db.scalars(
            select(Batch)
            .where(
                Batch.id == batch_id,
                Batch.status == BatchStatus.RUNNING,
                Batch.lease_owner == lease_owner,
                Batch.lease_expires_at > now,
            )
            .with_for_update()
        ).first()
        if batch is None:
            self.db.rollback()
            return False
        self.recompute_batch_counters(batch)
        if (batch.completed_documents + batch.failed_documents + batch.skipped_documents
                + batch.review_pending_documents + batch.review_exhausted_documents
                + batch.interrupted_documents) != batch.total_documents:
            self.db.commit()
            return False
        completed_id = self.db.execute(
            update(Batch)
            .where(
                Batch.id == batch_id,
                Batch.status == BatchStatus.RUNNING,
                Batch.lease_owner == lease_owner,
                Batch.lease_expires_at > now,
            )
            .values(
                status=BatchStatus.COMPLETED,
                completed_at=now,
                lease_owner=None,
                lease_expires_at=None,
                lease_heartbeat_at=None,
            )
            .returning(Batch.id)
            .execution_options(synchronize_session=False)
        ).scalar_one_or_none()
        self.db.commit()
        return completed_id is not None

    def cancel_batch(self, batch_id: UUID, user_id: int) -> Optional[Batch]:
        """Cancel a batch if it's in a cancellable state.

        Args:
            batch_id: UUID of the batch to cancel
            user_id: User ID (for ownership verification)

        Returns:
            Updated batch if cancellation successful, None if batch not found

        Raises:
            ValueError: If batch is not in a cancellable state
        """
        now = datetime.now(timezone.utc)
        cancelled_id = self.db.execute(
            update(Batch)
            .where(
                Batch.id == batch_id,
                Batch.user_id == user_id,
                Batch.status.in_((BatchStatus.PENDING, BatchStatus.RUNNING)),
            )
            .values(
                status=BatchStatus.CANCELLED,
                completed_at=now,
                lease_owner=None,
                lease_expires_at=None,
                lease_heartbeat_at=None,
            )
            .returning(Batch.id)
            .execution_options(synchronize_session=False)
        ).scalar_one_or_none()

        if cancelled_id is None:
            batch = self.get_batch(batch_id, user_id)
            if not batch:
                self.db.rollback()
                return None
            self.db.rollback()
            raise ValueError(
                f"Cannot cancel batch with status '{batch.status.value}'. "
                "Only PENDING or RUNNING batches can be cancelled."
            )

        self._interrupt_processing_documents(cancelled_id)
        self.db.commit()
        batch = self.get_batch(cancelled_id, user_id)

        logger.info("Batch cancelled: batch_id=%s", batch_id)
        return batch

    def get_flow_name(self, flow_id: UUID) -> Optional[str]:
        """Get flow name by ID."""
        return self.db.scalar(select(CurationFlow.name).where(CurationFlow.id == flow_id))

    def get_document_titles(self, document_ids: List[UUID]) -> dict[UUID, str]:
        """Look up document titles by IDs.

        Args:
            document_ids: List of document UUIDs to look up

        Returns:
            Dict mapping document_id to title (or filename if no title)
        """
        if not document_ids:
            return {}

        docs = []
        size = get_batch_metadata_chunk_size()
        for offset in range(0, len(document_ids), size):
            docs.extend(
                self.db.execute(
                    select(
                        PDFDocument.id, PDFDocument.title, PDFDocument.filename
                    ).where(PDFDocument.id.in_(document_ids[offset : offset + size]))
                ).all()
            )

        return {doc.id: doc.title or doc.filename for doc in docs}

    def batch_to_response(self, batch: Batch, flow_name: Optional[str] = None) -> BatchResponse:
        """Convert Batch model to BatchResponse schema.

        Args:
            batch: Batch model instance
            flow_name: Optional flow name (if not provided, will be looked up)

        Returns:
            BatchResponse schema instance
        """
        if flow_name is None:
            flow_name = self.get_flow_name(batch.flow_id)

        # Look up document titles and pending supplements
        document_ids = [d.document_id for d in batch.documents]
        document_titles = self.get_document_titles(document_ids)
        pending_supplements_by_doc = self.get_documents_pending_supplements(document_ids)

        metadata = self.get_documents_handoff_metadata(batch, batch.documents)

        # Build document responses with titles
        document_responses = []
        for d in batch.documents:
            handoff_metadata = metadata[d.id]
            stored_output_status = getattr(d, "output_status", None)
            stored_output_branches = getattr(d, "output_branches", None)
            doc_dict = {
                "id": d.id,
                "document_id": d.document_id,
                "document_title": document_titles.get(d.document_id),
                "position": d.position,
                "status": d.status,
                "selected_file_ids": getattr(d, "selected_file_ids", None),
                "files_read": getattr(d, "files_read", None),
                "pending_supplements": pending_supplements_by_doc.get(d.document_id, []),
                "skip_reason": getattr(d, "skip_reason", None),
                "result_files": canonical_result_files(d),
                "output_status": (
                    stored_output_status
                    if stored_output_status in {"complete", "partial", "none", "failed"}
                    else None
                ),
                "output_branches": (
                    stored_output_branches if isinstance(stored_output_branches, list) else []
                ),
                "review_session_ids": getattr(d, "review_session_ids", None),
                **handoff_metadata,
                "review_details": d.review_details,
                "error_message": d.error_message,
                "processing_time_ms": d.processing_time_ms,
                "processed_at": d.processed_at,
            }
            document_responses.append(BatchDocumentResponse.model_validate(doc_dict))

        return BatchResponse(
            id=batch.id,
            flow_id=batch.flow_id,
            flow_name=flow_name,
            status=batch.status,
            total_documents=batch.total_documents,
            completed_documents=batch.completed_documents,
            failed_documents=batch.failed_documents,
            skipped_documents=batch.skipped_documents,
            review_pending_documents=batch.review_pending_documents,
            review_exhausted_documents=batch.review_exhausted_documents,
            interrupted_documents=batch.interrupted_documents,
            send_to_curation=getattr(batch, "send_to_curation", False) is True,
            created_at=batch.created_at,
            started_at=batch.started_at,
            completed_at=batch.completed_at,
            documents=document_responses,
        )

    def get_documents_pending_supplements(
        self,
        document_ids: list[UUID],
    ) -> dict[UUID, list[Any]]:
        """Look up live pending supplements for batch documents in chunks."""
        from src.lib.document_files.pending_supplements import pending_supplements_for_documents

        if not document_ids:
            return {}
        size = get_batch_metadata_chunk_size()
        result: dict[UUID, list[Any]] = {}
        for offset in range(0, len(document_ids), size):
            result.update(
                pending_supplements_for_documents(
                    self.db, document_ids[offset : offset + size]
                )
            )
        return result

    def get_documents_handoff_metadata(
        self,
        batch: Batch,
        documents: list[BatchDocument],
    ) -> dict[UUID, dict[str, Any]]:
        """Resolve persisted identities in chunks; assembly performs no SQL.

        These checks protect reference integrity, not scientific judgments.
        Callers must authorize the batch before enrichment.
        """
        from src.lib.document_files.pending_supplements import (
            collect_extraction_pending_supplements,
            serialize_pending_supplements,
        )

        metadata: dict[UUID, dict[str, Any]] = {
            d.id: {
                "adapter_keys": [],
                "extraction_result_ids": [],
                "extraction_result_refs": [],
                "extraction_pending_supplements": [],
                "flow_run_id": str(batch.id),
                "origin_session_id": None,
            }
            for d in documents
        }
        completed = [d for d in documents if d.status == BatchDocumentStatus.COMPLETED]
        session_ids_by_document = {}
        for document in completed:
            try:
                session_ids_by_document[document.id] = [
                    UUID(s) for s in (document.review_session_ids or [])
                ]
            except (TypeError, ValueError, AttributeError) as exc:
                raise ValueError(
                    f"Batch document {document.id} has an invalid authoritative review-session ID"
                ) from exc
        all_session_ids = list(
            dict.fromkeys(s for ids in session_ids_by_document.values() for s in ids)
        )
        size = get_batch_metadata_chunk_size()
        adapter_key_by_session_id: dict[UUID, str] = {}
        for offset in range(0, len(all_session_ids), size):
            adapter_key_by_session_id.update(
                load_session_adapter_keys_for_system(
                    self.db, all_session_ids[offset : offset + size]
                )
            )
        for document in completed:
            ids = session_ids_by_document[document.id]
            missing = [str(i) for i in ids if i not in adapter_key_by_session_id]
            if missing:
                raise ValueError(
                    f"Batch document {document.id} references missing authoritative review sessions: {', '.join(missing)}"
                )
            metadata[document.id]["adapter_keys"] = [
                adapter_key_by_session_id[i] for i in ids
            ]

        extraction_history_statuses = (
            BatchDocumentStatus.COMPLETED,
            BatchDocumentStatus.FAILED,
            BatchDocumentStatus.REVIEW_PENDING,
            BatchDocumentStatus.REVIEW_EXHAUSTED,
            BatchDocumentStatus.INTERRUPTED,
        )
        completed_batch_doc_ids = {d.id for d in completed}
        by_document = {
            d.document_id: d.id
            for d in documents
            if d.status in extraction_history_statuses
        }
        document_ids = list(by_document)
        record = CurationExtractionResultRecord
        extraction_metadatas_by_batch_doc: dict[UUID, list[Any]] = {}
        for offset in range(0, len(document_ids), size):
            rows = self.db.execute(
                select(
                    record.id,
                    record.document_id,
                    record.adapter_key,
                    record.agent_key,
                    record.candidate_count,
                    record.trace_id,
                    record.origin_session_id,
                    record.extraction_metadata,
                )
                .where(
                    record.document_id.in_(document_ids[offset : offset + size]),
                    record.flow_run_id == str(batch.id),
                    record.agent_key != CURATION_PREP_AGENT_ID,
                )
                .order_by(record.created_at.asc(), record.id.asc())
            ).all()
            for row in rows:
                batch_doc_id = by_document[row.document_id]
                entry = metadata[batch_doc_id]
                if batch_doc_id in completed_batch_doc_ids:
                    entry["extraction_result_ids"].append(str(row.id))
                    entry["extraction_result_refs"].append(
                        {
                            "result_ref": f"extraction-result:{row.id}",
                            "extraction_result_id": str(row.id),
                            "adapter_key": row.adapter_key,
                            "agent_key": row.agent_key,
                            "candidate_count": row.candidate_count,
                            "trace_id": row.trace_id,
                        }
                    )
                    if entry["origin_session_id"] is None and row.origin_session_id:
                        entry["origin_session_id"] = row.origin_session_id
                row_meta = getattr(row, "extraction_metadata", None)
                if isinstance(row_meta, dict):
                    extraction_metadatas_by_batch_doc.setdefault(batch_doc_id, []).append(row_meta)
        for batch_doc_id, metas in extraction_metadatas_by_batch_doc.items():
            metadata[batch_doc_id]["extraction_pending_supplements"] = (
                serialize_pending_supplements(collect_extraction_pending_supplements(metas))
            )
        for document in completed:
            entry = metadata[document.id]
            if not entry["adapter_keys"] and entry["extraction_result_refs"]:
                entry["adapter_keys"] = list(
                    dict.fromkeys(
                        str(ref["adapter_key"]).strip()
                        for ref in entry["extraction_result_refs"]
                        if isinstance(ref.get("adapter_key"), str)
                        and str(ref["adapter_key"]).strip()
                    )
                )
        return metadata
