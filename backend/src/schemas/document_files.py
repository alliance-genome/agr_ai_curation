"""Request and response shapes for adding and uploading supplementary paper files."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.pdf_jobs import PdfJobResponse
from src.schemas.viewer_files import ViewerFileRef


class ChosenFileRequest(BaseModel):
    """One file the curator chose, as the paper's file listing showed it."""

    model_config = ConfigDict(extra="forbid")

    # The original's provider file id (the listing's ``provider_file_id``).
    provider_file_id: str = Field(min_length=1, max_length=64)
    # The original's MD5 and the converted text's MD5, as listed; a change since is refused per file.
    md5: str | None = Field(default=None, max_length=64)
    converted_md5: str | None = Field(min_length=1, max_length=64)


class AddFilesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # An empty list is refused by the add with the typed code ``no_files_chosen``.
    files: list[ChosenFileRequest]


class ProviderSupplementUploadOption(BaseModel):
    """Whether and how the configured upstream document source accepts supplement uploads."""

    model_config = ConfigDict(extra="forbid")

    supported: bool
    available: bool
    provider: str | None = None
    provider_short_label: str | None = None
    provider_display_label: str | None = None
    reference_curie: str | None = None
    reference_source: str | None = None
    eligible_groups: list[str] = Field(default_factory=list)
    default_group: str | None = None
    default_checked: bool = False
    unavailable_reason: str | None = None


class SupplementUploadOptionsResponse(BaseModel):
    """Server-computed upload eligibility, format rules, and limits for one owned paper."""

    model_config = ConfigDict(extra="forbid")

    document_id: str
    can_upload: bool
    upload_disabled_reason: str | None = None
    allowed_extensions: list[str]
    rejected_legacy_extensions: list[str]
    max_files_per_paper: int
    current_file_count: int
    remaining_file_slots: int
    max_pdf_bytes: int
    max_upload_bytes: int
    provider_upload: ProviderSupplementUploadOption


class SupplementUploadResponse(BaseModel):
    """Result of uploading a manual supplement onto a completed paper."""

    model_config = ConfigDict(extra="forbid")

    document_id: str
    status: Literal["ready", "processing"]
    filename: str
    conversion_source: Literal["local_markdown", "local_pdfx", "provider_conversion"]
    saved_to_provider: bool
    provider: str | None = None
    provider_file_id: str | None = None
    file: ViewerFileRef | None = None
    job_id: str | None = None
    job: PdfJobResponse | None = None
    warnings: list[str] = Field(default_factory=list)
