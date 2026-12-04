"""Provider-neutral document-source registration and resolution."""

from __future__ import annotations

from typing import Any

from src.lib.document_sources.models import (
    DocumentSourceConfigError,
    DocumentSourceProvider,
)
from src.lib.openai_agents.config import get_document_source_provider
from src.lib.packages.document_source_provider_loader import (
    LoadedDocumentSourceProviderRegistration,
    load_document_source_provider_catalog,
)
from src.lib.packages.document_source_provider_models import (
    DevelopmentReaderUnavailable,
    DevelopmentReaderResolver,
)


LOCAL_PDF_PROVIDER_ID = "local_pdf"


def _registered_provider(
    provider_id: str,
) -> LoadedDocumentSourceProviderRegistration | None:
    return load_document_source_provider_catalog().get(provider_id)


def get_document_source_provider_metadata(provider_id: str) -> dict[str, Any] | None:
    """Return non-secret presentation metadata owned by a registered provider."""

    registered = _registered_provider(provider_id.strip().lower())
    if registered is None:
        return None
    return registered.registration.presentation.as_public_dict()


def get_document_source_provider_capabilities(provider_id: str) -> dict[str, bool]:
    """Return declared boolean capabilities for a registered provider."""

    registered = _registered_provider(provider_id.strip().lower())
    if registered is None:
        return {}
    return dict(registered.registration.capabilities)


def _resolve_provider_id(provider_id: str | None) -> str:
    selected_provider_id = (provider_id or get_document_source_provider()).strip().lower()
    if selected_provider_id == LOCAL_PDF_PROVIDER_ID:
        return selected_provider_id
    if _registered_provider(selected_provider_id) is None:
        registered_providers = sorted(
            load_document_source_provider_catalog().registrations,
            key=lambda item: item.registration.provider_id,
        )
        registered_detail = (
            "; ".join(
                f"{item.registration.provider_id} from {item.source.describe()}"
                for item in registered_providers
            )
            if registered_providers
            else "none"
        )
        raise DocumentSourceConfigError(
            f"Unsupported DOCUMENT_SOURCE_PROVIDER: {selected_provider_id}; "
            f"registered external providers: {registered_detail}"
        )
    return selected_provider_id


def get_document_source_development_reader_resolver(
    provider_id: str,
) -> DevelopmentReaderResolver:
    """Resolve the package's development reader callback without constructing a provider."""

    loaded = _registered_provider(provider_id.strip().lower())
    if loaded is None or loaded.registration.development_reader_resolver is None:
        raise DevelopmentReaderUnavailable(
            "Development document-source reader resolver is unavailable."
        )
    return loaded.registration.development_reader_resolver


def get_configured_document_source_provider(
    provider_id: str | None = None,
) -> DocumentSourceProvider:
    """Create the configured external document-source provider.

    ``local_pdf`` remains handled by the existing upload/extraction flow and is
    not modeled as an external provider.
    """

    selected_provider_id = _resolve_provider_id(provider_id)
    if selected_provider_id == LOCAL_PDF_PROVIDER_ID:
        raise DocumentSourceConfigError(
            "local_pdf is handled by the existing upload flow, not an external "
            "document-source provider"
        )

    loaded = _registered_provider(selected_provider_id)
    if loaded is None:  # Defensive: _resolve_provider_id already validates this.
        raise DocumentSourceConfigError(
            f"Document-source provider registration disappeared: {selected_provider_id}"
        )
    try:
        provider = loaded.registration.factory()
    except DocumentSourceConfigError as exc:
        raise DocumentSourceConfigError(
            f"Document-source provider configuration failed for "
            f"{loaded.source.describe()}: {exc}"
        ) from exc
    actual_provider_id = str(getattr(provider, "provider_id", "")).strip().lower()
    if actual_provider_id != selected_provider_id:
        raise DocumentSourceConfigError(
            f"Factory for document-source provider '{selected_provider_id}' returned "
            f"provider_id {actual_provider_id or '<missing>'!r}; source: "
            f"{loaded.source.describe()}"
        )
    return provider
