"""Viewer contracts for a paper's files: one entry per file and a text file's display blocks."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

_FILE_URL_PATTERN = r"^/api/pdf-viewer/documents/[0-9a-f-]+/files/[0-9a-f-]+/{route}$"


class ViewerFileRef(BaseModel):
    """One file of a paper as the viewer shows it, in tab order."""

    model_config = ConfigDict(extra="forbid")

    file_id: UUID = Field(description="The file's id (pdf_document_files.id)")
    role: Literal["main", "supplement"]
    display_name: str
    display_mode: Literal["local_pdf", "provider_pdf_proxy", "text"]
    status: Literal["pending", "ready", "failed"]
    tab_order: int = Field(ge=0)
    page_count: int | None = Field(
        ge=1,
        description="Pages of a ready PDF file; none for a text file or a file that is not ready",
    )
    content_url: str | None = Field(
        pattern=_FILE_URL_PATTERN.format(route="content"),
        description="The file's PDF bytes; only for a ready file shown as a PDF",
    )
    download_url: str | None = Field(
        pattern=r"^/api/weaviate/documents/[0-9a-f-]+/files/[0-9a-f-]+/download$",
        description="Attachment URL for a ready local PDF or converted Markdown file",
    )
    text_url: str | None = Field(
        pattern=_FILE_URL_PATTERN.format(route="text"),
        description="The file's display blocks; only for a ready text file",
    )


class PendingSupplementRef(BaseModel):
    """One supplemental file that is not readable yet (queued, converting, paused, or adding)."""

    model_config = ConfigDict(extra="forbid")

    pending_key: str | None = Field(
        default=None,
        description="Opaque document-scoped key for lossless deduplication across status transitions",
    )
    display_name: str | None = Field(
        default=None,
        description="Human-readable file name when known; null when unnamed",
    )
    state: Literal["queued", "waiting", "adding", "paused"] = Field(
        description="Current pending state of the supplemental file",
    )
    pause_reason: Literal["auth_expired", "backend_restart"] | None = Field(
        default=None,
        description="Why a paused supplement wait needs curator resume, when state is paused",
    )


class DisplayTableRow(BaseModel):
    """One table row: its exact stored line and its cells."""

    model_config = ConfigDict(extra="forbid")

    line: str = Field(description="The row exactly as stored in the file's pieces")
    cells: list[str] = Field(description="The row's cells, escapes undone, empty cells kept")
    is_header: bool


class DisplayBlock(BaseModel):
    """One block of a text file, holding its text exactly as it was cut into pieces."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["heading", "paragraph", "list_item", "code", "table"]
    text: str = Field(
        description=(
            "The element's text as stored before cutting; for a table, its lines "
            "(separator line included) joined by line breaks"
        )
    )
    level: int | None = Field(ge=1, description="A heading's depth in the file's own heading structure")
    section_title: str | None = Field(description="The section title its pieces carry")
    parent_section: str | None = Field(description="The top-level section its pieces carry")
    subsection: str | None = Field(description="The subsection its pieces carry")
    section_path: list[str] = Field(description="The section path its pieces carry")
    rows: list[DisplayTableRow] | None = Field(description="A table's rows; none otherwise")
