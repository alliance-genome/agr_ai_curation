"""Prepare for Curation stops for a result that quotes a file removed from its paper (ALL-1460, P10b, Q2).

Every evidence record written since 0.12.0 names the paper file it quotes
(``file_id``). Before a result's envelopes become a review session, each such id
must still be a ready file of the paper. The check is structural: it collects the
ids from the envelope's evidence sources and compares them with the
paper's file rows; it never reads the quoted text. Records saved before files were
recorded carry no ``file_id`` and pass, as before.

The quoted file rows are locked ``FOR SHARE`` until the preparation's transaction
ends, so a file removal (which takes the row ``FOR UPDATE``) and a preparation are
ordered: a removal that runs first leaves the preparation refused; a preparation
that runs first attaches its envelopes to the session, and the removal then finds
the session quoting the file and refuses.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.models.sql.pdf_document import FILE_STATUS_READY, PDFDocumentFile

RESULT_QUOTES_REMOVED_FILE = "result_quotes_removed_file"
# The exception's own text, for logs: routes send only the code, and a flow or batch
# shows ``curator_errors``' message for it. No model reads it. Approved wording
# (Card 8, 24 Nov 2026).
_MESSAGE = "This result quotes a file that was removed from the paper. Run the extraction again to review it."


class ResultQuotesRemovedFile(ValueError):
    """A result's evidence names a file that is no longer a ready file of its paper."""

    code = RESULT_QUOTES_REMOVED_FILE

    def __init__(self) -> None:
        super().__init__(_MESSAGE)


# The evidence registries read by candidate_evidence_records, including saved
# object copies. "*" is one array element. Package dictionaries are never searched.
_RECORD_PATHS = (
    ("metadata", "evidence_records", "*"),
    ("metadata", "extraction_metadata", "evidence_records", "*"),
    ("extracted_objects", "*", "payload", "evidence_records", "*"),
    ("extracted_objects", "*", "metadata", "evidence_records", "*"),
    ("extracted_objects", "*", "metadata", "extraction_metadata", "evidence_records", "*"),
)
_FILE_PATHS = tuple(
    record + source + locator
    for record in _RECORD_PATHS
    for source in ((), ("evidence_revision_history", "*", "previous_source"))
    for locator in (("file_id",), ("source_fragments", "*", "file_id"))
)


def _values_at_path(node: Any, path: tuple[str, ...]) -> Iterator[Any]:
    if not path:
        yield node
    elif path[0] == "*":
        if isinstance(node, list):
            for item in node:
                yield from _values_at_path(item, path[1:])
    elif isinstance(node, dict) and path[0] in node:
        yield from _values_at_path(node[path[0]], path[1:])


def quoted_file_ids(envelope_json: Any) -> set[str]:
    """File IDs on canonical evidence sources and their fragments."""
    return {
        value for path in _FILE_PATHS for value in _values_at_path(envelope_json, path)
        if isinstance(value, str) and value
    }


def quoted_file_patterns(file_id: UUID) -> Iterator[dict[str, Any]]:
    """Exact JSONB containment patterns for the same locations checked during Prepare."""
    for path in _FILE_PATHS:
        pattern: Any = str(file_id)
        for key in reversed(path):
            pattern = [pattern] if key == "*" else {key: pattern}
        yield pattern


def require_quoted_files_ready(db: Session, *, document_id: str, envelope_jsons: Iterable[Any]) -> None:
    """Refuse with ``ResultQuotesRemovedFile`` unless every quoted file is a ready file of the paper."""

    quoted: set[str] = set()
    for envelope_json in envelope_jsons:
        quoted |= quoted_file_ids(envelope_json)
    if not quoted:
        return
    try:
        ids = {UUID(value) for value in quoted}
    except ValueError:
        raise ResultQuotesRemovedFile() from None
    rows = db.scalars(
        select(PDFDocumentFile)
        .where(PDFDocumentFile.id.in_(ids))
        .with_for_update(read=True)
    ).all()
    ready = {
        row.id for row in rows
        if str(row.document_id) == str(document_id) and row.status == FILE_STATUS_READY
    }
    if ready != ids:
        raise ResultQuotesRemovedFile()
