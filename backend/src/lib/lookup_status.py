"""Shared lookup status constants for validation and tool result metadata."""

LOOKUP_STATUS_SUCCESS = "success"
LOOKUP_STATUS_NOT_FOUND = "not_found"
LOOKUP_STATUS_AMBIGUOUS = "ambiguous"
LOOKUP_STATUS_TRANSIENT = "transient"
LOOKUP_STATUS_BLOCKED = "blocked"
LOOKUP_STATUS_UNDER_DEVELOPMENT = "under_development"

# Operational reasons for a blocked lookup, independent of the lookup status.
LOOKUP_PROVIDER_MAPPING_FAILED = "lookup_provider_mapping_failed"
LOOKUP_CLIENT_INITIALIZATION_FAILED = "lookup_client_initialization_failed"


__all__ = [
    "LOOKUP_STATUS_SUCCESS",
    "LOOKUP_STATUS_NOT_FOUND",
    "LOOKUP_STATUS_AMBIGUOUS",
    "LOOKUP_STATUS_TRANSIENT",
    "LOOKUP_STATUS_BLOCKED",
    "LOOKUP_STATUS_UNDER_DEVELOPMENT",
    "LOOKUP_PROVIDER_MAPPING_FAILED",
    "LOOKUP_CLIENT_INITIALIZATION_FAILED",
]
