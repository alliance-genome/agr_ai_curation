"""Pydantic schemas for PDF processing job APIs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator


# Allowed keys under ``PdfJobResponse.metadata["document_source"]``.
# Provider conversion payloads are reference-wide and can include file names,
# classes, and errors for files belonging to other groups; keeping an explicit
# allowlist here enforces aggregate-only metadata at the response boundary
# (historical job metadata and copied failure text are scrubbed by Alembic
# revision ``e1343a1b2c3d``; ALL-1343).
ALLOWED_DOCUMENT_SOURCE_METADATA_KEYS = frozenset(
    {
        "provider",
        "conversion_status",
        "conversion_job_id",
        "converted_markdown_status",
        "text_source",
    }
)


def sanitize_pdf_job_metadata(metadata: Any) -> Any:
    """Strip per-file provider conversion details from curator-visible job metadata."""
    if not isinstance(metadata, Mapping):
        return metadata
    sanitized = dict(metadata)
    for key in ("uploaded_supplement", "selection_checksums", "wait_attempt", "spool_cleanup_pending"):
        sanitized.pop(key, None)
    raw_document_source = sanitized.get("document_source")
    if not isinstance(raw_document_source, Mapping):
        return sanitized
    sanitized_document_source = {
        str(key): value
        for key, value in raw_document_source.items()
        if str(key) in ALLOWED_DOCUMENT_SOURCE_METADATA_KEYS
    }
    sanitized["document_source"] = sanitized_document_source
    return sanitized


class PdfJobResponse(BaseModel):
    """Public API representation of a background PDF processing job."""

    job_id: str
    document_id: str
    user_id: int
    filename: Optional[str] = None
    status: str
    current_stage: Optional[str] = None
    progress_percentage: int = Field(default=0, ge=0, le=100)
    message: Optional[str] = None
    process_id: Optional[str] = None
    cancel_requested: bool = False
    error_message: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    created_at: datetime
    started_at: Optional[datetime] = None
    updated_at: datetime
    completed_at: Optional[datetime] = None

    @field_validator("metadata", mode="before")
    @classmethod
    def _sanitize_metadata(cls, value: Any) -> Any:
        return sanitize_pdf_job_metadata(value)


class PdfJobListResponse(BaseModel):
    """Paginated PDF job list response."""

    jobs: List[PdfJobResponse]
    total: int
    limit: int
    offset: int


class CancelPdfJobResponse(BaseModel):
    """Cancel-request API response."""

    success: bool = True
    message: str
    job: PdfJobResponse


class PdfJobsStreamPayload(BaseModel):
    """Server-sent event payload for PDF jobs stream."""

    timestamp: datetime
    jobs: List[PdfJobResponse]
