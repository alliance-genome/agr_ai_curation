"""API request/response schemas for Weaviate control panel."""

from datetime import datetime
from typing import List, Optional, Dict, Any
from enum import Enum
from pydantic import BaseModel, Field, ConfigDict

from .document import EmbeddingStatus
from .chunk import DocumentChunk


class SortOrder(str, Enum):
    """Sort direction options."""
    ASC = "asc"
    DESC = "desc"


class SortBy(str, Enum):
    """Fields available for sorting."""
    FILENAME = "filename"
    CREATION_DATE = "creationDate"
    FILE_SIZE = "fileSize"
    VECTOR_COUNT = "vectorCount"


class DocumentFilter(BaseModel):
    """Filter criteria for document list pagination."""

    search_term: Optional[str] = Field(default=None, description="Text search in filename/metadata")
    embedding_status: Optional[List[EmbeddingStatus]] = Field(default=None, description="Filter by status")
    date_from: Optional[datetime] = Field(default=None, description="Creation date start")
    date_to: Optional[datetime] = Field(default=None, description="Creation date end")
    min_vector_count: Optional[int] = Field(default=None, ge=0, description="Minimum vectors")
    max_vector_count: Optional[int] = Field(default=None, ge=0, description="Maximum vectors")

    @property
    def is_date_range_valid(self) -> bool:
        """Check if date range is valid."""
        if self.date_from and self.date_to:
            return self.date_from <= self.date_to
        return True

    @property
    def is_vector_range_valid(self) -> bool:
        """Check if vector count range is valid."""
        if self.min_vector_count and self.max_vector_count:
            return self.min_vector_count <= self.max_vector_count
        return True


class PaginationParams(BaseModel):
    """Pagination control for document lists."""

    page: int = Field(default=1, gt=0, description="Current page (1-indexed)")
    page_size: int = Field(default=20, ge=10, le=100, description="Items per page")
    sort_by: SortBy = Field(default=SortBy.CREATION_DATE, description="Field to sort by")
    sort_order: SortOrder = Field(default=SortOrder.DESC, description="Sort direction")


class DocumentListRequest(BaseModel):
    """Request for document list endpoint."""

    filters: Optional[DocumentFilter] = None
    pagination: PaginationParams = Field(default_factory=PaginationParams)


class PaginationInfo(BaseModel):
    """Pagination information for responses."""

    current_page: int
    total_pages: int
    total_items: int
    page_size: int


class DocumentListResponse(BaseModel):
    """Response for document list endpoint.

    Updated for T030: Returns contract-compliant flat structure.
    Contract: document_endpoints.yaml lines 60-72
    """

    documents: List[Dict[str, Any]]  # List of Document schema dicts
    total: int  # Total number of documents
    limit: int  # Page size (items per page)
    offset: int  # Number of items skipped


class DocumentSourceProvenance(BaseModel):
    """Compact non-secret provenance for provider-backed documents."""

    provider: Optional[str] = None
    provider_metadata: Optional[Dict[str, str | List[str]]] = None
    reference_id: Optional[str] = None
    reference_curie: Optional[str] = None
    source_file_id: Optional[str] = None
    pdf_artifact_id: Optional[str] = None
    converted_artifact_id: Optional[str] = None
    external_ids: Optional[Dict[str, str | List[str]]] = None
    source_md5: Optional[str] = None
    file_class: Optional[str] = None
    file_extension: Optional[str] = None
    artifact_status: Optional[str] = None
    import_status: Optional[str] = None
    imported_at: Optional[datetime] = None
    access_scope: Optional[str] = None
    access_group_ids: Optional[List[str]] = None
    viewer_mode: Optional[str] = None


class DocumentReferenceLinkSummary(BaseModel):
    """Curator-managed literature reference link for an uploaded document."""

    provider: str
    reference_curie: str
    reference_source: str = Field(default="curator_link")
    reference_title: Optional[str] = None
    external_ids: Optional[Dict[str, str | List[str]]] = None
    linked_at: datetime
    provider_supplement_count: int = Field(default=0, ge=0)


class DocumentSourceIdentifierResolveRequest(BaseModel):
    """Request to resolve identifiers against the configured document source."""

    identifiers: str = Field(
        ...,
        min_length=1,
        description="Comma- or newline-separated document-source identifiers",
    )


class DocumentSourceSupplementChoice(BaseModel):
    """One supplement the curator ticked for one identifier (interface I6)."""

    model_config = ConfigDict(extra="forbid")

    identifier: str = Field(..., min_length=1, description="The identifier exactly as in `identifiers`")
    provider_file_id: str = Field(..., min_length=1, description="The listing entry's provider file id")
    md5: Optional[str] = Field(None, description="The listing entry's md5")
    converted_md5: Optional[str] = Field(
        None, description="The listing entry's converted_md5; null for an unconverted file",
    )
    display_name: Optional[str] = Field(
        None,
        max_length=255,
        description="Optional client hint for the listing entry's display name; authoritative name is resolved from the provider listing",
    )


class DocumentSourceIdentifierImportRequest(DocumentSourceIdentifierResolveRequest):
    """Request to import papers from the configured document source."""

    supplements: List[DocumentSourceSupplementChoice] = Field(
        default_factory=list,
        description="Supplements to add to each imported paper once its main paper is ready",
    )


class DocumentSourceProviderConfiguration(BaseModel):
    """Configured non-secret document-source presentation for public UI use."""

    provider: Optional[str] = None
    import_enabled: bool
    presentation: Optional[Dict[str, str | List[str]]] = None
    import_batch_limit: Optional[int] = Field(default=None, ge=1)


class DocumentReferenceLookupResponse(BaseModel):
    """DB-first lookup result for a curator-owned document matching a reference."""

    found: bool
    reference: str
    normalized_reference: Optional[str] = None
    document_id: Optional[str] = None
    filename: Optional[str] = None
    title: Optional[str] = None
    status: Optional[str] = None


class DocumentSourceReferenceScopeWarning(BaseModel):
    """Non-blocking warning when a resolved reference is outside the caller's group scope."""

    code: str
    label: str
    message: str
    member_groups: List[str] = Field(default_factory=list)


class DocumentSourceIdentifierImportResult(BaseModel):
    """Per-identifier source import result."""

    identifier: str
    normalized_identifier: Optional[str] = None
    status: str
    message: str
    document_id: Optional[str] = None
    job_id: Optional[str] = None
    filename: Optional[str] = None
    error_code: Optional[str] = None
    existing_document_id: Optional[str] = None
    source_provenance: Optional[DocumentSourceProvenance] = None
    scope_warning: Optional[DocumentSourceReferenceScopeWarning] = None


class DocumentSourceIdentifierImportResponse(BaseModel):
    """Batch source import response with partial-success accounting."""

    results: List[DocumentSourceIdentifierImportResult]
    requested_count: int = Field(..., ge=0)
    imported_count: int = Field(..., ge=0)
    duplicate_count: int = Field(..., ge=0)
    error_count: int = Field(..., ge=0)


class ChunkListResponse(BaseModel):
    """Response for chunks endpoint."""

    chunks: List[DocumentChunk]
    pagination: PaginationInfo
    document_id: str


class OperationResult(BaseModel):
    """Result of document operations."""

    success: bool
    message: str
    document_id: Optional[str] = None
    operation: Optional[str] = None
    error: Optional[Dict[str, str]] = None

    @classmethod
    def success_result(cls, message: str, document_id: Optional[str] = None) -> 'OperationResult':
        """Create a success result."""
        return cls(success=True, message=message, document_id=document_id)

    @classmethod
    def error_result(cls, message: str, error_code: str, details: str) -> 'OperationResult':
        """Create an error result."""
        return cls(
            success=False,
            message=message,
            error={'code': error_code, 'details': details}
        )


class EmbeddingConfiguration(BaseModel):
    """Configuration for embedding model selection."""

    model_config = ConfigDict(use_enum_values=True)

    model_provider: str = Field(..., description="Provider of embedding model")
    model_name: str = Field(..., description="Specific model identifier")
    dimensions: int = Field(..., gt=0, description="Vector dimensions")
    batch_size: int = Field(default=10, ge=1, le=100, description="Batch size for operations")


class WeaviateSettings(BaseModel):
    """Database-level configuration settings."""

    collection_name: str
    schema_version: str
    replication_factor: int = Field(default=1, gt=0)
    consistency: str = Field(default="eventual")
    vector_index_type: str = Field(default="hnsw")


class AvailableModel(BaseModel):
    """Available embedding model."""

    name: str
    dimensions: int


class AvailableModelsResponse(BaseModel):
    """Response for available models endpoint."""

    provider: str
    models: List[AvailableModel]


class SettingsResponse(BaseModel):
    """Response for settings endpoints."""

    embedding: EmbeddingConfiguration
    database: WeaviateSettings
    available_models: List[AvailableModelsResponse]


class ReembedRequest(BaseModel):
    """Request for document re-embedding."""

    embedding_config: Optional[EmbeddingConfiguration] = None
    batch_size: int = Field(default=10, ge=1, le=100)


# The legacy rich detail response family was removed after ALL-789; this flat
# response is the canonical document detail contract.
class DocumentResponse(BaseModel):
    """Response schema for document operations (upload, get).

    Matches the Document schema from document_endpoints.yaml contract.
    Requirements: FR-014, FR-016 - Include ownership metadata in all document responses.
    """

    document_id: str = Field(..., description="Unique document identifier")
    job_id: Optional[str] = Field(None, description="Background processing job ID")
    user_id: int = Field(..., description="Owner user ID from PostgreSQL users table")
    filename: str = Field(..., description="Current source PDF filename")
    title: Optional[str] = Field(None, description="User-defined display title")
    status: str = Field(..., description="Processing status (PENDING, PROCESSING, COMPLETED, FAILED)")
    upload_timestamp: datetime = Field(..., description="When document was uploaded")
    processing_started_at: Optional[datetime] = Field(None, description="When processing began")
    processing_completed_at: Optional[datetime] = Field(None, description="When processing completed")
    file_size_bytes: Optional[int] = Field(
        ..., description="Main file size in bytes; none for a paper without a main file"
    )
    weaviate_tenant: str = Field(..., description="Weaviate tenant name (user_id with underscores)")
    chunk_count: Optional[int] = Field(None, description="Number of chunks created")
    ready_file_count: Optional[int] = Field(
        None,
        description=(
            "How many of the paper's files are ready (main file included); set on the Library list "
            "and document details. Upload and import answers leave it unset."
        ),
    )
    error_message: Optional[str] = Field(None, description="Error message if processing failed")
    source_provenance: Optional[DocumentSourceProvenance] = Field(
        default=None,
        description="Non-secret upstream document-source provenance",
    )
    reference_link: Optional[DocumentReferenceLinkSummary] = Field(
        default=None,
        description="Curator-managed literature reference link for an uploaded document",
    )
