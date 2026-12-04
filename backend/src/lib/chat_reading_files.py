"""Per-session Reading file selection resolution, validation, and reconciliation (KANBAN-2132).

A chat session's Reading state is either:
- Default (``reading_customized=False``): reads all ready files of the active
  paper (including newly added supplements) under ``ReadingScope.ALL_READY_FILES``.
- Customized (``reading_customized=True`` bound to ``reading_document_id``):
  reads only the explicit ``PDFDocumentFile.id`` subset (reconciled against
  currently ready files in tab order) under ``SelectedFilesScope``. An explicit
  empty selection (``[]``) — or a customized selection whose ticked files were
  all removed — is preserved as ``customized=True, file_ids=()`` and rejected
  with HTTP 400 on chat or single-paper flow execution rather than silently
  falling back to reading all files.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.lib.chat_history_repository import ChatSessionRecord
from src.lib.chat_transcript import READING_CHANGED_MESSAGE_TYPE
from src.lib.document_files.readable import ReadingScope, SelectedFilesScope
from src.models.sql.pdf_document import (
    DOCUMENT_KIND_LIBRARY,
    FILE_STATUS_READY,
    PDFDocument,
    PDFDocumentFile,
)
from src.models.sql.user import User

EMPTY_READING_SELECTION_ERROR_DETAIL = (
    "No files are selected in Reading for this paper. "
    "Select at least one file in the Reading menu before sending a message or running a flow."
)


@dataclass(frozen=True, slots=True)
class ReadyPaperFile:
    """One ready PDFDocumentFile row eligible for Reading selection."""

    file_id: str
    display_name: str
    role: str


@dataclass(frozen=True, slots=True)
class ResolvedSessionReading:
    """Reconciled Reading state for a chat session against one active document."""

    document_id: UUID | None
    customized: bool
    file_ids: tuple[str, ...] | None
    scope: ReadingScope | SelectedFilesScope
    removed_file_ids: tuple[str, ...] = ()

    @property
    def is_empty_selection(self) -> bool:
        """True when a customized selection for an active paper leaves zero ready files."""

        return self.document_id is not None and self.customized and not self.file_ids


def list_ready_paper_files(
    db: Session,
    *,
    document_id: UUID,
    user_auth_sub: str,
) -> list[ReadyPaperFile]:
    """Return all ready files of one user-owned paper in canonical tab order."""

    rows = db.execute(
        select(
            PDFDocumentFile.id,
            PDFDocumentFile.display_name,
            PDFDocumentFile.role,
        )
        .join(PDFDocument, PDFDocument.id == PDFDocumentFile.document_id)
        .join(User, User.id == PDFDocument.user_id)
        .where(
            PDFDocumentFile.document_id == document_id,
            PDFDocumentFile.status == FILE_STATUS_READY,
            PDFDocument.document_kind == DOCUMENT_KIND_LIBRARY,
            User.auth_sub == user_auth_sub,
        )
        .order_by(PDFDocumentFile.tab_order.asc(), PDFDocumentFile.id.asc())
    ).all()
    return [
        ReadyPaperFile(
            file_id=str(row.id),
            display_name=row.display_name,
            role=row.role,
        )
        for row in rows
    ]


def list_ready_file_ids_by_document(
    db: Session,
    *,
    document_ids: Iterable[UUID],
    user_auth_sub: str,
) -> dict[UUID, list[str]]:
    """Batch-load ordered ready file IDs for a set of user-owned papers in one query."""

    unique_doc_ids = list({doc_id for doc_id in document_ids if doc_id is not None})
    if not unique_doc_ids:
        return {}

    rows = db.execute(
        select(PDFDocumentFile.document_id, PDFDocumentFile.id)
        .join(PDFDocument, PDFDocument.id == PDFDocumentFile.document_id)
        .join(User, User.id == PDFDocument.user_id)
        .where(
            PDFDocumentFile.document_id.in_(unique_doc_ids),
            PDFDocumentFile.status == FILE_STATUS_READY,
            PDFDocument.document_kind == DOCUMENT_KIND_LIBRARY,
            User.auth_sub == user_auth_sub,
        )
        .order_by(
            PDFDocumentFile.document_id.asc(),
            PDFDocumentFile.tab_order.asc(),
            PDFDocumentFile.id.asc(),
        )
    ).all()

    by_document: dict[UUID, list[str]] = defaultdict(list)
    for row in rows:
        by_document[row.document_id].append(str(row.id))
    return dict(by_document)


def resolve_session_reading(
    db: Session,
    *,
    session: ChatSessionRecord,
    document_id: UUID | None,
    user_auth_sub: str,
    ready_ids_by_document: Mapping[UUID, Sequence[str]] | None = None,
) -> ResolvedSessionReading:
    """Resolve and reconcile a session's Reading selection for ``document_id``."""

    if document_id is None:
        return ResolvedSessionReading(
            document_id=None,
            customized=False,
            file_ids=None,
            scope=ReadingScope.ALL_READY_FILES,
        )

    if not session.reading_customized or session.reading_document_id != document_id:
        return ResolvedSessionReading(
            document_id=document_id,
            customized=False,
            file_ids=None,
            scope=ReadingScope.ALL_READY_FILES,
        )

    stored_ids = tuple(str(file_id) for file_id in (session.reading_file_ids or ()))
    if not stored_ids:
        return ResolvedSessionReading(
            document_id=document_id,
            customized=True,
            file_ids=(),
            scope=SelectedFilesScope(str(document_id), frozenset()),
        )

    if ready_ids_by_document is not None:
        ready_ids = list(ready_ids_by_document.get(document_id, ()))
    else:
        ready_ids = [
            item.file_id
            for item in list_ready_paper_files(
                db,
                document_id=document_id,
                user_auth_sub=user_auth_sub,
            )
        ]

    stored_set = set(stored_ids)
    reconciled_ids = tuple(file_id for file_id in ready_ids if file_id in stored_set)
    reconciled_set = set(reconciled_ids)
    removed_ids = tuple(file_id for file_id in stored_ids if file_id not in reconciled_set)

    return ResolvedSessionReading(
        document_id=document_id,
        customized=True,
        file_ids=reconciled_ids,
        scope=SelectedFilesScope(str(document_id), frozenset(reconciled_ids)),
        removed_file_ids=removed_ids,
    )


def reconcile_session_reading_summary(
    db: Session,
    *,
    session: ChatSessionRecord,
    user_auth_sub: str,
    ready_ids_by_document: Mapping[UUID, Sequence[str]] | None = None,
) -> tuple[bool, str | None, list[str] | None]:
    """Return reconciled ``(reading_customized, reading_document_id, reading_file_ids)``."""

    resolved = resolve_session_reading(
        db,
        session=session,
        document_id=session.active_document_id,
        user_auth_sub=user_auth_sub,
        ready_ids_by_document=ready_ids_by_document,
    )
    if not resolved.customized or resolved.document_id is None:
        return False, None, None
    return True, str(resolved.document_id), list(resolved.file_ids or ())


def validate_and_order_selected_file_ids(
    db: Session,
    *,
    document_id: UUID,
    user_auth_sub: str,
    requested_file_ids: Sequence[str],
) -> list[ReadyPaperFile]:
    """Validate submitted file IDs belong to the paper and are ready, ordered by tab_order.

    Raises ``ValueError`` if any ID is malformed, does not belong to the user's
    paper, or is not in ``status == 'ready'``. Empty lists are explicitly valid.
    """

    parsed_ids: list[UUID] = []
    seen: set[UUID] = set()
    for raw_id in requested_file_ids:
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValueError("Invalid file_id in reading_file_ids")
        try:
            parsed = UUID(raw_id.strip())
        except ValueError as exc:
            raise ValueError("Invalid file_id in reading_file_ids") from exc
        if parsed not in seen:
            seen.add(parsed)
            parsed_ids.append(parsed)

    if not parsed_ids:
        return []

    rows = db.execute(
        select(
            PDFDocumentFile.id,
            PDFDocumentFile.display_name,
            PDFDocumentFile.role,
        )
        .join(PDFDocument, PDFDocument.id == PDFDocumentFile.document_id)
        .join(User, User.id == PDFDocument.user_id)
        .where(
            PDFDocumentFile.document_id == document_id,
            PDFDocumentFile.id.in_(parsed_ids),
            PDFDocumentFile.status == FILE_STATUS_READY,
            PDFDocument.document_kind == DOCUMENT_KIND_LIBRARY,
            User.auth_sub == user_auth_sub,
        )
        .order_by(PDFDocumentFile.tab_order.asc(), PDFDocumentFile.id.asc())
    ).all()

    if len(rows) != len(parsed_ids):
        raise ValueError(
            "All selected reading files must be ready files belonging to the session's active document"
        )

    return [
        ReadyPaperFile(
            file_id=str(row.id),
            display_name=row.display_name,
            role=row.role,
        )
        for row in rows
    ]


def build_reading_changed_notice(
    *,
    document_id: UUID | None,
    reading_customized: bool,
    selected_files: Sequence[ReadyPaperFile],
) -> tuple[str, dict[str, Any]]:
    """Build non-LLM transcript notice content and payload for mid-chat Reading changes."""

    if not reading_customized:
        content = "Now reading: All ready files"
        reading_file_ids: list[str] | None = None
        files_payload: list[dict[str, str]] = []
    elif not selected_files:
        content = "Now reading: Nothing selected"
        reading_file_ids = []
        files_payload = []
    else:
        content = "Now reading: " + ", ".join(item.display_name for item in selected_files)
        reading_file_ids = [item.file_id for item in selected_files]
        files_payload = [
            {
                "file_id": item.file_id,
                "display_name": item.display_name,
                "role": item.role,
            }
            for item in selected_files
        ]

    payload: dict[str, Any] = {
        "document_id": str(document_id) if document_id is not None else None,
        "reading_customized": reading_customized,
        "reading_file_ids": reading_file_ids,
        "files": files_payload,
    }
    return content, payload


__all__ = [
    "EMPTY_READING_SELECTION_ERROR_DETAIL",
    "READING_CHANGED_MESSAGE_TYPE",
    "ReadyPaperFile",
    "ResolvedSessionReading",
    "build_reading_changed_notice",
    "list_ready_file_ids_by_document",
    "list_ready_paper_files",
    "reconcile_session_reading_summary",
    "resolve_session_reading",
    "validate_and_order_selected_file_ids",
]
