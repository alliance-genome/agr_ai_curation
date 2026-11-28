"""Display-time page projection for pre-file evidence on provider-text main papers."""

from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.lib.packages.document_source_provider_loader import load_document_source_provider_catalog
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import DOCUMENT_KIND_LIBRARY, PDFDocument
from src.models.sql.user import User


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


def pre_file_text_evidence(record: Mapping[str, Any], text_document_id: str | None) -> bool:
    """The pre-0.12 writer had no file ID. A supplied document must match the owning paper."""
    return (
        text_document_id is not None
        and record.get("file_id") is None
        and record.get("document_id", text_document_id) == text_document_id
    )


def display_evidence_record(record: dict[str, Any], text_document_id: str | None) -> dict[str, Any]:
    """Remove the synthetic page from a served record and its source fragments."""
    if not pre_file_text_evidence(record, text_document_id):
        return record
    anchor = record.get("anchor")
    location = anchor if isinstance(anchor, dict) else record
    page = location.get("page_number", location.get("page"))
    if type(page) is not int or page != 1:
        return record

    result = dict(record)
    for key in ("page", "page_number", "page_label"):
        if key in result:
            result[key] = None
    if isinstance(anchor, dict):
        result["anchor"] = {**anchor, "page_number": None, "page_label": None}
    if isinstance(record.get("source_fragments"), list):
        result["source_fragments"] = [
            {k: v for k, v in fragment.items() if k != "page"}
            if isinstance(fragment, dict) and fragment.get("page") == 1
            and pre_file_text_evidence(fragment, text_document_id)
            else fragment
            for fragment in record["source_fragments"]
        ]
    return result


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
