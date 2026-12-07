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

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.models.sql.pdf_document import (
    FILE_ROLE_SUPPLEMENT,
    FILE_STATUS_PENDING,
    FILE_STATUS_READY,
    PDFDocumentFile,
)
from src.models.sql.pdf_processing_job import PdfJobStatus, PdfProcessingJob
from src.schemas.viewer_files import PendingSupplementRef

PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY = "pending_supplements_at_extraction"

_INSPECTED_JOB_STATUSES = (
    PdfJobStatus.PENDING.value,
    PdfJobStatus.RUNNING.value,
    PdfJobStatus.PAUSED.value,
    PdfJobStatus.CANCEL_REQUESTED.value,
)
_OPEN_SUPPLEMENT_STATES: frozenset[str] = frozenset({"queued", "waiting", "adding"})
_VALID_PENDING_STATES: frozenset[str] = frozenset({"queued", "waiting", "adding", "paused"})
_VALID_PAUSE_REASONS: frozenset[str] = frozenset({"auth_expired", "backend_restart"})


def _clean_display_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _clean_optional_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _normalize_pause_reason(value: Any) -> Literal["auth_expired", "backend_restart"] | None:
    if isinstance(value, str) and value in _VALID_PAUSE_REASONS:
        return value  # type: ignore[return-value]
    return None


def pending_key_for_provider_file(document_id: UUID | str, provider_file_id: str) -> str:
    """Stable opaque key for a provider supplement on one paper (never leaks raw provider ID)."""
    raw = f"{UUID(str(document_id))}:provider:{provider_file_id.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def pending_key_for_local_file(document_id: UUID | str, file_id: UUID | str) -> str:
    """Stable opaque key for a local supplement file row on one paper."""
    raw = f"{UUID(str(document_id))}:file:{UUID(str(file_id))}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def pending_keys_for_document_file(
    document_id: UUID | str,
    file_row: PDFDocumentFile,
) -> set[str]:
    """Return every opaque pending key that could identify ``file_row``."""
    keys: set[str] = set()
    if getattr(file_row, "id", None) is not None:
        keys.add(pending_key_for_local_file(document_id, file_row.id))
    source_id = _clean_optional_str(getattr(file_row, "source_provider_source_file_id", None))
    if source_id:
        keys.add(pending_key_for_provider_file(document_id, source_id))
    pdf_artifact_id = _clean_optional_str(getattr(file_row, "source_provider_pdf_artifact_id", None))
    if pdf_artifact_id:
        keys.add(pending_key_for_provider_file(document_id, pdf_artifact_id))
    return keys


def filter_ready_pending_supplements(
    document_id: UUID | str,
    pending: Sequence[PendingSupplementRef],
    files: Sequence[PDFDocumentFile],
) -> list[PendingSupplementRef]:
    """Exclude any pending entry whose corresponding file is already ``ready`` in ``files``."""
    if not pending or not files:
        return list(pending)
    ready_keys: set[str] = set()
    for file_row in files:
        if getattr(file_row, "status", None) == FILE_STATUS_READY:
            ready_keys.update(pending_keys_for_document_file(document_id, file_row))
    if not ready_keys:
        return list(pending)
    return [
        item
        for item in pending
        if not item.pending_key or item.pending_key not in ready_keys
    ]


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
            PdfProcessingJob.cancel_requested,
            PdfProcessingJob.updated_at,
            PdfProcessingJob.started_at,
            PdfProcessingJob.created_at,
            PdfProcessingJob.metadata_json,
        ).where(
            PdfProcessingJob.document_id.in_(parsed_ids),
            PdfProcessingJob.status.in_(_INSPECTED_JOB_STATUSES),
        )
    ).all()

    covered_provider_ids: dict[UUID, set[str]] = {doc_id: set() for doc_id in parsed_ids}
    covered_file_ids: dict[UUID, set[str]] = {doc_id: set() for doc_id in parsed_ids}
    # Index emitted job entries so a matching pending PDFDocumentFile row can fill in
    # a missing display_name (e.g. an immediate supplement_add job created before listing).
    entry_index_by_provider: dict[UUID, dict[str, int]] = {doc_id: {} for doc_id in parsed_ids}
    entry_index_by_file: dict[UUID, dict[str, int]] = {doc_id: {} for doc_id in parsed_ids}
    # One active job per paper: if that job is cancel_requested or a dead polling wait,
    # any pending PDFDocumentFile rows on that paper belong to the excluded operation.
    excluded_docs: set[UUID] = set()

    for job in jobs:
        is_cancelled = bool(job.cancel_requested) or job.status == PdfJobStatus.CANCEL_REQUESTED.value
        is_dead_poll = (
            job.status in (PdfJobStatus.PENDING.value, PdfJobStatus.RUNNING.value)
            and job.current_stage in _POLLING_STAGES
            and _polling_stopped(job, now=current_time)
        )
        if is_cancelled or is_dead_poll:
            excluded_docs.add(job.document_id)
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
            provider_file_id = _clean_optional_str(entry.get("provider_file_id"))
            file_id = _clean_optional_str(entry.get("file_id"))
            pending_key: str | None = None
            if provider_file_id:
                covered_provider_ids[job.document_id].add(provider_file_id)
                pending_key = pending_key_for_provider_file(job.document_id, provider_file_id)
            if file_id:
                covered_file_ids[job.document_id].add(file_id)
                if pending_key is None:
                    try:
                        pending_key = pending_key_for_local_file(job.document_id, file_id)
                    except ValueError:
                        pending_key = None
            idx = len(doc_entries)
            if provider_file_id:
                entry_index_by_provider[job.document_id][provider_file_id] = idx
            if file_id:
                entry_index_by_file[job.document_id][file_id] = idx
            doc_entries.append(
                PendingSupplementRef(
                    pending_key=pending_key,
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
        if doc_id in excluded_docs:
            continue
        cleaned_name = _clean_display_name(display_name)
        matched_idx: int | None = None
        if str(file_id) in covered_file_ids[doc_id]:
            matched_idx = entry_index_by_file[doc_id].get(str(file_id))
        elif source_file_id and source_file_id in covered_provider_ids[doc_id]:
            matched_idx = entry_index_by_provider[doc_id].get(source_file_id)
        elif pdf_artifact_id and pdf_artifact_id in covered_provider_ids[doc_id]:
            matched_idx = entry_index_by_provider[doc_id].get(pdf_artifact_id)
        if matched_idx is not None:
            existing_ref = result[doc_id][matched_idx]
            if existing_ref.display_name is None and cleaned_name is not None:
                result[doc_id][matched_idx] = existing_ref.model_copy(
                    update={"display_name": cleaned_name}
                )
            continue
        if (
            str(file_id) in covered_file_ids[doc_id]
            or (source_file_id and source_file_id in covered_provider_ids[doc_id])
            or (pdf_artifact_id and pdf_artifact_id in covered_provider_ids[doc_id])
        ):
            continue
        if source_file_id:
            key = pending_key_for_provider_file(doc_id, source_file_id)
        elif pdf_artifact_id:
            key = pending_key_for_provider_file(doc_id, pdf_artifact_id)
        else:
            key = pending_key_for_local_file(doc_id, file_id)
        result[doc_id].append(
            PendingSupplementRef(
                pending_key=key,
                display_name=cleaned_name,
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
                pending_key=_clean_optional_str(entry.get("pending_key")),
                display_name=_clean_display_name(entry.get("display_name")),
                state=state,  # type: ignore[arg-type]
                pause_reason=pause_reason,
            )
        )
    return parsed


def collect_extraction_pending_supplements(
    metadatas: Iterable[Mapping[str, Any] | None],
) -> list[PendingSupplementRef]:
    """Union extraction-time pending supplements across multiple extraction results.

    When entries carry an opaque ``pending_key``, deduplication is lossless: two distinct
    files with the same filename remain two entries, and one file seen in two different
    states (for example ``waiting`` then ``adding``) collapses to a single entry. Legacy
    entries without ``pending_key`` fall back to name/state deduplication.
    """
    ordered: list[PendingSupplementRef] = []
    index_by_key: dict[str, int] = {}
    legacy_named_seen: set[str] = set()
    legacy_unnamed_max: dict[tuple[str, str | None], int] = {}
    legacy_unnamed_order: list[tuple[str, str | None]] = []

    for metadata in metadatas:
        legacy_unnamed_in_result: dict[tuple[str, str | None], int] = {}
        for item in extract_pending_supplements_from_metadata(metadata):
            if item.pending_key:
                existing_idx = index_by_key.get(item.pending_key)
                if existing_idx is None:
                    index_by_key[item.pending_key] = len(ordered)
                    ordered.append(item)
                elif ordered[existing_idx].display_name is None and item.display_name is not None:
                    ordered[existing_idx] = ordered[existing_idx].model_copy(
                        update={"display_name": item.display_name}
                    )
                continue
            if item.display_name is not None:
                if item.display_name not in legacy_named_seen:
                    legacy_named_seen.add(item.display_name)
                    ordered.append(item)
            else:
                legacy_key = (item.state, item.pause_reason)
                legacy_unnamed_in_result[legacy_key] = legacy_unnamed_in_result.get(legacy_key, 0) + 1
        for legacy_key, count in legacy_unnamed_in_result.items():
            if legacy_key not in legacy_unnamed_max:
                legacy_unnamed_order.append(legacy_key)
                legacy_unnamed_max[legacy_key] = count
            else:
                legacy_unnamed_max[legacy_key] = max(legacy_unnamed_max[legacy_key], count)

    for state, pause_reason in legacy_unnamed_order:
        for _ in range(legacy_unnamed_max[(state, pause_reason)]):
            ordered.append(
                PendingSupplementRef(
                    pending_key=None,
                    display_name=None,
                    state=state,  # type: ignore[arg-type]
                    pause_reason=pause_reason,  # type: ignore[arg-type]
                )
            )
    return ordered


def filter_pending_supplements_read_in_files(
    pending: Sequence[PendingSupplementRef],
    files_read: Sequence[Mapping[str, Any] | Any] | None,
) -> list[PendingSupplementRef]:
    """Remove extraction-pending entries that were clearly read by another input result.

    Only drops an entry when its non-empty ``display_name`` matches a supplement in
    ``files_read`` and that display name is unique among ``pending`` so duplicate
    filenames cannot mask a sibling that remained unread.
    """
    if not pending or not files_read:
        return list(pending)
    read_supplement_names: set[str] = set()
    for entry in files_read:
        role = entry.get("role") if isinstance(entry, Mapping) else getattr(entry, "role", None)
        if role != FILE_ROLE_SUPPLEMENT:
            continue
        file_name = (
            entry.get("file_name") if isinstance(entry, Mapping) else getattr(entry, "file_name", None)
        )
        cleaned = _clean_display_name(file_name)
        if cleaned:
            read_supplement_names.add(cleaned)
    if not read_supplement_names:
        return list(pending)
    name_counts: dict[str, int] = {}
    for item in pending:
        if item.display_name:
            name_counts[item.display_name] = name_counts.get(item.display_name, 0) + 1
    return [
        item
        for item in pending
        if not (
            item.display_name
            and name_counts.get(item.display_name, 0) == 1
            and item.display_name in read_supplement_names
        )
    ]
