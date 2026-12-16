"""Provider-neutral document source contracts."""

from .models import (
    DocumentSourceConfigError,
    DocumentSourceError,
    DocumentSourceHealth,
    DocumentSourceIngestionError,
    DocumentSourceMarkdownValidationError,
    DocumentSourceMarkdownValidatorUnavailable,
    DocumentSourceProvider,
    ProviderBearerKind,
    ReferenceScopeWarningDocumentSourceProvider,
    SourceAccessPolicy,
    SourceAccessScope,
    SourceArtifact,
    SourceArtifactFormat,
    SupplementFileCategory,
    SourceArtifactRole,
    SourceArtifactStatus,
    SourceReference,
    SourceReferenceScopeWarning,
    ViewerMode,
)
from .access import (
    DocumentSourceRequestContext,
    build_document_source_request_context,
)
from .health import check_configured_document_source_health
from .provenance import (
    build_document_source_provenance,
    find_existing_document_by_source,
    find_owned_document_by_reference,
    sanitize_document_source_provenance,
)
from .registry import get_configured_document_source_provider

__all__ = [
    "DocumentSourceRequestContext",
    "DocumentSourceConfigError",
    "DocumentSourceError",
    "DocumentSourceHealth",
    "DocumentSourceIngestionError",
    "DocumentSourceMarkdownValidationError",
    "DocumentSourceMarkdownValidatorUnavailable",
    "DocumentSourceProvider",
    "ProviderBearerKind",
    "ReferenceScopeWarningDocumentSourceProvider",
    "SourceAccessPolicy",
    "SourceAccessScope",
    "SourceArtifact",
    "SourceArtifactFormat",
    "SupplementFileCategory",
    "SourceArtifactRole",
    "SourceArtifactStatus",
    "SourceReference",
    "SourceReferenceScopeWarning",
    "ViewerMode",
    "build_document_source_request_context",
    "check_configured_document_source_health",
    "build_document_source_provenance",
    "find_existing_document_by_source",
    "find_owned_document_by_reference",
    "sanitize_document_source_provenance",
    "get_configured_document_source_provider",
]
