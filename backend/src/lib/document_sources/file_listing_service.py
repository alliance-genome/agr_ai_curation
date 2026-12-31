"""Request-level file listing: by identifier before import, or for an imported paper (P6)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select

from src.lib.curation_workspace.document_reference import effective_document_reference
from src.lib.document_sources.access import DocumentSourceRequestContext
from src.lib.document_sources.file_assessment import FileAssessment
from src.lib.document_sources.file_assessment_store import store_assessment, stored_assessment
from src.lib.document_sources.file_listing import (
    FileListing,
    FileListingError,
    ListingRoute,
    ProviderObservation,
    current_file_check_limits,
    list_reference_files,
)
from src.lib.document_sources.file_reasons import (
    PROVIDER_OBSERVATION_REASONS,
    FileReason,
    FileReasonGroupError,
    SupplementState,
)
from src.lib.document_sources.identifier_import import ReferenceImportDecision
from src.lib.document_sources.models import (
    DocumentSourceProvider,
    SourceArtifact,
    SourceConversionResult,
    SourceReference,
)
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import FILE_STATUS_FAILED, FILE_STATUS_REMOVED, PDFDocument
from src.models.sql.pdf_processing_job import PdfProcessingJob
from src.schemas.curation_workspace import CurationDocumentReferenceSource


class FileListingUnavailable(RuntimeError):
    """The listing cannot be given for this request; ``code`` says why (codes only)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class SupplementProgressMetadataError(FileListingError):
    """A job's ``metadata_json.supplements`` (interface I1) is not in the written shape."""


def provider_observations_from_jobs(
    job_metadata_newest_first: Iterable[Mapping[str, Any] | None],
) -> dict[str, ProviderObservation]:
    """The last thing the provider told this paper's imports, per provider file id.

    Reads each job's ``metadata_json.supplements`` (I1), newest job first; the first
    entry for a file decides. A ``left_out`` entry whose ``reason_code`` is a provider
    observation gives the file's observation; any other first entry (added, still
    waiting, left out by a check) gives none, so a file added later shows nothing.
    Jobs without ``supplements`` (every job before P7b) are skipped. Local manual
    PDF uploads (``upload_mode == "local_pdfx"``) record ``provider_file_id: None``
    for job progress and carry no provider observations, so their null-provider
    entries are validated for shape and skipped. An entry in another shape is a
    named error: our own imports write it.
    """

    decided: set[str] = set()
    observations: dict[str, ProviderObservation] = {}
    for metadata in job_metadata_newest_first:
        if not metadata or "supplements" not in metadata:
            continue
        entries = metadata["supplements"]
        if not isinstance(entries, list):
            raise SupplementProgressMetadataError("metadata.supplements is not a list")
        allow_local_entries = metadata.get("upload_mode") == "local_pdfx"
        for entry in entries:
            file_id, observation = _observation_from_entry(
                entry,
                allow_missing_provider_file_id=allow_local_entries,
            )
            if file_id is None or file_id in decided:
                continue
            decided.add(file_id)
            if observation is not None:
                observations[file_id] = observation
    return observations


def _observation_from_entry(
    entry: object,
    *,
    allow_missing_provider_file_id: bool = False,
) -> tuple[str | None, ProviderObservation | None]:
    if not isinstance(entry, Mapping):
        raise SupplementProgressMetadataError("a supplements entry is not an object")
    file_id = entry.get("provider_file_id")
    state = entry.get("state")
    code = entry.get("reason_code")
    observed_at = entry.get("observed_at")
    is_local_entry = allow_missing_provider_file_id and "provider_file_id" in entry and file_id is None
    if not is_local_entry and (not isinstance(file_id, str) or not file_id):
        raise SupplementProgressMetadataError("a supplements entry has no provider_file_id")
    if not isinstance(state, str) or state not in {member.value for member in SupplementState}:
        raise SupplementProgressMetadataError(f"a supplements entry has an unknown state {state!r}")
    if code is None:
        return file_id, None
    if not isinstance(code, str):
        raise SupplementProgressMetadataError("a supplements entry's reason_code is not a string")
    try:
        reason = FileReason(code)
    except ValueError:
        raise SupplementProgressMetadataError(f"a supplements entry has an unknown reason_code {code!r}") from None
    if is_local_entry:
        if state == SupplementState.LEFT_OUT.value and reason in PROVIDER_OBSERVATION_REASONS:
            raise SupplementProgressMetadataError(
                "a local supplement entry cannot record a provider observation"
            )
        return None, None
    if state != SupplementState.LEFT_OUT.value or reason not in PROVIDER_OBSERVATION_REASONS:
        return file_id, None
    if not isinstance(observed_at, str):
        raise SupplementProgressMetadataError("a provider observation has no observed_at")
    try:
        when = datetime.fromisoformat(observed_at)
    except ValueError:
        raise SupplementProgressMetadataError("a provider observation's observed_at is not ISO-8601") from None
    if when.tzinfo is None:
        raise SupplementProgressMetadataError("a provider observation's observed_at has no time zone")
    try:
        return file_id, ProviderObservation(code=reason, observed_at=when)
    except FileReasonGroupError as exc:
        raise SupplementProgressMetadataError(str(exc)) from None


def _stores(provider_id: str) -> tuple[Callable[..., FileAssessment | None], Callable[..., None]]:
    def load(file_id: str, md5: str, check_version: str) -> FileAssessment | None:
        with SessionLocal() as session:
            return stored_assessment(
                session, provider=provider_id, provider_file_id=file_id, md5=md5,
                check_version=check_version,
            )

    def save(file_id: str, md5: str, check_version: str, assessment: FileAssessment) -> None:
        with SessionLocal.begin() as session:
            store_assessment(
                session, provider=provider_id, provider_file_id=file_id, md5=md5,
                check_version=check_version, assessment=assessment,
            )

    return load, save


async def _list_resolved(
    provider: DocumentSourceProvider,
    reference: SourceReference,
    context: DocumentSourceRequestContext,
    files_in_paper: tuple[str, ...],
    *,
    route: ListingRoute,
    provider_observations: Mapping[str, ProviderObservation],
    find_paper_in_library: Callable[[ReferenceImportDecision], Awaitable[str | None]] | None,
    paper_file_ids_by_provider_id: Mapping[str, str] | None = None,
    expected_reference_id: str | None = None,
    expected_reference_curie: str | None = None,
    artifacts: Sequence[SourceArtifact] | None = None,
    conversion_result: SourceConversionResult | None = None,
    check_unchecked: bool = True,
    caller_reports_download_outages: bool = False,
    main_is_local_upload: bool = False,
) -> FileListing:
    from src.lib.openai_agents.config import get_document_file_listing_check_limit

    token = (context.curator_token or "").strip()
    if not token:
        raise FileListingUnavailable("document_source_curator_token_unavailable")
    if not isinstance(reference, SourceReference):
        raise FileListingError("Files are listed only for a resolved provider reference")
    if expected_reference_id is not None and reference.reference_id != expected_reference_id:
        # The stored reference no longer resolves to the paper's own reference: never
        # list (or let an import take) another reference's files.
        raise FileListingUnavailable("paper_reference_mismatch")
    if expected_reference_curie is not None and (
        (reference.reference_curie or "").strip().upper() != expected_reference_curie.strip().upper()
    ):
        # A curator-linked reference no longer resolves to its linked CURIE (for example,
        # merged into another entry): never list another reference's files.
        raise FileListingUnavailable("paper_reference_mismatch")
    load, save = _stores(provider.provider_id)
    return await list_reference_files(
        provider=provider,
        reference=reference,
        authorized_group_ids=tuple(context.authorized_group_ids),
        bearer_kind=context.bearer_kind,
        request_bearer_token=token,
        files_in_paper=files_in_paper,
        paper_file_ids_by_provider_id=paper_file_ids_by_provider_id,
        limits=current_file_check_limits(),
        check_limit=get_document_file_listing_check_limit(),
        load_stored=load,
        save_assessment=save,
        route=route,
        provider_observations=provider_observations,
        find_paper_in_library=find_paper_in_library,
        artifacts=artifacts,
        conversion_result=conversion_result,
        check_unchecked=check_unchecked,
        caller_reports_download_outages=caller_reports_download_outages,
        main_is_local_upload=main_is_local_upload,
    )


async def _list(
    provider: DocumentSourceProvider,
    lookup: str,
    context: DocumentSourceRequestContext,
    files_in_paper: tuple[str, ...],
    *,
    route: ListingRoute,
    provider_observations: Mapping[str, ProviderObservation],
    owner_user_id: int,
    paper_file_ids_by_provider_id: Mapping[str, str] | None = None,
    expected_reference_id: str | None = None,
    expected_reference_curie: str | None = None,
    conversion_result: SourceConversionResult | None = None,
    caller_reports_download_outages: bool = False,
    main_is_local_upload: bool = False,
) -> FileListing:
    token = (context.curator_token or "").strip()
    if not token:
        raise FileListingUnavailable("document_source_curator_token_unavailable")
    # Always the provider's resolved reference: licence rules apply only to one.
    reference = await provider.resolve_reference(lookup, request_bearer_token=token)
    return await _list_resolved(
        provider,
        reference,
        context,
        files_in_paper,
        route=route,
        provider_observations=provider_observations,
        find_paper_in_library=(
            _library_lookup(provider.provider_id, owner_user_id) if route is ListingRoute.IDENTIFIER else None
        ),
        paper_file_ids_by_provider_id=paper_file_ids_by_provider_id,
        expected_reference_id=expected_reference_id,
        expected_reference_curie=expected_reference_curie,
        conversion_result=conversion_result,
        caller_reports_download_outages=caller_reports_download_outages,
        main_is_local_upload=main_is_local_upload,
    )


def _library_lookup(provider_id: str, owner_user_id: int):
    """The import's own duplicate check for this decision, read only (no phantom clean-up)."""

    async def find(decision) -> str | None:
        from src.lib.document_sources.identifier_import import _build_reference_source_provenance
        from src.lib.document_sources.provenance import find_existing_document_by_source

        provenance = _build_reference_source_provenance(decision)

        def lookup() -> str | None:
            with SessionLocal() as session:
                existing = find_existing_document_by_source(
                    session,
                    user_id=owner_user_id,
                    source_provider=provider_id,
                    reference_id=provenance.get("reference_id"),
                    reference_curie=provenance.get("reference_curie"),
                    converted_artifact_id=provenance.get("converted_artifact_id"),
                    source_md5=provenance.get("source_md5"),
                )
                return str(existing.id) if existing is not None else None

        return await asyncio.to_thread(lookup)

    return find


async def list_files_for_import_selection(
    provider: DocumentSourceProvider,
    reference: SourceReference,
    context: DocumentSourceRequestContext,
    *,
    artifacts: Sequence[SourceArtifact],
) -> FileListing:
    """Revalidate the chosen files after the import's own duplicate check and phantom cleanup."""
    return await _list_resolved(
        provider, reference, context, (), route=ListingRoute.IDENTIFIER,
        artifacts=artifacts, find_paper_in_library=None, provider_observations={},
    )


async def list_files_for_identifier(
    identifier: str,
    *,
    owner_user_id: int,
    provider: DocumentSourceProvider,
    context: DocumentSourceRequestContext,
) -> FileListing:
    normalized = provider.normalize_identifier(identifier)
    if not normalized.is_valid or normalized.normalized is None:
        raise FileListingUnavailable("invalid_identifier")
    return await _list(
        provider, normalized.normalized, context, (), route=ListingRoute.IDENTIFIER, provider_observations={},
        owner_user_id=owner_user_id,
    )


@dataclass(frozen=True, slots=True)
class _PaperSource:
    provider: str | None
    reference_id: str | None
    reference_curie: str | None
    file_ids: tuple[str, ...]
    provider_observations: dict[str, ProviderObservation]
    reference_source: CurationDocumentReferenceSource | None = None
    paper_file_ids_by_provider_id: Mapping[str, str] = field(default_factory=dict)


def resolve_paper_provider_reference(
    paper: PDFDocument,
) -> tuple[str | None, str | None, str | None, CurationDocumentReferenceSource | None]:
    """Return ``(provider, reference_id, reference_curie, reference_source)`` for a paper.

    Uses ``effective_document_reference`` so both provider-imported papers and
    curator-linked uploaded PDFs resolve their upstream provider reference while
    keeping the uploaded paper's ``source_provider_*`` columns untouched.
    """

    effective_ref = effective_document_reference(paper)
    if paper.source_provider is not None or (
        effective_ref is not None
        and effective_ref.source is CurationDocumentReferenceSource.IMPORTED
    ):
        return (
            paper.source_provider,
            paper.source_provider_reference_id,
            paper.source_provider_reference_curie,
            CurationDocumentReferenceSource.IMPORTED,
        )
    if (
        effective_ref is not None
        and effective_ref.source is CurationDocumentReferenceSource.CURATOR_LINK
        and paper.reference_link is not None
    ):
        return (
            paper.reference_link.provider,
            None,
            effective_ref.curie,
            CurationDocumentReferenceSource.CURATOR_LINK,
        )
    return None, None, None, None


def _paper_lookup(document_id: UUID, owner_user_id: int) -> _PaperSource:
    from src.services.document_access import require_owned_document

    with SessionLocal() as session:
        paper: PDFDocument = require_owned_document(
            session, document_id, owner_user_id, include_reference_link=True,
        )
        # Files being removed and failed leftovers from a dead add are not live in the
        # paper: a removed file answers ``file_removal_unfinished`` until its row is gone
        # (``start_supplement_add``), and a failed leftover is cleared before the next add.
        file_ids_list: list[str] = []
        paper_file_ids_by_provider_id: dict[str, str] = {}
        for file_row in paper.files:
            if file_row.status in (FILE_STATUS_REMOVED, FILE_STATUS_FAILED):
                continue
            local_file_id = str(file_row.id)
            for identifier in (
                file_row.source_provider_source_file_id,
                file_row.source_provider_pdf_artifact_id,
            ):
                if identifier:
                    file_ids_list.append(identifier)
                    paper_file_ids_by_provider_id.setdefault(identifier, local_file_id)
        file_ids = tuple(file_ids_list)
        # This paper's jobs, newest first; jobs belong to the paper's owner.
        job_metadata = session.execute(
            select(PdfProcessingJob.metadata_json)
            .where(PdfProcessingJob.document_id == document_id, PdfProcessingJob.user_id == owner_user_id)
            .order_by(PdfProcessingJob.created_at.desc(), PdfProcessingJob.id.desc())
        ).scalars()
        (
            resolved_provider,
            resolved_reference_id,
            resolved_reference_curie,
            resolved_reference_source,
        ) = resolve_paper_provider_reference(paper)
        return _PaperSource(
            provider=resolved_provider,
            reference_id=resolved_reference_id,
            reference_curie=resolved_reference_curie,
            file_ids=file_ids,
            provider_observations=provider_observations_from_jobs(job_metadata),
            reference_source=resolved_reference_source,
            paper_file_ids_by_provider_id=paper_file_ids_by_provider_id,
        )


def _validate_paper_provider_reference(
    paper: _PaperSource,
    provider_id: str,
) -> tuple[str, str | None, str | None]:
    """Validate that a paper belongs to ``provider_id`` and return lookup + mismatch guards."""

    paper_provider = (paper.provider or "").strip().lower()
    if paper_provider != provider_id.strip().lower():
        raise FileListingUnavailable("not_imported_from_provider")
    if paper.reference_source is CurationDocumentReferenceSource.CURATOR_LINK:
        if not paper.reference_curie:
            raise FileListingUnavailable("paper_reference_incomplete")
        return paper.reference_curie, None, paper.reference_curie
    if not paper.reference_id or not paper.reference_curie:
        raise FileListingUnavailable("paper_reference_incomplete")
    return paper.reference_curie, paper.reference_id, None


async def list_files_for_paper(
    document_id: UUID,
    *,
    owner_user_id: int,
    provider: DocumentSourceProvider,
    context: DocumentSourceRequestContext,
    conversion_result: SourceConversionResult | None = None,
    caller_reports_download_outages: bool = False,
) -> FileListing:
    """List an imported or curator-linked paper's provider files.

    An unlinked uploaded paper (or one linked to a different provider) has no
    provider file list. Imported papers are verified against their stored
    provider ``reference_id``; curator-linked uploaded papers
    (``pdf_document_reference_links``) keep their local PDF as the main file
    and verify that the linked ``reference_curie`` still resolves to itself.
    A stored reference id is never looked up as an identifier: a provider may
    read a bare number as another kind of id (ABC reads it as a PMID).
    """

    paper = await asyncio.to_thread(_paper_lookup, document_id, owner_user_id)
    lookup_curie, expected_reference_id, expected_reference_curie = _validate_paper_provider_reference(
        paper, provider.provider_id,
    )
    extra_kwargs: dict[str, Any] = {}
    if expected_reference_curie is not None:
        extra_kwargs["expected_reference_curie"] = expected_reference_curie
    if paper.reference_source is CurationDocumentReferenceSource.CURATOR_LINK:
        extra_kwargs["main_is_local_upload"] = True
    if paper.paper_file_ids_by_provider_id:
        extra_kwargs["paper_file_ids_by_provider_id"] = paper.paper_file_ids_by_provider_id
    return await _list(
        provider, lookup_curie, context, paper.file_ids,
        route=ListingRoute.PAPER, provider_observations=paper.provider_observations,
        owner_user_id=owner_user_id, expected_reference_id=expected_reference_id,
        conversion_result=conversion_result,
        caller_reports_download_outages=caller_reports_download_outages,
        **extra_kwargs,
    )


async def list_files_for_paper_from_artifacts(
    document_id: UUID,
    *,
    owner_user_id: int,
    provider: DocumentSourceProvider,
    context: DocumentSourceRequestContext,
    reference: SourceReference,
    artifacts: Sequence[SourceArtifact],
    conversion_result: SourceConversionResult | None = None,
    check_unchecked: bool = True,
    caller_reports_download_outages: bool = False,
) -> FileListing:
    """List an imported or curator-linked paper's files from a resolved reference and already-fetched artifacts.

    ``artifacts`` must have been fetched with ``provider.list_artifacts(reference, ...)``
    using the resolved ``SourceReference`` (never a bare identifier string) so the
    provider's copyright-licence access rules are applied identically to
    ``list_files_for_paper``. Sends no reference lookup and no artifact-list request to
    the provider; only check downloads of unchecked converted texts remain (stored checks
    reused by MD5, or skipped when ``check_unchecked=False``). Enforces the same paper
    ownership, provider, and reference checks as ``list_files_for_paper`` and never
    falls back to a fresh provider listing.
    """

    paper = await asyncio.to_thread(_paper_lookup, document_id, owner_user_id)
    _lookup_curie, expected_reference_id, expected_reference_curie = _validate_paper_provider_reference(
        paper, provider.provider_id,
    )
    if not isinstance(reference, SourceReference):
        raise FileListingError("Files are listed only for a resolved provider reference")
    if reference.provider != provider.provider_id:
        raise FileListingError("Resolved reference belongs to another provider")
    if artifacts is None:
        raise FileListingError("Pre-fetched artifacts are required")
    return await _list_resolved(
        provider,
        reference,
        context,
        paper.file_ids,
        route=ListingRoute.PAPER,
        provider_observations=paper.provider_observations,
        find_paper_in_library=None,
        paper_file_ids_by_provider_id=paper.paper_file_ids_by_provider_id,
        expected_reference_id=expected_reference_id,
        expected_reference_curie=expected_reference_curie,
        artifacts=artifacts,
        conversion_result=conversion_result,
        check_unchecked=check_unchecked,
        caller_reports_download_outages=caller_reports_download_outages,
        main_is_local_upload=paper.reference_source is CurationDocumentReferenceSource.CURATOR_LINK,
    )
