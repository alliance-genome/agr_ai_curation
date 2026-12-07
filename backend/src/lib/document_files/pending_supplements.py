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
import logging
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

logger = logging.getLogger(__name__)

PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY = "pending_supplements_at_extraction"
READ_SUPPLEMENT_PENDING_KEYS_KEY = "read_supplement_pending_keys"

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
    from src.lib.pdf_jobs.service import (
        _POLLING_STAGES,
        _polling_stopped,
        is_stale_adding_supplement_job,
    )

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
            and (
                (job.current_stage in _POLLING_STAGES and _polling_stopped(job, now=current_time))
                or is_stale_adding_supplement_job(job, now=current_time)
            )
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
            if not pending_key:
                logger.warning(
                    "Skipping supplement job entry without provider_file_id or valid file_id for document %s",
                    job.document_id,
                )
                continue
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
    """Parse stored extraction-time pending supplements from metadata.

    Stored snapshot entries always carry a non-empty opaque ``pending_key``; older
    extractions omit the field altogether. Malformed entries on rows that carry the
    snapshot key are logged explicitly so contract corruption is never silent.
    """
    if not isinstance(metadata, Mapping):
        return []
    if PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY not in metadata:
        return []
    raw = metadata.get(PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY)
    if not isinstance(raw, list):
        logger.warning(
            "Malformed %s snapshot in extraction metadata: expected list, got %s",
            PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY,
            type(raw).__name__,
        )
        return []
    parsed: list[PendingSupplementRef] = []
    malformed_count = 0
    for entry in raw:
        if not isinstance(entry, Mapping):
            malformed_count += 1
            continue
        pending_key = _clean_optional_str(entry.get("pending_key"))
        state = entry.get("state")
        if not pending_key or not isinstance(state, str) or state not in _VALID_PENDING_STATES:
            malformed_count += 1
            continue
        pause_reason = _normalize_pause_reason(entry.get("pause_reason")) if state == "paused" else None
        parsed.append(
            PendingSupplementRef(
                pending_key=pending_key,
                display_name=_clean_display_name(entry.get("display_name")),
                state=state,  # type: ignore[arg-type]
                pause_reason=pause_reason,
            )
        )
    if malformed_count:
        logger.warning(
            "Ignored %d malformed %s entry/entries in extraction metadata",
            malformed_count,
            PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY,
        )
    return parsed


def collect_read_supplement_pending_keys(
    metadatas: Iterable[Mapping[str, Any] | None],
) -> set[str]:
    """Collect persisted opaque pending keys for supplements read by extraction results."""
    keys: set[str] = set()
    for metadata in metadatas:
        if not isinstance(metadata, Mapping):
            continue
        raw = metadata.get(READ_SUPPLEMENT_PENDING_KEYS_KEY)
        if not isinstance(raw, list):
            continue
        for value in raw:
            cleaned = _clean_optional_str(value)
            if cleaned:
                keys.add(cleaned)
    return keys


def read_supplement_pending_keys_for_files(
    session: Session | None,
    document_id: UUID | str | None,
    files_read: Sequence[Mapping[str, Any] | Any] | None,
    *,
    document_files: Sequence[PDFDocumentFile] | None = None,
) -> list[str]:
    """Compute sorted unique opaque pending keys for every supplement in ``files_read``."""
    if not files_read or document_id is None:
        return []
    try:
        doc_uuid = document_id if isinstance(document_id, UUID) else UUID(str(document_id))
    except ValueError:
        return []

    read_file_uuids: list[UUID] = []
    seen_file_uuids: set[UUID] = set()
    read_keys: set[str] = set()
    for entry in files_read:
        role = entry.get("role") if isinstance(entry, Mapping) else getattr(entry, "role", None)
        if role != FILE_ROLE_SUPPLEMENT:
            continue
        raw_file_id = (
            entry.get("file_id") if isinstance(entry, Mapping) else getattr(entry, "file_id", None)
        )
        if not raw_file_id:
            continue
        try:
            file_uuid = raw_file_id if isinstance(raw_file_id, UUID) else UUID(str(raw_file_id))
        except ValueError:
            continue
        if file_uuid not in seen_file_uuids:
            seen_file_uuids.add(file_uuid)
            read_file_uuids.append(file_uuid)
        read_keys.add(pending_key_for_local_file(doc_uuid, file_uuid))

    if not read_file_uuids:
        return []

    if document_files is not None:
        for row in document_files:
            row_id = getattr(row, "id", None)
            if row_id in seen_file_uuids:
                read_keys.update(pending_keys_for_document_file(doc_uuid, row))
    elif session is not None:
        rows = session.execute(
            select(PDFDocumentFile).where(
                PDFDocumentFile.document_id == doc_uuid,
                PDFDocumentFile.id.in_(read_file_uuids),
            )
        ).scalars().all()
        for row in rows:
            read_keys.update(pending_keys_for_document_file(doc_uuid, row))

    return sorted(read_keys)


def collect_extraction_pending_supplements(
    metadatas: Iterable[Mapping[str, Any] | None],
) -> list[PendingSupplementRef]:
    """Union extraction-time pending supplements across multiple extraction results.

    Deduplicates strictly by opaque ``pending_key``: two distinct files with the same
    filename remain two entries, and one file seen in two different states collapses to
    a single entry.
    """
    ordered: list[PendingSupplementRef] = []
    index_by_key: dict[str, int] = {}

    for metadata in metadatas:
        for item in extract_pending_supplements_from_metadata(metadata):
            if not item.pending_key:
                continue
            existing_idx = index_by_key.get(item.pending_key)
            if existing_idx is None:
                index_by_key[item.pending_key] = len(ordered)
                ordered.append(item)
            elif ordered[existing_idx].display_name is None and item.display_name is not None:
                ordered[existing_idx] = ordered[existing_idx].model_copy(
                    update={"display_name": item.display_name}
                )
    return ordered


def filter_pending_supplements_read_in_files(
    session: Session | None,
    document_id: UUID | str | None,
    pending: Sequence[PendingSupplementRef],
    files_read: Sequence[Mapping[str, Any] | Any] | None,
    *,
    document_files: Sequence[PDFDocumentFile] | None = None,
    extra_read_keys: Iterable[str] | None = None,
) -> list[PendingSupplementRef]:
    """Remove extraction-pending entries whose exact document-scoped file was read.

    Matches only by opaque ``pending_key`` derived from persisted read keys
    (``extra_read_keys``, surviving later file removal) and ``files_read`` supplement
    ``file_id``s (plus their ``PDFDocumentFile`` provider IDs when still present).
    Never matches by ``display_name``, so reading one ``Table.xlsx`` cannot hide a
    different ``Table.xlsx`` that remained unread.
    """
    if not pending:
        return []
    read_keys: set[str] = set()
    if extra_read_keys:
        for key in extra_read_keys:
            cleaned = _clean_optional_str(key)
            if cleaned:
                read_keys.add(cleaned)
    read_keys.update(
        read_supplement_pending_keys_for_files(
            session,
            document_id,
            files_read,
            document_files=document_files,
        )
    )
    if not read_keys:
        return list(pending)
    return [
        item
        for item in pending
        if item.pending_key not in read_keys
    ]
