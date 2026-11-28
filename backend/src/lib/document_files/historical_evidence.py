"""Display-time page projection for pre-file evidence on provider-text main papers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.lib.packages.document_source_provider_loader import load_document_source_provider_catalog
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import DOCUMENT_KIND_LIBRARY, PDFDocument
from src.models.sql.user import User

if TYPE_CHECKING:
    from src.lib.domain_packs.evidence_snapshot import EvidenceSnapshot


def historical_text_paper(document: PDFDocument | None) -> str | None:
    """Return the eligible document ID, without assigning a file to old evidence."""
    if document is None or document.document_kind != DOCUMENT_KIND_LIBRARY or not document.source_provider:
        return None
    main = document.main_file_or_none
    if main is None or main.source_markdown_path is None:
        return None
    provider = load_document_source_provider_catalog().get(document.source_provider)
    if provider and provider.registration.capabilities.get("suppress_pre_file_text_page_one"):
        return str(document.id)
    return None


def has_historical_page_one(record: Mapping[str, Any], text_document_id: str | None) -> bool:
    """Match the pre-0.12 writer's file-less page 1 on the owning text paper."""
    anchor = record.get("anchor")
    location = anchor if isinstance(anchor, Mapping) else record
    page = location.get("page_number", location.get("page"))
    return (
        type(page) is int and page == 1
        and text_document_id is not None
        and record.get("file_id") is None
        and record.get("document_id", text_document_id) == text_document_id
    )


def _display_source(
    record: dict[str, Any], text_document_id: str | None, sources: EvidenceSnapshot | None = None,
) -> dict[str, Any]:
    if not has_historical_page_one(record, text_document_id):
        return record
    if sources is not None and isinstance(identity := record.get("evidence_record_id"), str):
        # An object copy may omit the file ID carried by its linked source.
        source, _ = sources.resolve(identity)
        if source is None or not has_historical_page_one(source, text_document_id):
            return record
    anchor = record.get("anchor")
    result = dict(record)
    for key in ("page", "page_number", "page_label"):
        if key in result:
            result[key] = None
    if isinstance(anchor, dict):
        result["anchor"] = {**anchor, "page_number": None, "page_label": None}
    if isinstance(record.get("source_fragments"), list):
        result["source_fragments"] = [
            {k: v for k, v in fragment.items() if k != "page"}
            if isinstance(fragment, dict) and has_historical_page_one(fragment, text_document_id)
            else fragment
            for fragment in record["source_fragments"]
        ]
    return result


def display_evidence_record(
    record: dict[str, Any], text_document_id: str | None, *, sources: EvidenceSnapshot | None = None,
) -> dict[str, Any]:
    """Project each source with its own provenance, including sources replaced by later edits."""
    current = _display_source(record, text_document_id, sources)
    history = record.get("evidence_revision_history")
    if text_document_id is None or not isinstance(history, list):
        return current
    revisions = list(history)
    for index, entry in enumerate(history):
        previous = entry.get("previous_source") if isinstance(entry, dict) else None
        if isinstance(previous, dict):
            served = _display_source(previous, text_document_id)
            if served is not previous:
                revisions[index] = {**entry, "previous_source": served}
    return {**current, "evidence_revision_history": revisions}


def owned_historical_text_papers(
    db: Session | None, document_ids: Iterable[str | None], user_id: str | None,
) -> set[str]:
    """Read import provenance only for the caller's papers referenced by this result."""
    if not user_id:
        return set()
    ids = set()
    for value in document_ids:
        try:
            ids.add(UUID(str(value)))
        except ValueError:
            continue
    if not ids:
        return set()
    statement = select(PDFDocument).join(User, PDFDocument.user_id == User.id).where(
        PDFDocument.id.in_(ids), User.auth_sub == user_id,
        PDFDocument.document_kind == DOCUMENT_KIND_LIBRARY, PDFDocument.source_provider.is_not(None),
    )
    with (SessionLocal() if db is None else nullcontext(db)) as session:
        return {
            paper_id for paper in session.scalars(statement)
            if (paper_id := historical_text_paper(paper)) is not None
        }
