"""Pending supplemental files for papers across curator surfaces.

Resolves live pending supplements from active/paused supplement jobs and any
``PDFDocumentFile(role='supplement', status='pending')`` rows not already
represented by those job entries, without exposing raw provider file IDs.

Also captures and aggregates the extraction-time pending-supplement snapshot
stored inside ``CurationExtractionResultRecord.extraction_metadata`` so
handoff and review surfaces can warn curators when supplements were still
converting or adding at extraction time.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.models.sql.pdf_document import (
    FILE_ROLE_SUPPLEMENT,
    FILE_STATUS_PENDING,
    PDFDocumentFile,
)
from src.models.sql.pdf_processing_job import PdfJobStatus, PdfProcessingJob
from src.schemas.viewer_files import PendingSupplementRef

PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY = "pending_supplements_at_extraction"

_PENDING_JOB_STATUSES = (
    PdfJobStatus.PENDING.value,
    PdfJobStatus.RUNNING.value,
    PdfJobStatus.PAUSED.value,
)
_OPEN_SUPPLEMENT_STATES: frozenset[str] = frozenset({"queued", "waiting", "adding"})
_VALID_PENDING_STATES: frozenset[str] = frozenset({"queued", "waiting", "adding", "paused"})
_VALID_PAUSE_REASONS: frozenset[str] = frozenset({"auth_expired", "backend_restart"})


def _clean_display_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _normalize_pause_reason(value: Any) -> Literal["auth_expired", "backend_restart"] | None:
    if isinstance(value, str) and value in _VALID_PAUSE_REASONS:
        return value  # type: ignore[return-value]
    return None


def pending_supplements_for_documents(
    session: Session,
    document_ids: Iterable[UUID | str],
    *,
    now: datetime | None = None,
) -> dict[UUID, list[PendingSupplementRef]]:
    """Return live pending supplements for each requested document in two batch queries."""
    from src.lib.pdf_jobs.service import _POLLING_STAGES, _polling_stopped

    parsed_ids: list[UUID] = []
    seen_ids: set[UUID] = set()
    for raw_id in document_ids:
        parsed = raw_id if isinstance(raw_id, UUID) else UUID(str(raw_id))
        if parsed not in seen_ids:
            seen_ids.add(parsed)
            parsed_ids.append(parsed)
    result: dict[UUID, list[PendingSupplementRef]] = {doc_id: [] for doc_id in parsed_ids}
    if not parsed_ids:
        return result

    current_time = now or datetime.now(timezone.utc)
    jobs = session.execute(
        select(
            PdfProcessingJob.document_id,
            PdfProcessingJob.status,
            PdfProcessingJob.current_stage,
            PdfProcessingJob.updated_at,
            PdfProcessingJob.started_at,
            PdfProcessingJob.created_at,
            PdfProcessingJob.metadata_json,
        ).where(
            PdfProcessingJob.document_id.in_(parsed_ids),
            PdfProcessingJob.status.in_(_PENDING_JOB_STATUSES),
            PdfProcessingJob.cancel_requested.is_(False),
        )
    ).all()

    covered_provider_ids: dict[UUID, set[str]] = {doc_id: set() for doc_id in parsed_ids}
    covered_file_ids: dict[UUID, set[str]] = {doc_id: set() for doc_id in parsed_ids}

    for job in jobs:
        if (
            job.status in (PdfJobStatus.PENDING.value, PdfJobStatus.RUNNING.value)
            and job.current_stage in _POLLING_STAGES
            and _polling_stopped(job, now=current_time)
        ):
            continue
        metadata = job.metadata_json if isinstance(job.metadata_json, dict) else None
        if not metadata:
            continue
        raw_entries = metadata.get("supplements")
        if not isinstance(raw_entries, list) or not raw_entries:
            continue
        is_paused = job.status == PdfJobStatus.PAUSED.value
        pause_reason = _normalize_pause_reason(metadata.get("pause_reason")) if is_paused else None
        doc_entries = result[job.document_id]
        for entry in raw_entries:
            if not isinstance(entry, dict):
                continue
            raw_state = entry.get("state")
            if raw_state not in _OPEN_SUPPLEMENT_STATES:
                continue
            provider_file_id = entry.get("provider_file_id")
            if isinstance(provider_file_id, str) and provider_file_id.strip():
                covered_provider_ids[job.document_id].add(provider_file_id.strip())
            file_id = entry.get("file_id")
            if isinstance(file_id, str) and file_id.strip():
                covered_file_ids[job.document_id].add(file_id.strip())
            doc_entries.append(
                PendingSupplementRef(
                    display_name=_clean_display_name(entry.get("display_name")),
                    state="paused" if is_paused else raw_state,
                    pause_reason=pause_reason,
                )
            )

    pending_file_rows = session.execute(
        select(
            PDFDocumentFile.document_id,
            PDFDocumentFile.id,
            PDFDocumentFile.display_name,
            PDFDocumentFile.source_provider_source_file_id,
            PDFDocumentFile.source_provider_pdf_artifact_id,
        )
        .where(
            PDFDocumentFile.document_id.in_(parsed_ids),
            PDFDocumentFile.role == FILE_ROLE_SUPPLEMENT,
            PDFDocumentFile.status == FILE_STATUS_PENDING,
        )
        .order_by(PDFDocumentFile.document_id, PDFDocumentFile.tab_order)
    ).all()

    for doc_id, file_id, display_name, source_file_id, pdf_artifact_id in pending_file_rows:
        if str(file_id) in covered_file_ids[doc_id]:
            continue
        if source_file_id and source_file_id in covered_provider_ids[doc_id]:
            continue
        if pdf_artifact_id and pdf_artifact_id in covered_provider_ids[doc_id]:
            continue
        result[doc_id].append(
            PendingSupplementRef(
                display_name=_clean_display_name(display_name),
                state="adding",
                pause_reason=None,
            )
        )

    return result


def pending_supplements_for_document(
    session: Session,
    document_id: UUID | str,
    *,
    now: datetime | None = None,
) -> list[PendingSupplementRef]:
    """Return live pending supplements for one paper."""
    parsed = document_id if isinstance(document_id, UUID) else UUID(str(document_id))
    return pending_supplements_for_documents(session, (parsed,), now=now)[parsed]


def serialize_pending_supplements(items: Sequence[PendingSupplementRef]) -> list[dict[str, Any]]:
    """Serialize pending supplements for JSONB storage (for example in extraction metadata)."""
    return [item.model_dump(mode="json") for item in items]


def extract_pending_supplements_from_metadata(
    metadata: Mapping[str, Any] | None,
) -> list[PendingSupplementRef]:
    """Parse stored extraction-time pending supplements defensively from metadata."""
    if not isinstance(metadata, Mapping):
        return []
    raw = metadata.get(PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY)
    if not isinstance(raw, list):
        return []
    parsed: list[PendingSupplementRef] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        state = entry.get("state")
        if not isinstance(state, str) or state not in _VALID_PENDING_STATES:
            continue
        pause_reason = _normalize_pause_reason(entry.get("pause_reason")) if state == "paused" else None
        parsed.append(
            PendingSupplementRef(
                display_name=_clean_display_name(entry.get("display_name")),
                state=state,  # type: ignore[arg-type]
                pause_reason=pause_reason,
            )
        )
    return parsed


def collect_extraction_pending_supplements(
    metadatas: Iterable[Mapping[str, Any] | None],
) -> list[PendingSupplementRef]:
    """Union extraction-time pending supplements across multiple extraction results."""
    named: list[PendingSupplementRef] = []
    seen_named: set[str] = set()
    unnamed_max_by_key: dict[tuple[str, str | None], int] = {}
    unnamed_order: list[tuple[str, str | None]] = []

    for metadata in metadatas:
        unnamed_counts_in_result: dict[tuple[str, str | None], int] = {}
        for item in extract_pending_supplements_from_metadata(metadata):
            if item.display_name is not None:
                if item.display_name not in seen_named:
                    seen_named.add(item.display_name)
                    named.append(item)
            else:
                key = (item.state, item.pause_reason)
                unnamed_counts_in_result[key] = unnamed_counts_in_result.get(key, 0) + 1
        for key, count in unnamed_counts_in_result.items():
            if key not in unnamed_max_by_key:
                unnamed_order.append(key)
                unnamed_max_by_key[key] = count
            else:
                unnamed_max_by_key[key] = max(unnamed_max_by_key[key], count)

    for state, pause_reason in unnamed_order:
        for _ in range(unnamed_max_by_key[(state, pause_reason)]):
            named.append(
                PendingSupplementRef(
                    display_name=None,
                    state=state,  # type: ignore[arg-type]
                    pause_reason=pause_reason,  # type: ignore[arg-type]
                )
            )
    return named


__all__ = [
    "PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY",
    "collect_extraction_pending_supplements",
    "extract_pending_supplements_from_metadata",
    "pending_supplements_for_document",
    "pending_supplements_for_documents",
    "serialize_pending_supplements",
]
