"""Pydantic schemas for batch processing API."""
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.models.sql.batch import BatchStatus, BatchDocumentStatus
from src.schemas.curation_workspace import ExtractionFileRead
from src.schemas.viewer_files import PendingSupplementRef

MAX_BATCH_DOCUMENTS = 10


class BatchDocumentInput(BaseModel):
    """Per-document input and explicit ready-file selection for a batch."""

    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    selected_file_ids: List[UUID]


class BatchCreateRequest(BaseModel):
    """Request to create and start a new batch."""

    model_config = ConfigDict(extra="forbid")

    flow_id: UUID
    documents: List[BatchDocumentInput] = Field(
        ..., min_length=1, max_length=MAX_BATCH_DOCUMENTS
    )
    send_to_curation: bool = False


class BatchResultFile(BaseModel):
    """One formatter artifact produced for a batch document."""

    file_id: str = Field(..., min_length=1)
    filename: str = Field(..., min_length=1)
    download_url: str = Field(..., min_length=1)
    format: Optional[str] = None
    formatter_node_id: Optional[str] = None
    source_node_id: Optional[str] = None
    source_node_ids: List[str] = Field(default_factory=list)
    formatter_label: Optional[str] = None
    source_label: Optional[str] = None
    source_labels: List[str] = Field(default_factory=list)
    source_extraction_result_ids: List[str] = Field(default_factory=list)
    source_keys: List[str] = Field(default_factory=list)
    source_envelope_ids: List[str] = Field(default_factory=list)
    # Records the review set aside in this file's sources (ALL-1561); None when none.
    set_aside: Optional["BatchFileSetAside"] = None


class BatchFileSetAside(BaseModel):
    """Set-aside records of a file's sources: in the file, or left out of it."""

    model_config = ConfigDict(extra="forbid")

    included: int = Field(..., ge=0)
    left_out: int = Field(..., ge=0)
    included_keys: list[str] | None = Field(default=None, exclude_if=lambda keys: keys is None)


BatchResultFile.model_rebuild()


class BatchOutputBranch(BaseModel):
    """Durable outcome for one configured output attachment."""

    edge_id: Optional[str] = None
    sources: List[Dict[str, str]] = Field(default_factory=list)
    source_node_id: str
    source_node_ids: List[str] = Field(default_factory=list)
    output_node_id: str
    agent_id: Optional[str] = None
    formatter_label: Optional[str] = None
    source_label: Optional[str] = None
    source_labels: List[str] = Field(default_factory=list)
    status: Literal["completed", "missing"]
    output: Optional[dict[str, Any]] = None
    failure_reason: Optional[str] = None


class BatchDocumentResponse(BaseModel):
    """Per-document status in a batch."""
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    document_id: UUID
    document_title: Optional[str] = None  # Populated from Weaviate lookup
    position: int
    status: BatchDocumentStatus
    selected_file_ids: Optional[List[str]] = None
    files_read: Optional[List[ExtractionFileRead]] = None
    pending_supplements: List[PendingSupplementRef] = Field(default_factory=list)
    extraction_pending_supplements: List[PendingSupplementRef] = Field(default_factory=list)
    skip_reason: Optional[str] = None
    result_files: List[BatchResultFile] = Field(default_factory=list)
    output_status: Optional[Literal["complete", "partial", "none", "failed"]] = None
    output_branches: List[BatchOutputBranch] = Field(default_factory=list)
    review_session_ids: Optional[List[str]] = None
    adapter_keys: List[str] = Field(default_factory=list)
    extraction_result_ids: List[str] = Field(default_factory=list)
    extraction_result_refs: List[Dict[str, Any]] = Field(default_factory=list)
    flow_run_id: Optional[str] = None
    origin_session_id: Optional[str] = None
    review_details: Optional[dict] = None
    error_message: Optional[str] = None
    processing_time_ms: Optional[int] = None
    processed_at: Optional[datetime] = None


class BatchSummary(BaseModel):
    """Column-only batch status, counters, timestamps, and nullable flow name."""
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    flow_id: UUID
    flow_name: Optional[str] = None  # Populated from flow lookup
    status: BatchStatus
    total_documents: int
    completed_documents: int
    failed_documents: int
    skipped_documents: int = 0
    review_pending_documents: int = 0
    review_exhausted_documents: int = 0
    interrupted_documents: int = 0
    send_to_curation: bool = False
    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


class BatchResponse(BatchSummary):
    """Full detail, loaded only on demand."""

    documents: List[BatchDocumentResponse] = Field(default_factory=list)


class BatchListResponse(BaseModel):
    """List of batches for history view."""
    batches: List[BatchSummary]
    total: int
    next_cursor: Optional[str] = None


class BatchTerminalResponse(BaseModel):
    batches: List[BatchSummary]
    window_start: datetime
    window_end: datetime
    next_cursor: Optional[str] = None
    coverage: Literal["recent_window", "reset"]


class BatchLookupRequest(BaseModel):
    ids: List[UUID]


class BatchLookupResponse(BaseModel):
    batches: List[BatchSummary]
    unavailable_ids: List[UUID]


class BatchValidationResponse(BaseModel):
    """Flow validation result for batch compatibility."""
    valid: bool
    errors: List[str] = []
    # Codes of steps the flow policy refuses (the same codes a flow save returns).
    error_codes: List[str] = []
    has_file_output: bool = False
    has_curation_handoff: bool = False


class BatchCurationSessionsRequest(BaseModel):
    """Request to prepare Review & Curate sessions for completed batch papers."""

    model_config = ConfigDict(extra="forbid")

    document_ids: Optional[List[UUID]] = Field(default=None, min_length=1)


class BatchDocumentCurationSessionResult(BaseModel):
    """Per-document result from preparing Review & Curate sessions for a batch."""

    batch_document_id: UUID
    document_id: UUID
    status: Literal["created", "reused", "skipped", "failed"]
    review_session_ids: List[str] = Field(default_factory=list)
    adapter_keys: List[str] = Field(default_factory=list)
    reason: Optional[str] = None
    error_code: Optional[str] = None


class BatchCurationSessionsResponse(BaseModel):
    """Summary of post-batch Review & Curate session preparation."""

    batch_id: UUID
    flow_run_id: str
    prepared_session_ids: List[str] = Field(default_factory=list)
    created_count: int = 0
    reused_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    documents: List[BatchDocumentCurationSessionResult] = Field(default_factory=list)
