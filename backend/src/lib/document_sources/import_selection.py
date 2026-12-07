"""Provider-neutral import selection for checksum-backed document sources."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import logging
from typing import Any, cast

from src.lib.document_sources.main_text import select_preferred_main_text_artifact
from src.lib.document_sources.models import (
    DocumentSourceError,
    DocumentSourceProvider,
    DocumentSourceUnavailable,
    ProviderBearerKind,
    SourceAccessPolicy,
    SourceAccessScope,
    SourceArtifact,
    SourceArtifactFormat,
    SourceArtifactRole,
    SourceArtifactStatus,
    SourceConversionResult,
    SourceConversionStatus,
    SourceReference,
)

logger = logging.getLogger(__name__)


class ChecksumImportDecisionStatus(str, Enum):
    """Decision categories for provider checksum lookup results."""

    READY = "ready"
    LOCAL_PDF_REQUIRED = "local_pdf_required"
    NO_MATCH = "no_match"
    NO_SOURCE_ARTIFACT = "no_source_artifact"
    ACCESS_DENIED = "access_denied"
    AMBIGUOUS_MATCH = "ambiguous_match"
    NO_CONVERTED_TEXT = "no_converted_text"
    CONVERSION_RUNNING = "conversion_running"
    CONVERSION_FAILED = "conversion_failed"


@dataclass(frozen=True, slots=True)
class ChecksumImportCandidate:
    """A source PDF plus optional provider-converted text artifact."""

    source_artifact: SourceArtifact
    converted_artifact: SourceArtifact | None = None
    provider_metadata_artifacts: tuple[SourceArtifact, ...] = ()
    page_provenance_artifact: SourceArtifact | None = None


@dataclass(frozen=True, slots=True)
class ChecksumImportDecision:
    """Provider-neutral checksum import decision."""

    status: ChecksumImportDecisionStatus
    provider: str
    checksum: str
    selected: ChecksumImportCandidate | None = None
    candidates: tuple[ChecksumImportCandidate, ...] = ()
    source_artifacts: tuple[SourceArtifact, ...] = ()
    message: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    # The provider's answer when this decision sent its on-demand conversion request.
    conversion_answer: SourceConversionResult | None = None
    # When that request was sent (taken just before sending, so never later than it).
    conversion_requested_at: datetime | None = None
    # True when a LOCAL_PDF_REQUIRED match is an authorized main paper whose
    # provenance (including external_ids) must still be attached during local
    # PDF parsing; False for supplements so reference-main provenance is omitted.
    preserve_source_provenance: bool = False

    @property
    def is_ready(self) -> bool:
        return (
            self.status is ChecksumImportDecisionStatus.READY
            and self.selected is not None
        )


async def select_checksum_import_candidate(
    *,
    provider: DocumentSourceProvider,
    checksum: str,
    authorized_group_ids: tuple[str, ...] | list[str] | set[str],
    bearer_kind: ProviderBearerKind,
    request_bearer_token: str | None = None,
    allow_conversion_request: bool = True,
) -> ChecksumImportDecision:
    """Resolve a checksum to exactly one authorized source PDF.

    This helper never uploads PDFs, downloads bytes, ingests content, or calls
    direct PDFX. Converted main Markdown is preferred when ready; if an
    authorized provider match has no usable main Markdown and the provider
    supports conversion, this helper requests/polls provider-side conversion.

    Under a ``SERVICE`` bearer only derived artifacts bound to the authorized
    source PDF are used, and without ready bound Markdown the decision is
    ``LOCAL_PDF_REQUIRED`` so the uploaded PDF is parsed locally.
    """

    normalized_checksum = _require_checksum(checksum)
    artifacts = await provider.find_artifacts_by_checksum(
        normalized_checksum,
        request_bearer_token=request_bearer_token,
    )
    if not artifacts:
        return _decision(
            provider=provider.provider_id,
            checksum=normalized_checksum,
            status=ChecksumImportDecisionStatus.NO_MATCH,
            message="No provider match found for checksum",
        )

    source_artifacts = _source_artifacts(artifacts)
    if not source_artifacts:
        return _decision(
            provider=provider.provider_id,
            checksum=normalized_checksum,
            status=ChecksumImportDecisionStatus.NO_SOURCE_ARTIFACT,
            message="Provider checksum response did not include a source PDF artifact",
        )

    authorized_source_list: list[SourceArtifact] = [
        source_artifact
        for source_artifact in source_artifacts
        if source_artifact_is_authorized(
            source_artifact,
            authorized_group_ids=authorized_group_ids,
        )
    ]
    if not authorized_source_list:
        # Intentional product behavior (ALL-1343): return ACCESS_DENIED rather
        # than NO_MATCH even when an authenticated curator has no authorized
        # groups, so curators know to check group access and restricted
        # checksum uploads never fall through to local PDF processing.
        return _decision(
            provider=provider.provider_id,
            checksum=normalized_checksum,
            status=ChecksumImportDecisionStatus.ACCESS_DENIED,
            source_artifacts=source_artifacts,
            message="No checksum matches are accessible to this curator",
        )
    authorized_sources = tuple(authorized_source_list)
    if len(authorized_source_list) > 1:
        return _decision(
            provider=provider.provider_id,
            checksum=normalized_checksum,
            status=ChecksumImportDecisionStatus.AMBIGUOUS_MATCH,
            source_artifacts=authorized_sources,
            message="Multiple accessible provider matches require curator selection",
            metadata={"match_count": len(authorized_source_list)},
        )

    source_artifact = authorized_source_list[0]
    # Removed optional provider-policy fallback — checksum routing is now required
    # by the DocumentSourceProvider contract.
    if provider.checksum_match_uses_local_pdf(source_artifact):
        source_only_candidate = ChecksumImportCandidate(
            source_artifact=source_artifact,
        )
        return _decision(
            provider=provider.provider_id,
            checksum=normalized_checksum,
            status=ChecksumImportDecisionStatus.LOCAL_PDF_REQUIRED,
            selected=source_only_candidate,
            candidates=(source_only_candidate,),
            source_artifacts=authorized_sources,
            message="Checksum-matched source must use the exact local upload",
            metadata={"text_source": "local_pdf"},
        )
    provider_metadata_artifacts = provider_metadata_artifacts_for_source(
        provider=provider,
        source_artifact=source_artifact,
        artifacts=artifacts,
        bearer_kind=bearer_kind,
    )
    converted_artifacts = _converted_artifacts_for_source(
        source_artifact=source_artifact,
        artifacts=artifacts,
        bearer_kind=bearer_kind,
    )
    markdown_artifacts = tuple(
        artifact for artifact in converted_artifacts if _is_converted_markdown(artifact)
    )
    selected_ready_artifact, ambiguous_ready_count = select_preferred_main_text_artifact(
        provider,
        markdown_artifacts,
    )
    if ambiguous_ready_count > 1:
        candidates = tuple(
            ChecksumImportCandidate(
                source_artifact=source_artifact,
                converted_artifact=artifact,
            )
            for artifact in markdown_artifacts
            if artifact.status is SourceArtifactStatus.AVAILABLE
            and provider.is_main_text_artifact(artifact)
        )
        return _decision(
            provider=provider.provider_id,
            checksum=normalized_checksum,
            status=ChecksumImportDecisionStatus.AMBIGUOUS_MATCH,
            candidates=candidates,
            source_artifacts=authorized_sources,
            message="Multiple converted Markdown artifacts are equally preferred",
            metadata={"match_count": ambiguous_ready_count},
        )

    if selected_ready_artifact is not None:
        page_provenance_artifact = page_provenance_artifact_for_converted_text(
            provider=provider,
            source_artifact=source_artifact,
            converted_artifact=selected_ready_artifact,
            artifacts=artifacts,
            bearer_kind=bearer_kind,
            authorized_group_ids=authorized_group_ids,
        )
        candidate = ChecksumImportCandidate(
            source_artifact=source_artifact,
            converted_artifact=selected_ready_artifact,
            provider_metadata_artifacts=provider_metadata_artifacts,
            page_provenance_artifact=page_provenance_artifact,
        )
        return _decision(
            provider=provider.provider_id,
            checksum=normalized_checksum,
            status=ChecksumImportDecisionStatus.READY,
            selected=candidate,
            candidates=(candidate,),
            source_artifacts=authorized_sources,
            message="One authorized converted Markdown artifact is ready",
        )
    if bearer_kind is ProviderBearerKind.SERVICE:
        # No provider conversion or reference-level text under a machine reader:
        # parse the exact uploaded (authorized) PDF instead, preserving paper
        # provenance (including PMID/DOI) only when the match is a main paper PDF.
        source_only_candidate = ChecksumImportCandidate(source_artifact=source_artifact)
        return _decision(
            provider=provider.provider_id,
            checksum=normalized_checksum,
            status=ChecksumImportDecisionStatus.LOCAL_PDF_REQUIRED,
            selected=source_only_candidate,
            candidates=(source_only_candidate,),
            source_artifacts=authorized_sources,
            message="No converted Markdown is bound to the authorized source PDF",
            metadata={"text_source": "local_pdf"},
            preserve_source_provenance=provider.is_reference_source_artifact(
                source_artifact
            ),
        )
    if any(
        artifact.status is SourceArtifactStatus.RUNNING
        and provider.is_main_text_artifact(artifact)
        for artifact in markdown_artifacts
    ):
        return _decision(
            provider=provider.provider_id,
            checksum=normalized_checksum,
            status=ChecksumImportDecisionStatus.CONVERSION_RUNNING,
            selected=ChecksumImportCandidate(
                source_artifact=source_artifact,
                provider_metadata_artifacts=provider_metadata_artifacts,
            ),
            source_artifacts=authorized_sources,
            message="Provider conversion is still running",
        )
    if any(
        artifact.status is SourceArtifactStatus.FAILED
        and provider.is_main_text_artifact(artifact)
        for artifact in markdown_artifacts
    ):
        return _decision(
            provider=provider.provider_id,
            checksum=normalized_checksum,
            status=ChecksumImportDecisionStatus.CONVERSION_FAILED,
            selected=ChecksumImportCandidate(source_artifact=source_artifact),
            source_artifacts=authorized_sources,
            message="Provider conversion failed",
        )

    conversion_result = None
    requested_at = None
    if allow_conversion_request:
        requested_at = datetime.now(timezone.utc)
        conversion_result = await _request_conversion_if_supported(
            provider=provider,
            source_artifact=source_artifact,
            request_bearer_token=request_bearer_token,
        )
    if conversion_result is not None:
        log_provider_conversion_details(conversion_result, request_bearer_token=request_bearer_token)
        conversion_metadata = _conversion_metadata(conversion_result)
        if provider.conversion_exposes_main_text(conversion_result):
            listing_reference: SourceReference | str = (
                SourceReference(
                    provider=provider.provider_id,
                    reference_id=source_artifact.reference_id,
                    reference_curie=source_artifact.reference_curie,
                    open_access=True,
                )
                if source_artifact.access_policy.scope is SourceAccessScope.GLOBAL
                else _reference_lookup_value(source_artifact)
            )
            refreshed_artifacts = await provider.list_artifacts(
                listing_reference,
                request_bearer_token=request_bearer_token,
            )
            converted_artifact, ambiguous_count = _select_reference_markdown_artifact(
                provider=provider,
                source_artifact=source_artifact,
                artifacts=refreshed_artifacts,
            )
            refreshed_metadata_artifacts = provider_metadata_artifacts_for_source(
                provider=provider,
                source_artifact=source_artifact,
                artifacts=refreshed_artifacts,
                bearer_kind=bearer_kind,
            )
            if ambiguous_count > 1:
                return _decision(
                    conversion_answer=conversion_result,
                    conversion_requested_at=requested_at,
                    provider=provider.provider_id,
                    checksum=normalized_checksum,
                    status=ChecksumImportDecisionStatus.AMBIGUOUS_MATCH,
                    source_artifacts=authorized_sources,
                    message="Provider conversion produced multiple equally preferred Markdown artifacts",
                    metadata={**conversion_metadata, "match_count": ambiguous_count},
                )
            if converted_artifact is not None:
                page_provenance_artifact = page_provenance_artifact_for_converted_text(
                    provider=provider,
                    source_artifact=source_artifact,
                    converted_artifact=converted_artifact,
                    artifacts=refreshed_artifacts,
                    conversion_result=conversion_result,
                    bearer_kind=bearer_kind,
                    authorized_group_ids=authorized_group_ids,
                )
                candidate = ChecksumImportCandidate(
                    source_artifact=source_artifact,
                    converted_artifact=converted_artifact,
                    provider_metadata_artifacts=refreshed_metadata_artifacts,
                    page_provenance_artifact=page_provenance_artifact,
                )
                return _decision(
                    conversion_answer=conversion_result,
                    conversion_requested_at=requested_at,
                    provider=provider.provider_id,
                    checksum=normalized_checksum,
                    status=ChecksumImportDecisionStatus.READY,
                    selected=candidate,
                    candidates=(candidate,),
                    source_artifacts=authorized_sources,
                    message="Provider conversion produced main Markdown",
                    metadata=conversion_metadata,
                )
        if conversion_result.status is SourceConversionStatus.RUNNING:
            return _decision(
                conversion_answer=conversion_result,
                conversion_requested_at=requested_at,
                provider=provider.provider_id,
                checksum=normalized_checksum,
                status=ChecksumImportDecisionStatus.CONVERSION_RUNNING,
                selected=ChecksumImportCandidate(
                    source_artifact=source_artifact,
                    provider_metadata_artifacts=provider_metadata_artifacts,
                ),
                source_artifacts=authorized_sources,
                message="Provider conversion is still running",
                metadata=conversion_metadata,
            )
        if conversion_result.status is SourceConversionStatus.FAILED:
            return _decision(
                conversion_answer=conversion_result,
                conversion_requested_at=requested_at,
                provider=provider.provider_id,
                checksum=normalized_checksum,
                status=ChecksumImportDecisionStatus.CONVERSION_FAILED,
                selected=ChecksumImportCandidate(source_artifact=source_artifact),
                source_artifacts=authorized_sources,
                message="Provider conversion failed",
                metadata=conversion_metadata,
            )
        if conversion_result.status is SourceConversionStatus.NO_SOURCES:
            return _decision(
                conversion_answer=conversion_result,
                conversion_requested_at=requested_at,
                provider=provider.provider_id,
                checksum=normalized_checksum,
                status=ChecksumImportDecisionStatus.NO_CONVERTED_TEXT,
                selected=ChecksumImportCandidate(source_artifact=source_artifact),
                source_artifacts=authorized_sources,
                message="Provider has no convertible source for this reference",
                metadata=conversion_metadata,
            )
        return _decision(
            conversion_answer=conversion_result,
            conversion_requested_at=requested_at,
            provider=provider.provider_id,
            checksum=normalized_checksum,
            status=ChecksumImportDecisionStatus.NO_CONVERTED_TEXT,
            selected=ChecksumImportCandidate(source_artifact=source_artifact),
            source_artifacts=authorized_sources,
            message="Provider conversion did not expose usable main Markdown",
            metadata=conversion_metadata,
        )

    source_only_candidate = ChecksumImportCandidate(
        source_artifact=source_artifact,
        provider_metadata_artifacts=provider_metadata_artifacts,
    )
    return _decision(
        conversion_answer=conversion_result,
        conversion_requested_at=requested_at,
        provider=provider.provider_id,
        checksum=normalized_checksum,
        status=ChecksumImportDecisionStatus.READY,
        selected=source_only_candidate,
        candidates=(source_only_candidate,),
        source_artifacts=authorized_sources,
        message="No converted Markdown artifact is available for this source PDF",
    )


def source_artifact_is_authorized(
    source_artifact: SourceArtifact,
    *,
    authorized_group_ids: tuple[str, ...] | list[str] | set[str],
) -> bool:
    """Return whether request groups can access a source artifact."""

    return _access_policy_is_authorized(
        source_artifact.access_policy,
        authorized_group_ids=authorized_group_ids,
    )


def artifact_is_bound_to_source(
    artifact: SourceArtifact,
    source_artifact: SourceArtifact,
) -> bool:
    """Return whether the provider binds a derived artifact to this source PDF."""

    return bool(artifact.parent_artifact_id) and (
        artifact.parent_artifact_id == source_artifact.artifact_id
    )


def provider_metadata_artifacts_for_source(
    *,
    provider: DocumentSourceProvider,
    source_artifact: SourceArtifact,
    artifacts: list[SourceArtifact] | tuple[SourceArtifact, ...],
    bearer_kind: ProviderBearerKind,
) -> tuple[SourceArtifact, ...]:
    """Return provider-declared metadata sidecars associated with a source PDF.

    Under a ``SERVICE`` bearer only sidecars the provider binds to the source
    PDF are returned; the provider's reference-level matching is not trusted.
    """

    metadata_artifacts_for_source = getattr(
        provider,
        "provider_metadata_artifacts_for_source",
        None,
    )
    if not callable(metadata_artifacts_for_source):
        return ()
    typed_metadata_artifacts_for_source = cast(
        Callable[
            [SourceArtifact, list[SourceArtifact] | tuple[SourceArtifact, ...]],
            tuple[SourceArtifact, ...] | list[SourceArtifact],
        ],
        metadata_artifacts_for_source,
    )
    metadata_candidates = typed_metadata_artifacts_for_source(
        source_artifact,
        artifacts,
    )
    if bearer_kind is ProviderBearerKind.SERVICE:
        metadata_candidates = [
            artifact
            for artifact in metadata_candidates
            if artifact_is_bound_to_source(artifact, source_artifact)
        ]
    return tuple(
        sorted(
            metadata_candidates,
            key=lambda artifact: (
                str(artifact.display_name or "").strip().lower(),
                artifact.artifact_id,
            ),
        )
    )


def page_provenance_artifact_for_converted_text(
    *,
    provider: DocumentSourceProvider,
    source_artifact: SourceArtifact,
    converted_artifact: SourceArtifact,
    artifacts: Sequence[SourceArtifact] = (),
    conversion_result: SourceConversionResult | None = None,
    bearer_kind: ProviderBearerKind,
    authorized_group_ids: tuple[str, ...] | list[str] | set[str] | None = None,
) -> SourceArtifact | None:
    """Return the provider-declared page-provenance sidecar for a converted text artifact.

    Enforces caller group authorization (when ``authorized_group_ids`` is given)
    and, under a ``SERVICE`` bearer, requires the sidecar to be explicitly bound
    to the authorized source PDF.
    """

    resolver = getattr(
        provider,
        "page_provenance_artifact_for_converted_text",
        None,
    )
    if not callable(resolver):
        return None
    typed_resolver = cast(
        Callable[..., SourceArtifact | None],
        resolver,
    )
    candidate = typed_resolver(
        source_artifact=source_artifact,
        converted_artifact=converted_artifact,
        artifacts=artifacts,
        conversion_result=conversion_result,
        authorized_group_ids=authorized_group_ids,
        require_source_binding=bearer_kind is ProviderBearerKind.SERVICE,
    )
    if not isinstance(candidate, SourceArtifact):
        return None
    if bearer_kind is ProviderBearerKind.SERVICE and not artifact_is_bound_to_source(
        candidate, source_artifact
    ):
        return None
    if authorized_group_ids is not None and not source_artifact_is_authorized(
        candidate,
        authorized_group_ids=authorized_group_ids,
    ):
        return None
    return candidate


def conversion_page_provenance_status(
    *,
    provider: DocumentSourceProvider,
    conversion_result: SourceConversionResult | None,
    converted_artifact_id: str,
) -> tuple[bool, str | None]:
    """Return ``(declared, artifact_id_or_none)`` from a conversion response if supported."""

    if conversion_result is None:
        return False, None
    resolver = getattr(provider, "conversion_page_provenance_status", None)
    if not callable(resolver):
        return False, None
    typed_resolver = cast(
        Callable[..., tuple[bool, str | None]],
        resolver,
    )
    return typed_resolver(
        conversion_result,
        converted_artifact_id=converted_artifact_id,
    )


def _access_policy_is_authorized(
    access_policy: SourceAccessPolicy,
    *,
    authorized_group_ids: tuple[str, ...] | list[str] | set[str],
) -> bool:
    if access_policy.scope is SourceAccessScope.GLOBAL:
        return True
    authorized = _normalize_group_ids(authorized_group_ids)
    if access_policy.scope is SourceAccessScope.ANY_GROUP:
        return bool(authorized)
    if access_policy.scope is not SourceAccessScope.RESTRICTED:
        return False

    required = _normalize_group_ids(access_policy.group_ids)
    return bool(authorized.intersection(required))


def _source_artifacts(artifacts: list[SourceArtifact]) -> tuple[SourceArtifact, ...]:
    return tuple(
        artifact
        for artifact in artifacts
        if artifact.role is SourceArtifactRole.SOURCE_PDF
    )


def _converted_artifacts_for_source(
    *,
    source_artifact: SourceArtifact,
    artifacts: list[SourceArtifact],
    bearer_kind: ProviderBearerKind,
) -> tuple[SourceArtifact, ...]:
    children: list[SourceArtifact] = []
    for artifact in artifacts:
        if artifact.role is not SourceArtifactRole.CONVERTED_TEXT:
            continue
        if bearer_kind is ProviderBearerKind.SERVICE:
            if artifact_is_bound_to_source(artifact, source_artifact):
                children.append(artifact)
            continue
        if artifact.parent_artifact_id:
            if artifact.parent_artifact_id == source_artifact.artifact_id:
                children.append(artifact)
            continue
        if _same_reference(source_artifact, artifact):
            children.append(artifact)

    return tuple(children)


async def _request_conversion_if_supported(
    *,
    provider: DocumentSourceProvider,
    source_artifact: SourceArtifact,
    request_bearer_token: str | None,
) -> SourceConversionResult | None:
    request_conversion = getattr(provider, "request_conversion", None)
    if not callable(request_conversion):
        return None
    if not _reference_lookup_value(source_artifact):
        return None
    typed_request_conversion = cast(
        Callable[..., Awaitable[SourceConversionResult]],
        request_conversion,
    )
    return await typed_request_conversion(
        source_artifact,
        wait=False,
        request_bearer_token=request_bearer_token,
    )


def _same_reference(source_artifact: SourceArtifact, artifact: SourceArtifact) -> bool:
    if source_artifact.reference_id and artifact.reference_id:
        return source_artifact.reference_id == artifact.reference_id
    if source_artifact.reference_curie and artifact.reference_curie:
        return source_artifact.reference_curie == artifact.reference_curie
    return not artifact.reference_id and not artifact.reference_curie


def _select_reference_markdown_artifact(
    *,
    provider: DocumentSourceProvider,
    source_artifact: SourceArtifact,
    artifacts: list[SourceArtifact],
) -> tuple[SourceArtifact | None, int]:
    reference_key = _reference_lookup_value(source_artifact)
    candidates = [
        artifact
        for artifact in artifacts
        if _is_converted_markdown(artifact)
        and _reference_lookup_value(artifact) == reference_key
    ]
    if not candidates:
        return None, 0
    return select_preferred_main_text_artifact(provider, candidates)


def _reference_lookup_value(artifact: SourceArtifact) -> str:
    return artifact.reference_curie or artifact.reference_id or ""


def aggregate_conversion_metadata(result: SourceConversionResult) -> dict[str, Any]:
    """Return aggregate-only conversion metadata safe for curator-visible payloads.

    Provider conversion responses are reference-wide and can include file names,
    classes, and errors for files restricted to other groups; keep only
    aggregate conversion status and optional job ID here (ALL-1343).
    """
    metadata: dict[str, Any] = {
        "conversion_status": result.status.value,
    }
    job_id = (result.job_id or "").strip()
    if job_id:
        metadata["conversion_job_id"] = job_id
    return metadata


def _plain_conversion_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _plain_conversion_value(raw) for key, raw in value.items()}
    if isinstance(value, list | tuple):
        return [_plain_conversion_value(item) for item in value]
    return value


async def poll_conversion_status(
    provider: DocumentSourceProvider,
    reference: SourceReference | SourceArtifact | str,
    *,
    request_bearer_token: str | None,
    job_id: str,
    document_id: str,
) -> SourceConversionResult | DocumentSourceUnavailable:
    """Return status or a temporary outage so the wait can still inspect the listing.

    A wait charges the outage to its retry budget only for files still missing.
    Login refusal and other provider errors propagate immediately.
    """
    try:
        answer = await provider.check_conversion_status(reference, request_bearer_token=request_bearer_token)
    except DocumentSourceUnavailable as outage:
        return outage
    if answer.status is SourceConversionStatus.FAILED:
        log_provider_conversion_details(answer, job_id=job_id, document_id=document_id, request_bearer_token=request_bearer_token)
    return answer


def log_provider_conversion_details(
    result: SourceConversionResult,
    *,
    request_bearer_token: str | None = None,
    job_id: str | None = None,
    document_id: str | None = None,
) -> None:
    """Log per-file provider conversion details server-side only (ALL-1343).

    Curator-visible metadata and failure messages omit per-file progress,
    converted classes, and raw provider ``error_message`` because reference-wide
    conversion responses can describe files belonging to other groups.
    ``sentry_skip_event=True`` keeps raw provider file details in server logs
    without promoting them to Sentry events.
    """
    if (
        result.status is not SourceConversionStatus.FAILED
        and not result.per_file_progress
        and not result.converted_classes
        and not result.error_message
    ):
        return
    log_fn = (
        logger.warning
        if result.status is SourceConversionStatus.FAILED
        else logger.info
    )
    message = (
        "Provider conversion details provider=%s reference=%s job_id=%s "
        "document_id=%s conversion_status=%s conversion_job_id=%s "
        "error_message=%r converted_classes=%s per_file_progress=%s"
    ) % (
        result.provider,
        result.reference_curie or result.reference_id,
        job_id,
        document_id,
        result.status.value,
        result.job_id,
        result.error_message,
        list(result.converted_classes),
        [_plain_conversion_value(item) for item in result.per_file_progress],
    )
    # A provider may echo the request credential in an error or progress description.
    if request_bearer_token:
        message = message.replace(request_bearer_token, "[REDACTED]")
    log_fn("%s", message, extra={"sentry_skip_event": True})


def _conversion_metadata(result: SourceConversionResult) -> dict[str, Any]:
    return aggregate_conversion_metadata(result)


def _is_converted_markdown(artifact: SourceArtifact) -> bool:
    return (
        artifact.role is SourceArtifactRole.CONVERTED_TEXT
        and artifact.artifact_format is SourceArtifactFormat.MARKDOWN
    )


def _normalize_group_ids(values: tuple[str, ...] | list[str] | set[str]) -> set[str]:
    return {str(value).strip().upper() for value in values if str(value).strip()}


def _require_checksum(checksum: str) -> str:
    normalized = (checksum or "").strip()
    if not normalized:
        raise DocumentSourceError("checksum is required")
    return normalized


def _decision(
    *,
    provider: str,
    checksum: str,
    status: ChecksumImportDecisionStatus,
    selected: ChecksumImportCandidate | None = None,
    candidates: tuple[ChecksumImportCandidate, ...] = (),
    source_artifacts: tuple[SourceArtifact, ...] = (),
    message: str | None = None,
    metadata: dict[str, Any] | None = None,
    conversion_answer: SourceConversionResult | None = None,
    conversion_requested_at: datetime | None = None,
    preserve_source_provenance: bool = False,
) -> ChecksumImportDecision:
    return ChecksumImportDecision(
        status=status,
        provider=provider,
        checksum=checksum,
        selected=selected,
        candidates=candidates,
        source_artifacts=source_artifacts,
        message=message,
        metadata=metadata or {},
        conversion_answer=conversion_answer,
        conversion_requested_at=conversion_requested_at,
        preserve_source_provenance=preserve_source_provenance,
    )
