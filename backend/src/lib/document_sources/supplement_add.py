"""Add converted supplements to an existing paper (KANBAN-1976 / ALL-1460, P7c1, P7c2).

The write path every supplement goes through: a curator's "add files" (the
``POST /documents/{id}/files`` route) calls ``add_files_to_paper`` (which fetches
a fresh listing), while an import's supplement stage (P7b, in its own job) calls
``add_files_to_paper_with_listing`` to reuse the stage's last listing. The paper
stays usable throughout.

- An unconverted selection uses the supplement wait job. The immediate add
  writes files that already have converted text.
- **Check phase, nothing written.** ``add_files_to_paper`` lists the paper's files
  again with the curator's login; ``add_files_to_paper_with_listing`` validates the
  prebuilt listing's provenance, per-artifact bindings, and caller authorization
  without re-listing. Each chosen file, in listing order, is checked; a file that
  fails a step is left out with a ``FileReason`` code and the next file goes on.
- **Write phase.** Every accepted file gets its row (``pending``), its stored
  Markdown and processed JSON, its piece range and its pieces; then all of them
  become ``ready`` together. Cancellation waits for an in-flight write to finish.
  Before the ready commit, rollback removes this add's uncommitted rows, files
  and pieces. After the commit the files stay readable. The paper's status and
  completion time never change.
- Rows left ``failed`` by an add that died (the stale sweep marks them) are removed
  with their pieces at the start of the next add on the paper.
- **A PDF supplement** (P7c2) is added as its PDF: its original PDF is downloaded
  with the curator's login (a read of a file the provider lists), checked against
  the listing's MD5 and counted for pages, and stored next to the paper
  (``{owner}/{paper}/supplement_pdf/{file}.pdf``); its pieces still come from the
  provider's converted text, never from the extraction service. Between the checks
  and the write an accepted PDF waits in an unnamed temporary file on the document
  storage volume, never in memory.

Each file's outcome is a code.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO, Literal, TypeVar
from uuid import UUID

from sqlalchemy import and_, select

from src.lib.document_sources.access import DocumentSourceRequestContext, curator_login_expires_at
from src.lib.document_sources.supplement_plan import ChosenSupplement, SupplementPlan
from src.lib.document_sources.file_assessment import (
    FileCheckLimits,
    FileProfile,
    SheetAssessmentSummary,
    assess_converted_file,
    filter_workbook_markdown,
    normalize_md5,
)
from src.lib.document_sources.file_listing import (
    FileListing,
    ListedFile,
    ListedFileStatus,
    ProviderFileDownloadFailure,
    _download_limiter,
    converted_text_access_allowed,
    current_file_check_limits,
    download_provider_file,
    report_download_outage,
)
from src.lib.document_sources.file_reasons import ADD_REFUSAL_REASONS, FileReason, SupplementState
from src.lib.document_sources.import_selection import source_artifact_is_authorized
from src.lib.document_sources.models import (
    DocumentSourceAccessDenied,
    DocumentSourceArtifactNotFound,
    DocumentSourceError,
    DocumentSourceLoginExpired,
    DocumentSourceProvider,
    ProviderBearerKind,
    SourceArtifact,
    SourceArtifactFormat,
)
from src.lib.observability.cost_context import costed_document_processing
from src.models.sql.pdf_document import (
    DISPLAY_MODE_LOCAL_PDF,
    DISPLAY_MODE_TEXT,
    FILE_ROLE_SUPPLEMENT,
    FILE_STATUS_FAILED,
    FILE_STATUS_PENDING,
    FILE_STATUS_READY,
    FILE_STATUS_REMOVED,
    PDFDocument,
    PDFDocumentFile,
)
from src.schemas.curation_workspace import CurationDocumentReferenceSource

PAPER_STATUS_COMPLETED = "completed"
_T = TypeVar("_T")
logger = logging.getLogger(__name__)


class SupplementAddError(RuntimeError):
    """The add cannot go on at all; ``code`` says why (codes only)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ChosenFile:
    """One file the curator chose, as the listing showed it (interface I2)."""

    provider_file_id: str
    md5: str | None
    converted_md5: str | None


@dataclass(frozen=True, slots=True)
class FileOutcome:
    """What happened to one chosen file (interface I2).

    ``measured_value`` and ``limit_value`` are integers whose unit the reason code
    names: bytes for size codes, files for ``paper_file_limit``.
    """

    provider_file_id: str
    outcome: str  # "added" or "left_out"
    reason_code: FileReason | None = None
    measured_value: int | None = None
    limit_value: int | None = None
    file_id: UUID | None = None
    display_name: str | None = None

    def __post_init__(self) -> None:
        if self.outcome not in ("added", "left_out"):
            raise ValueError(f"Unknown add outcome {self.outcome!r}")
        if (self.outcome == "left_out") != (self.reason_code is not None):
            raise ValueError("A left-out file needs a reason code; an added file has none")
        if self.reason_code is not None and self.reason_code not in ADD_REFUSAL_REASONS:
            raise ValueError(f"{self.reason_code.value!r} is not an add refusal reason")


@dataclass(frozen=True, slots=True)
class AddResult:
    files: tuple[FileOutcome, ...]

    @property
    def added(self) -> tuple[FileOutcome, ...]:
        return tuple(item for item in self.files if item.outcome == "added")


@dataclass(slots=True)
class SupplementAddCommit:
    """One add's ready transaction outcome, observable by its owner after cancellation."""

    committed: bool = False
    result: AddResult | None = None


@dataclass(frozen=True, slots=True)
class _PaperState:
    owner_subject: str
    status: str
    file_count: int
    ready_text_bytes: int
    next_tab_order: int
    leftovers: tuple["_Leftover", ...]
    source_provider: str | None
    source_provider_reference_id: str | None
    source_provider_reference_curie: str | None
    live_provider_file_ids: frozenset[str] = frozenset()
    removed_provider_file_ids: frozenset[str] = frozenset()
    reference_source: CurationDocumentReferenceSource | None = None


@dataclass(frozen=True, slots=True)
class _Leftover:
    """A supplement row whose range and artifacts belong to cleanup."""

    file_id: UUID
    chunk_index_start: int | None
    chunk_index_end: int | None
    paths: tuple[str, ...]

    @classmethod
    def from_row(cls, row: PDFDocumentFile) -> _Leftover:
        paths = (row.source_markdown_path, row.processed_json_path, row.file_path)
        unique_paths = tuple(dict.fromkeys(path for path in paths if path))
        return cls(row.id, row.chunk_index_start, row.chunk_index_end, unique_paths)


@dataclass(frozen=True, slots=True)
class _SpooledPdf:
    """An accepted supplement PDF waiting on the storage volume; its bytes are not in memory."""

    file: BinaryIO  # an unnamed temporary file: gone when closed or when the process dies
    sha256: str
    size: int
    page_count: int


@dataclass(frozen=True, slots=True)
class _CheckedText:
    markdown: str
    raw_sha256: str
    stored_sha256: str
    sheet_summary: SheetAssessmentSummary | None = None


@dataclass(slots=True)
class _Accepted:
    listed: ListedFile
    storage_name: str
    public_display_name: str | None
    markdown: str
    sha256: str
    prepared: Any  # ingestion.PreparedFile
    file_id: UUID
    pdf: _SpooledPdf | None = None
    stored_sha256: str | None = None
    sheet_summary: SheetAssessmentSummary | None = None


Checkpoint = Callable[[str], Awaitable[None]]


def _with_extension(name: str, listed: ListedFile) -> str:
    extension = str(listed.source_artifact.metadata.get("file_extension") or "").strip().lower()
    if extension and not name.lower().endswith(f".{extension}"):
        name = f"{name}.{extension}"
    return name[:255]


def _public_display_name(listed: ListedFile) -> str | None:
    """The provider's human-readable name with extension, or ``None`` when unnamed."""

    raw = (listed.display_name or "").strip()
    if not raw:
        return None
    return _with_extension(raw, listed)


_UNNAMED_SUPPLEMENT_DISPLAY_NAME = "Supplement file"


def _storage_display_name(listed: ListedFile) -> str:
    """Required non-empty display/section name for SQL storage and text preparation.

    Never substitutes the raw ``provider_file_id`` because ``PDFDocumentFile.display_name``
    is returned verbatim by the viewer file list (``pdf_viewer/files.py``).
    """

    public = _public_display_name(listed)
    if public is not None:
        return public
    return _UNNAMED_SUPPLEMENT_DISPLAY_NAME


def _scoped_file_hash(owner_user_id: int, sha256: str) -> str:
    # The same user-scoped form as a main file's hash (identifier_import).
    return hashlib.sha256(f"{owner_user_id}:{sha256}".encode()).hexdigest()


def _validate_chosen_files(files: Sequence[ChosenFile]) -> None:
    if not files:
        raise SupplementAddError("no_files_chosen")
    chosen_ids = [chosen.provider_file_id for chosen in files]
    if len(set(chosen_ids)) != len(chosen_ids):
        raise SupplementAddError("file_chosen_twice")


async def _prepare_paper_for_add(document_id: UUID, owner_user_id: int) -> _PaperState:
    paper = await asyncio.to_thread(_paper_state, document_id, owner_user_id)
    if paper.status != PAPER_STATUS_COMPLETED:
        raise SupplementAddError("paper_not_completed")
    if paper.leftovers:
        await _finish_mutation(
            _remove_leftovers(
                document_id, paper.owner_subject, paper.leftovers, caller_reports_failure=True,
            ),
            operation="supplement_add_cancelled_leftover_cleanup_failed",
            message="Supplement leftover cleanup failed during cancellation",
        )
    return paper


async def add_files_to_paper(
    document_id: UUID,
    owner_user_id: int,
    request_context: DocumentSourceRequestContext,
    files: Sequence[ChosenFile],
    *,
    job_id: UUID,
    provider: DocumentSourceProvider,
    weaviate_client: Any,
    stage_checkpoint: Checkpoint,
    commit_state: SupplementAddCommit | None = None,
    complete_job_on_commit: bool = False,
    settled_outcomes: dict[str, FileOutcome] | None = None,
    display_names: dict[str, str | None] | None = None,
) -> AddResult:
    """Add the chosen converted text supplements to one of the curator's papers.

    Runs inside the job ``job_id`` (the paper's one active job). Lists the paper's
    files freshly with the curator's login; use ``add_files_to_paper_with_listing``
    when the caller already holds a fresh listing. ``stage_checkpoint`` raises when
    the job is cancelled; it is called between files and stages. Pass a fresh
    ``commit_state`` to observe whether this add became ready. Set
    ``complete_job_on_commit=True`` when ``job_id`` is a standalone supplement-add
    job that must commit ``completed`` in the same Postgres transaction as its ready files.
    """

    from src.lib.document_sources.file_listing_service import FileListingUnavailable, list_files_for_paper

    _validate_chosen_files(files)
    paper = await _prepare_paper_for_add(document_id, owner_user_id)
    if not (paper.source_provider or "").strip():
        raise FileListingUnavailable("not_imported_from_provider")
    if not (paper.source_provider_reference_curie or "").strip():
        raise FileListingUnavailable("paper_reference_incomplete")
    if (
        paper.reference_source is not CurationDocumentReferenceSource.CURATOR_LINK
        and not paper.source_provider_reference_id
    ):
        raise FileListingUnavailable("paper_reference_incomplete")
    listing = await list_files_for_paper(
        document_id, owner_user_id=owner_user_id, provider=provider, context=request_context,
        caller_reports_download_outages=True,
    )
    if paper.reference_source is CurationDocumentReferenceSource.CURATOR_LINK:
        expected_curie = (paper.source_provider_reference_curie or "").strip().upper()
        listed_curie = (listing.reference_curie or "").strip().upper()
        if not expected_curie or listed_curie != expected_curie:
            raise FileListingUnavailable("paper_reference_mismatch")
    return await _add_files_using_listing(
        document_id,
        owner_user_id,
        request_context,
        files,
        paper=paper,
        listed_files=listing.files,
        provider=provider,
        weaviate_client=weaviate_client,
        stage_checkpoint=stage_checkpoint,
        commit_state=commit_state,
        complete_job_id=job_id if complete_job_on_commit else None,
        settled_outcomes=settled_outcomes,
        display_names=display_names,
    )


def _listed_copy_ids(listed: ListedFile) -> tuple[str, ...]:
    """All readable provider file ids collapsed onto ``listed`` (representative first)."""

    if listed.copy_provider_file_ids:
        if listed.provider_file_id in listed.copy_provider_file_ids:
            return listed.copy_provider_file_ids
        return (listed.provider_file_id, *listed.copy_provider_file_ids)
    return (listed.provider_file_id,)


def _validate_and_filter_prebuilt_listing(
    listing: FileListing,
    *,
    provider_id: str,
    paper: _PaperState,
    authorized_group_ids: tuple[str, ...],
) -> tuple[ListedFile, ...]:
    """Verify per-entry provider/reference bindings and caller authorization on a prebuilt listing."""

    expected_ref_id = paper.source_provider_reference_id
    expected_ref_curie = paper.source_provider_reference_curie
    assert expected_ref_curie is not None
    expected_ref_curie_norm = expected_ref_curie.strip().upper()
    if paper.reference_source is not CurationDocumentReferenceSource.CURATOR_LINK:
        assert expected_ref_id is not None

    def _artifact_bound(artifact: object) -> bool:
        if not isinstance(artifact, SourceArtifact) or artifact.provider != provider_id:
            return False
        artifact_ref_id = (artifact.reference_id or "").strip() or None
        artifact_ref_curie = (artifact.reference_curie or "").strip() or None
        if expected_ref_id is None:
            # Curator-linked papers carry only a reference CURIE (never an internal
            # provider reference_id), so require an explicit matching CURIE binding.
            if artifact_ref_curie is None or artifact_ref_curie.upper() != expected_ref_curie_norm:
                return False
            return True
        if artifact_ref_id is None and artifact_ref_curie is None:
            return False
        if artifact_ref_id is not None and artifact_ref_id != expected_ref_id:
            return False
        if artifact_ref_curie is not None and artifact_ref_curie.upper() != expected_ref_curie_norm:
            return False
        return True

    authorized: list[ListedFile] = []
    for item in listing.files:
        if not isinstance(item, ListedFile):
            raise SupplementAddError("listing_invalid")
        if (
            not isinstance(item.copy_provider_file_ids, tuple)
            or any(not isinstance(cid, str) or not cid.strip() for cid in item.copy_provider_file_ids)
        ):
            raise SupplementAddError("listing_invalid")
        if not _artifact_bound(item.source_artifact) or item.source_artifact.artifact_id != item.provider_file_id:
            raise SupplementAddError("listing_invalid")
        if item.converted_artifact is not None:
            if (
                not _artifact_bound(item.converted_artifact)
                or item.converted_artifact.artifact_id != item.converted_text_id
            ):
                raise SupplementAddError("listing_invalid")
            if (
                item.file_role == FILE_ROLE_SUPPLEMENT
                and item.converted_artifact.parent_artifact_id != item.provider_file_id
            ):
                raise SupplementAddError("listing_invalid")
            if not converted_text_access_allowed(
                item.converted_artifact, item.source_artifact, authorized_group_ids=authorized_group_ids,
            ):
                continue
        elif not source_artifact_is_authorized(item.source_artifact, authorized_group_ids=authorized_group_ids):
            continue
        if item.page_provenance_artifact is not None:
            if not _artifact_bound(item.page_provenance_artifact):
                raise SupplementAddError("listing_invalid")
            if (
                item.page_provenance_artifact.parent_artifact_id is not None
                and item.page_provenance_artifact.parent_artifact_id != item.provider_file_id
            ):
                raise SupplementAddError("listing_invalid")
            if not source_artifact_is_authorized(
                item.page_provenance_artifact,
                authorized_group_ids=authorized_group_ids,
            ):
                item = replace(item, page_provenance_artifact=None)
        authorized.append(item)
    return tuple(authorized)


async def add_files_to_paper_with_listing(
    document_id: UUID,
    owner_user_id: int,
    request_context: DocumentSourceRequestContext,
    files: Sequence[ChosenFile],
    *,
    listing: FileListing,
    job_id: UUID,
    provider: DocumentSourceProvider,
    weaviate_client: Any,
    stage_checkpoint: Checkpoint,
    commit_state: SupplementAddCommit | None = None,
    settled_outcomes: dict[str, FileOutcome] | None = None,
    display_names: dict[str, str | None] | None = None,
    caller_reports_download_outages: bool = False,
    outage_sink: dict[str, int] | None = None,
    on_insert_in_session: Callable[[Any], None] | None = None,
    on_ready_in_session: Callable[[Any, AddResult], None] | None = None,
) -> AddResult:
    """Add the chosen converted supplements using a listing the caller already holds.

    Sends no reference lookup and no artifact-list request to the provider; only
    the chosen files' downloads (converted text, plus the original PDF per PDF
    supplement) remain. Validates paper provenance, per-artifact provider and
    reference bindings, and caller authorization on every entry, and never falls
    back to calling ``list_files_for_paper``.
    """

    from src.lib.document_sources.file_listing_service import FileListingUnavailable

    _validate_chosen_files(files)
    if not isinstance(listing, FileListing):
        raise SupplementAddError("listing_invalid")
    if listing.provider != provider.provider_id:
        raise SupplementAddError("listing_provider_mismatch")
    token = (request_context.curator_token or "").strip()
    if not token:
        raise FileListingUnavailable("document_source_curator_token_unavailable")
    paper = await _prepare_paper_for_add(document_id, owner_user_id)
    paper_provider = (paper.source_provider or "").strip().lower()
    if paper_provider != provider.provider_id.strip().lower():
        raise FileListingUnavailable("not_imported_from_provider")
    if paper.reference_source is CurationDocumentReferenceSource.CURATOR_LINK:
        if not paper.source_provider_reference_curie:
            raise FileListingUnavailable("paper_reference_incomplete")
        if (
            (listing.reference_curie or "").strip().upper()
            != paper.source_provider_reference_curie.strip().upper()
        ):
            raise FileListingUnavailable("paper_reference_mismatch")
    else:
        if not paper.source_provider_reference_id or not paper.source_provider_reference_curie:
            raise FileListingUnavailable("paper_reference_incomplete")
        if listing.reference_id != paper.source_provider_reference_id:
            raise FileListingUnavailable("paper_reference_mismatch")
    authorized_files = _validate_and_filter_prebuilt_listing(
        listing,
        provider_id=provider.provider_id,
        paper=paper,
        authorized_group_ids=tuple(request_context.authorized_group_ids),
    )
    result = await _add_files_using_listing(
        document_id,
        owner_user_id,
        request_context,
        files,
        paper=paper,
        listed_files=authorized_files,
        provider=provider,
        weaviate_client=weaviate_client,
        stage_checkpoint=stage_checkpoint,
        commit_state=commit_state,
        settled_outcomes=settled_outcomes,
        display_names=display_names,
        caller_reports_download_outages=caller_reports_download_outages,
        outage_sink=outage_sink,
        on_insert_in_session=on_insert_in_session,
        on_ready_in_session=on_ready_in_session,
    )
    if not result.added and not caller_reports_download_outages:
        # No ready-file commit reported this import's download outages.
        _report_add_download_outages(result)
    return result


async def _add_files_using_listing(
    document_id: UUID,
    owner_user_id: int,
    request_context: DocumentSourceRequestContext,
    files: Sequence[ChosenFile],
    *,
    paper: _PaperState,
    listed_files: Sequence[ListedFile],
    provider: DocumentSourceProvider,
    weaviate_client: Any,
    stage_checkpoint: Checkpoint,
    commit_state: SupplementAddCommit | None = None,
    complete_job_id: UUID | None = None,
    settled_outcomes: dict[str, FileOutcome] | None = None,
    display_names: dict[str, str | None] | None = None,
    caller_reports_download_outages: bool = False,
    outage_sink: dict[str, int] | None = None,
    on_insert_in_session: Callable[[Any], None] | None = None,
    on_ready_in_session: Callable[[Any, AddResult], None] | None = None,
) -> AddResult:
    from src.lib.openai_agents.config import (
        get_document_max_files_per_paper,
        get_document_paper_max_text_bytes,
    )

    listed_by_id = {item.provider_file_id: item for item in listed_files}
    if any(chosen.provider_file_id in paper.removed_provider_file_ids for chosen in files):
        raise FileRemovalUnfinished(document_id)
    if any(
        cid in paper.removed_provider_file_ids
        for chosen in files
        if (listed := listed_by_id.get(chosen.provider_file_id)) is not None
        for cid in _listed_copy_ids(listed)
    ):
        raise FileRemovalUnfinished(document_id)
    if display_names is not None:
        for item in listed_files:
            display_names[item.provider_file_id] = _public_display_name(item)
    listing_order = {item.provider_file_id: index for index, item in enumerate(listed_files)}
    # In listing order (the tab order the new files take); files no longer listed go last.
    ordered = sorted(files, key=lambda chosen: listing_order.get(chosen.provider_file_id, len(listing_order)))

    max_files = get_document_max_files_per_paper()
    max_text_bytes = get_document_paper_max_text_bytes()
    limits = current_file_check_limits()
    token = (request_context.curator_token or "").strip()

    outcomes: dict[str, FileOutcome] = settled_outcomes if settled_outcomes is not None else {}
    accepted: list[_Accepted] = []
    commit = commit_state if commit_state is not None else SupplementAddCommit()
    try:
        await _check_and_write(
            ordered, listed_by_id, outcomes, accepted,
            document_id=document_id, owner_user_id=owner_user_id, paper=paper, provider=provider,
            token=token, limits=limits, max_files=max_files, max_text_bytes=max_text_bytes,
            weaviate_client=weaviate_client, stage_checkpoint=stage_checkpoint,
            commit_state=commit,
            complete_job_id=complete_job_id,
            caller_reports_download_outages=caller_reports_download_outages,
            outage_sink=outage_sink,
            on_insert_in_session=on_insert_in_session,
            on_ready_in_session=on_ready_in_session,
        )
    finally:
        for item in accepted:
            if item.pdf is not None:
                item.pdf.file.close()
    return commit.result if commit.result is not None else AddResult(
        files=tuple(outcomes[chosen.provider_file_id] for chosen in ordered)
    )


async def _check_and_write(
    ordered: Sequence[ChosenFile],
    listed_by_id: dict[str, ListedFile],
    outcomes: dict[str, FileOutcome],
    accepted: list[_Accepted],
    *,
    document_id: UUID,
    owner_user_id: int,
    paper: _PaperState,
    provider: DocumentSourceProvider,
    token: str,
    limits: FileCheckLimits,
    max_files: int,
    max_text_bytes: int,
    weaviate_client: Any,
    stage_checkpoint: Checkpoint,
    commit_state: SupplementAddCommit,
    complete_job_id: UUID | None = None,
    caller_reports_download_outages: bool = False,
    outage_sink: dict[str, int] | None = None,
    on_insert_in_session: Callable[[Any], None] | None = None,
    on_ready_in_session: Callable[[Any, AddResult], None] | None = None,
) -> None:
    from src.lib.openai_agents.config import get_document_file_max_pdf_bytes

    pdf_cap = get_document_file_max_pdf_bytes()
    file_count = paper.file_count
    text_total = paper.ready_text_bytes
    provenance_outage_count = 0
    try:
        for chosen in ordered:
            await stage_checkpoint("checking_files")
            file_id = chosen.provider_file_id
            listed = listed_by_id.get(file_id)
            if listed is None:
                outcomes[file_id] = FileOutcome(file_id, "left_out", FileReason.FILE_NOT_IN_REFERENCE)
                continue
            public_display_name = _public_display_name(listed)
            storage_name = _storage_display_name(listed)

            def left_out(reason: FileReason, measured: int | None = None, limit: int | None = None) -> FileOutcome:
                return FileOutcome(
                    file_id, "left_out", reason, measured_value=measured, limit_value=limit,
                    display_name=public_display_name,
                )

            if listed.in_this_paper or any(cid in paper.live_provider_file_ids for cid in _listed_copy_ids(listed)):
                outcomes[file_id] = left_out(FileReason.ALREADY_IN_PAPER)
                continue
            if listed.status is not ListedFileStatus.READY or listed.converted_artifact is None or listed.file_role is None:
                outcomes[file_id] = left_out(FileReason.FILE_NOT_TICKABLE)
                continue
            if listed.file_role != FILE_ROLE_SUPPLEMENT:
                # A paper's main file is never added to an existing paper.
                outcomes[file_id] = left_out(FileReason.FILE_NOT_TICKABLE)
                continue
            if (
                normalize_md5(listed.converted_md5) != normalize_md5(chosen.converted_md5)
                or normalize_md5(listed.md5) != normalize_md5(chosen.md5)
            ):
                outcomes[file_id] = left_out(FileReason.FILE_CHANGED_SINCE_LISTED)
                continue
            if file_count + 1 > max_files:
                outcomes[file_id] = left_out(FileReason.PAPER_FILE_LIMIT, file_count + 1, max_files)
                continue

            checked = await _download_and_check(
                provider, listed, token=token, limits=limits,
            )
            if isinstance(checked, FileOutcome):
                outcomes[file_id] = left_out(checked.reason_code, checked.measured_value, checked.limit_value)
                continue
            markdown = checked.markdown
            sha256 = checked.raw_sha256
            stored_sha256 = checked.stored_sha256
            sheet_summary = checked.sheet_summary

            pdf = None
            if listed.source_artifact.artifact_format is SourceArtifactFormat.PDF:
                # A PDF supplement is added with its PDF, never as text alone (N3).
                # Download and hash it before preparing elements so page provenance
                # is verified against the exact retained PDF SHA-256.
                spooled = await _download_pdf(provider, listed, token=token, cap=pdf_cap)
                if isinstance(spooled, FileOutcome):
                    outcomes[file_id] = left_out(spooled.reason_code, spooled.measured_value, spooled.limit_value)
                    continue
                pdf = spooled

            try:
                page_provenance_raw = None
                if listed.page_provenance_artifact is not None and pdf is not None:
                    page_provenance_raw, is_outage = await _download_page_provenance(
                        provider,
                        listed.page_provenance_artifact,
                        token=token,
                        context_id=listed.provider_file_id,
                    )
                    if is_outage:
                        provenance_outage_count += 1

                prepared = await _prepare(
                    listed,
                    markdown,
                    provider=provider,
                    document_id=document_id,
                    display_name=storage_name,
                    page_provenance=page_provenance_raw,
                    expected_pdf_sha256=pdf.sha256 if pdf is not None else None,
                )
                if prepared is None:
                    if pdf is not None:
                        pdf.file.close()
                    outcomes[file_id] = left_out(FileReason.MARKDOWN_INVALID)
                    continue
                if text_total + prepared.text_bytes > max_text_bytes:
                    if pdf is not None:
                        pdf.file.close()
                    outcomes[file_id] = left_out(
                        FileReason.PAPER_TEXT_LIMIT,
                        text_total + prepared.text_bytes,
                        max_text_bytes,
                    )
                    continue
            except BaseException:
                if pdf is not None:
                    pdf.file.close()
                raise

            text_total += prepared.text_bytes
            file_count += 1
            accepted.append(_Accepted(
                listed=listed,
                storage_name=storage_name,
                public_display_name=public_display_name,
                markdown=markdown,
                sha256=sha256,
                prepared=prepared,
                file_id=uuid.uuid4(),
                pdf=pdf,
                stored_sha256=stored_sha256,
                sheet_summary=sheet_summary,
            ))
    finally:
        if provenance_outage_count:
            if caller_reports_download_outages and outage_sink is not None:
                outage_sink["provenance_unavailable_count"] = (
                    outage_sink.get("provenance_unavailable_count", 0) + provenance_outage_count
                )
            else:
                report_download_outage(
                    component="document_files",
                    operation="supplement_page_provenance_download_unavailable",
                    message="Document source unavailable while downloading supplement page provenance",
                    counts={"unavailable_count": provenance_outage_count},
                )

    if accepted:
        skipped = await _write(
            accepted,
            document_id=document_id,
            owner_user_id=owner_user_id,
            paper=paper,
            weaviate_client=weaviate_client,
            stage_checkpoint=stage_checkpoint,
            commit_state=commit_state,
            ordered=ordered,
            outcomes=outcomes,
            complete_job_id=complete_job_id,
            caller_reports_download_outages=caller_reports_download_outages,
            on_insert_in_session=on_insert_in_session,
            on_ready_in_session=on_ready_in_session,
        )
        for item in accepted:
            provider_file_id = item.listed.provider_file_id
            if provider_file_id in skipped:
                reason, measured, limit = skipped[provider_file_id]
                outcomes[provider_file_id] = FileOutcome(
                    provider_file_id,
                    "left_out",
                    reason,
                    measured_value=measured,
                    limit_value=limit,
                    display_name=item.public_display_name,
                )
            else:
                outcomes[provider_file_id] = FileOutcome(
                    provider_file_id,
                    "added",
                    file_id=item.file_id,
                    display_name=item.public_display_name,
                )


def _spool_directory() -> Path:
    """Where accepted supplement PDFs wait: on the document storage volume, not system temp."""

    from src.config import get_pdf_storage_path
    from src.lib.storage_permissions import ensure_writable_directory

    return ensure_writable_directory(Path(get_pdf_storage_path()) / ".add_spool")


def _spool_pdf(content: bytes, *, listed_md5: str | None, spool: Path) -> _SpooledPdf | FileReason:
    """Check one downloaded supplement PDF and move it out of memory (runs in a worker thread).

    Structural checks only: the listing's MD5, then a page count of at least one.
    """

    from src.lib.pipeline.upload import pdf_page_count

    expected_md5 = normalize_md5(listed_md5)
    if not expected_md5 or hashlib.md5(content).hexdigest() != expected_md5:
        return FileReason.FILE_CHANGED_SINCE_LISTED
    try:
        page_count = pdf_page_count(io.BytesIO(content))
    except Exception:  # noqa: BLE001 - untrusted bytes: any parser error means "not a readable PDF"
        return FileReason.PDF_INVALID
    if page_count < 1:
        return FileReason.PDF_INVALID
    spooled = tempfile.TemporaryFile(dir=spool)
    spooled.write(content)
    spooled.flush()
    return _SpooledPdf(
        file=spooled, sha256=hashlib.sha256(content).hexdigest(), size=len(content), page_count=page_count,
    )


async def _download_pdf(
    provider: DocumentSourceProvider, listed: ListedFile, *, token: str, cap: int,
) -> _SpooledPdf | FileOutcome:
    """Download a supplement's original PDF with the curator's login, within the shared limit.

    A read of a file the provider lists; it never asks the provider to convert anything.
    """

    spool = await asyncio.to_thread(_spool_directory)
    left_out = lambda reason, limit=None: FileOutcome(  # noqa: E731
        listed.provider_file_id, "left_out", reason, limit_value=limit,
    )
    expected_md5 = normalize_md5(listed.md5)
    if not expected_md5:
        # Without the provider's MD5 the bytes cannot be matched to what was listed.
        return left_out(FileReason.FILE_NOT_TICKABLE)
    try:
        outcome = await download_provider_file(
            provider, listed.provider_file_id, request_bearer_token=token, max_bytes=cap,
            use=lambda content: _spool_pdf(content, listed_md5=expected_md5, spool=spool),
        )
    except DocumentSourceLoginExpired:
        raise
    except DocumentSourceError:
        return left_out(FileReason.SOURCE_DOWNLOAD_FAILED)
    failure_codes = {
        ProviderFileDownloadFailure.TOO_LARGE: FileReason.PDF_TOO_LARGE,
        ProviderFileDownloadFailure.MISSING: FileReason.SOURCE_FILE_MISSING,
        ProviderFileDownloadFailure.UNAVAILABLE: FileReason.SOURCE_UNAVAILABLE,
        ProviderFileDownloadFailure.ACCESS_DENIED: FileReason.PDF_ACCESS_DENIED,
    }
    if outcome.failure is not None:
        return left_out(failure_codes[outcome.failure], outcome.limit_value)
    assert outcome.result is not None
    if isinstance(outcome.result, FileReason):
        return left_out(outcome.result)
    return outcome.result


async def _download_and_check(
    provider: DocumentSourceProvider,
    listed: ListedFile,
    *,
    token: str,
    limits: FileCheckLimits,
) -> _CheckedText | FileOutcome:
    """Download the converted text with the curator's login and run the stored or new checks."""

    from src.lib.document_sources.file_listing_service import _stores

    converted = listed.converted_artifact
    assert converted is not None
    profile = FileProfile(
        single_title_required=listed.single_title_required,
        per_worksheet_checks=listed.per_worksheet_checks,
    )
    download_cap = limits.download_cap_for(profile)
    load, save = _stores(provider.provider_id)
    md5 = normalize_md5(converted.md5sum)
    if not md5:
        return FileOutcome(listed.provider_file_id, "left_out", FileReason.FILE_NOT_TICKABLE)
    version = limits.assessment_version(profile)
    stored = await asyncio.to_thread(load, converted.artifact_id, md5, version)
    if stored is not None and stored.refused:
        # Refused before for this exact text and check version: not downloaded again.
        return FileOutcome(
            listed.provider_file_id, "left_out", stored.reason,
            measured_value=stored.measured_value, limit_value=stored.limit_value,
        )

    def use(content: bytes):
        if hashlib.md5(content).hexdigest() != md5:
            return FileOutcome(listed.provider_file_id, "left_out", FileReason.FILE_CHANGED_SINCE_LISTED)
        assessment = stored if stored is not None else assess_converted_file(content, profile, limits)
        return content, hashlib.sha256(content).hexdigest(), assessment

    try:
        outcome = await download_provider_file(
            provider, converted.artifact_id, request_bearer_token=token, max_bytes=download_cap, use=use,
        )
    except DocumentSourceLoginExpired:
        raise
    except DocumentSourceError:
        return FileOutcome(listed.provider_file_id, "left_out", FileReason.SOURCE_DOWNLOAD_FAILED)
    failure_codes = {
        ProviderFileDownloadFailure.TOO_LARGE: FileReason.TOO_LARGE,
        ProviderFileDownloadFailure.MISSING: FileReason.SOURCE_FILE_MISSING,
        ProviderFileDownloadFailure.UNAVAILABLE: FileReason.SOURCE_UNAVAILABLE,
        ProviderFileDownloadFailure.ACCESS_DENIED: FileReason.ACCESS_DENIED,
    }
    if outcome.failure is not None:
        return FileOutcome(
            listed.provider_file_id, "left_out", failure_codes[outcome.failure], limit_value=outcome.limit_value,
        )
    assert outcome.result is not None
    if isinstance(outcome.result, FileOutcome):
        return outcome.result
    content, raw_sha256, assessment = outcome.result
    if stored is None:
        await asyncio.to_thread(save, converted.artifact_id, md5, version, assessment)
    if assessment.refused:
        return FileOutcome(
            listed.provider_file_id, "left_out", assessment.reason,
            measured_value=assessment.measured_value, limit_value=assessment.limit_value,
        )
    # R2 passed, so the bytes are valid UTF-8.
    raw_markdown = content.decode("utf-8")
    filtered_markdown = filter_workbook_markdown(raw_markdown, assessment)
    stored_sha256 = (
        raw_sha256
        if filtered_markdown == raw_markdown
        else hashlib.sha256(filtered_markdown.encode("utf-8")).hexdigest()
    )
    return _CheckedText(
        markdown=filtered_markdown,
        raw_sha256=raw_sha256,
        stored_sha256=stored_sha256,
        sheet_summary=assessment.sheet_summary,
    )


async def _download_page_provenance(
    provider: DocumentSourceProvider,
    provenance_artifact: SourceArtifact,
    *,
    token: str,
    context_id: str,
) -> tuple[bytes | None, bool]:
    """Download optional supplement page provenance, returning ``(bytes, is_outage)``.

    Re-raises ``DocumentSourceLoginExpired`` (401). Missing or forbidden sidecars
    log a sanitized warning without outage reporting; availability/5xx errors mark
    ``is_outage=True`` so the caller reports the outage once while continuing
    without page numbers.
    """

    async with _download_limiter():
        try:
            content = await provider.download_artifact(
                provenance_artifact.artifact_id,
                request_bearer_token=token,
            )
            return content, False
        except DocumentSourceLoginExpired:
            raise
        except (DocumentSourceArtifactNotFound, DocumentSourceAccessDenied) as exc:
            logger.warning(
                "Provider page provenance unavailable for supplement %s (%s); "
                "continuing without page numbers",
                context_id,
                type(exc).__name__,
                extra={"sentry_skip_event": True},
            )
            return None, False
        except DocumentSourceError as exc:
            logger.warning(
                "Provider page provenance download failed for supplement %s (%s); "
                "continuing without page numbers",
                context_id,
                type(exc).__name__,
                extra={"sentry_skip_event": True},
            )
            return None, True


async def _prepare(
    listed: ListedFile,
    markdown: str,
    *,
    provider: DocumentSourceProvider,
    document_id: UUID,
    display_name: str,
    page_provenance: bytes | str | None = None,
    expected_pdf_sha256: str | None = None,
):
    """Clean up, section by structure and chunk one file. ``None`` when its text cannot be read."""

    from src.lib.document_sources.ingestion import (
        DocumentSourceMarkdownValidationError,
        prepare_file_pieces,
        provider_markdown_to_pipeline_elements,
        structural_sections,
    )
    from src.lib.pipeline.text_cleanup import run_text_cleanup
    from src.models.strategy import ChunkingStrategy

    try:
        if page_provenance is not None:
            elements, _warnings = await run_text_cleanup(
                provider_markdown_to_pipeline_elements,
                markdown,
                (),
                provider=provider,
                page_provenance=page_provenance,
                expected_pdf_sha256=expected_pdf_sha256,
                context_id=listed.provider_file_id,
                log_id=listed.provider_file_id,
            )
        else:
            elements, _warnings = await run_text_cleanup(
                provider_markdown_to_pipeline_elements,
                markdown,
                (),
                provider=provider,
                log_id=listed.provider_file_id,
            )
    except DocumentSourceMarkdownValidationError:
        return None
    return await prepare_file_pieces(
        elements,
        document_id=str(document_id),
        sectioning=structural_sections(
            file_title_is_first_heading=listed.single_title_required, fallback_section=display_name,
        ),
        strategy=ChunkingStrategy.get_research_strategy(),
    )


def _report_supplement_failure(
    exc: BaseException,
    *,
    operation: str,
    message: str,
    level: Literal["fatal", "error", "warning", "info", "debug"] = "error",
    extra_context: Mapping[str, Any] | None = None,
) -> None:
    from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
    from src.lib.observability.sentry import exception_chain_already_captured

    if exception_chain_already_captured(exc):
        return
    log_level = logging.WARNING if level == "warning" else logging.ERROR
    logger.log(
        log_level,
        "%s (%s)",
        message,
        type(exc).__name__,
        extra={"sentry_skip_event": True},
    )
    context: dict[str, Any] = {"exception_type": type(exc).__name__}
    if extra_context:
        context.update(extra_context)
    try:
        report_runtime_exception(
            sanitized_runtime_error(message),
            component="document_files",
            operation=operation,
            level=level,
            context=context,
            fingerprint=[operation],
            include_request=False,
        )
    except Exception:
        logger.warning("Supplement failure reporting unavailable", extra={"sentry_skip_event": True})


async def _drain_after_cancel(
    work: Awaitable[Any],
    *,
    operation: str = "supplement_add_cancelled_mutation_failed",
    message: str = "Supplement mutation failed during cancellation",
) -> None:
    """Finish outstanding work and report a discarded failure before the caller re-raises cancellation."""
    from src.lib.exceptions import PDFCancellationError

    async def drain() -> None:
        try:
            await work
        except (asyncio.CancelledError, PDFCancellationError, FileRemovalUnfinished):
            # A chunk writer can finish its own cancellation and failure reporting;
            # curator cancellation and a concurrent unfinished removal are expected.
            pass
        except Exception as exc:
            _report_supplement_failure(exc, operation=operation, message=message)

    finalizer = asyncio.create_task(drain())
    while not finalizer.done():
        try:
            await asyncio.shield(finalizer)
        except asyncio.CancelledError:
            continue
    finalizer.result()


async def _finish_mutation(
    mutation: Coroutine[Any, Any, _T],
    *,
    operation: str = "supplement_add_cancelled_mutation_failed",
    message: str = "Supplement mutation failed during cancellation",
) -> _T:
    """Keep ownership of an executor-backed mutation until rollback can safely run."""
    task = asyncio.create_task(mutation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await _drain_after_cancel(task, operation=operation, message=message)
        raise


async def _store_supplement_pieces(item: _Accepted, document_id: UUID, subject: str, weaviate_client: Any) -> None:
    from src.lib.document_sources.ingestion import store_file_pieces

    # The reservation thread cannot be interrupted. At the vector storage checkpoint
    # the pipeline takes ownership and must receive cancellation to drain its chunk writer.
    storing = False
    cancelled = False

    async def range_reserved(_stage: str) -> None:
        nonlocal storing
        if cancelled:
            raise asyncio.CancelledError
        storing = True

    task = asyncio.create_task(store_file_pieces(
        item.prepared, document_id=str(document_id), file_id=item.file_id, user_id=subject,
        weaviate_client=weaviate_client, added_to_finished_paper=True, stage_checkpoint=range_reserved,
    ))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled = True
        if storing:
            task.cancel()
        await _drain_after_cancel(task)
        raise


def _report_add_download_outages(result: AddResult) -> None:
    unavailable = sum(item.reason_code is FileReason.SOURCE_UNAVAILABLE for item in result.files)
    if unavailable:
        report_download_outage(
            component="document_files",
            operation="supplement_add_download_unavailable",
            message="Document source unavailable for some chosen supplements",
            counts={
                "unavailable_count": unavailable,
                "added_count": len(result.added),
                "chosen_count": len(result.files),
            },
        )


async def _write(
    accepted: list[_Accepted],
    *,
    document_id: UUID,
    owner_user_id: int,
    paper: _PaperState,
    weaviate_client: Any,
    stage_checkpoint: Checkpoint,
    commit_state: SupplementAddCommit,
    ordered: Sequence[ChosenFile],
    outcomes: Mapping[str, FileOutcome],
    complete_job_id: UUID | None = None,
    caller_reports_download_outages: bool = False,
    on_insert_in_session: Callable[[Any], None] | None = None,
    on_ready_in_session: Callable[[Any, AddResult], None] | None = None,
) -> dict[str, tuple[FileReason, int | None, int | None]]:
    from src.lib.document_files.service import DocumentFileError, mark_files_ready
    from src.lib.document_sources.ingestion import _save_processed_json, _save_source_markdown
    from src.lib.exceptions import PDFCancellationError

    subject = paper.owner_subject
    written: list[_Accepted] = list(accepted)
    committed_result: AddResult | None = None

    async def commit() -> None:
        assert committed_result is not None
        sizes = {item.file_id: item.prepared.text_bytes for item in written}
        if complete_job_id is not None:
            from src.lib.pdf_jobs.service import mark_completed_in_session
            from src.models.sql.pdf_processing_job import PdfJobStatus

            target_job_id = complete_job_id
            message = _MESSAGE_ADDED.format(
                added=len(committed_result.added),
                chosen=len(committed_result.files),
            )
            metadata = {"supplements": _supplement_entries(committed_result)}

            def complete_job_in_session(session: Any) -> None:
                job, updated = mark_completed_in_session(
                    session,
                    job_id=target_job_id,
                    document_id=document_id,
                    reject_if_cancelled=True,
                    message=message,
                    metadata=metadata,
                )
                if (
                    job is not None
                    and job.document_id == document_id
                    and job.cancel_requested
                    and job.status != PdfJobStatus.COMPLETED.value
                ):
                    raise PDFCancellationError("Processing cancelled by user request")
                if job is None or job.document_id != document_id or not updated:
                    raise DocumentFileError("Supplement add job is not active")

            await asyncio.to_thread(
                mark_files_ready,
                sizes,
                on_ready_in_session=complete_job_in_session,
            )
        elif on_ready_in_session is not None:
            await asyncio.to_thread(
                mark_files_ready,
                sizes,
                on_ready_in_session=lambda session: on_ready_in_session(session, committed_result),
            )
        else:
            await asyncio.to_thread(mark_files_ready, sizes)
        commit_state.committed = True
        commit_state.result = committed_result
        if not caller_reports_download_outages:
            _report_add_download_outages(committed_result)
        try:
            await _after_add(document_id, subject, weaviate_client)
        except Exception as exc:
            # The files are readable. Only the paper's index counts or cache may be stale.
            _report_after_add_failure(exc, document_id)

    # The rows are written first, naming their files, so a process that dies before the
    # files are written still leaves rows the stale sweep and the next add can clean up.
    planned = [
        (item, f"{subject}/source_markdown/{item.file_id}.md", f"{subject}/processed_json/{item.file_id}.json")
        for item in written
    ]
    pdf_paths = {
        item.file_id: f"{subject}/{document_id}/supplement_pdf/{item.file_id}.pdf"
        for item in written if item.pdf is not None
    }
    planned_paths = [
        path for _, markdown_path, processed_path in planned for path in (markdown_path, processed_path)
    ] + list(pdf_paths.values())
    try:
        await stage_checkpoint("saving_files")
        rows = [
            _new_row(item, document_id=document_id, owner_user_id=owner_user_id, tab_order=tab_order,
                     markdown_path=markdown_path, processed_path=processed_path,
                     pdf_path=pdf_paths.get(item.file_id))
            for tab_order, (item, markdown_path, processed_path) in enumerate(planned, start=paper.next_tab_order)
        ]
        copy_ids_by_file = {item.listed.provider_file_id: _listed_copy_ids(item.listed) for item in written}
        text_bytes_by_file = {item.listed.provider_file_id: item.prepared.text_bytes for item in written}
        insert_kwargs: dict[str, Any] = {}
        if on_insert_in_session is not None:
            insert_kwargs["on_insert_in_session"] = on_insert_in_session
        if getattr(paper, "reference_source", None) is CurationDocumentReferenceSource.CURATOR_LINK:
            insert_kwargs["expected_curator_link"] = (
                paper.source_provider or "",
                paper.source_provider_reference_curie or "",
            )
        skipped = await _finish_mutation(
            asyncio.to_thread(
                _insert_rows, document_id, rows, copy_ids_by_file, text_bytes_by_file, **insert_kwargs,
            )
        )
        if not isinstance(skipped, Mapping):
            raise TypeError("_insert_rows must return a mapping of skipped provider file ids")
        if skipped:
            written = [item for item in written if item.listed.provider_file_id not in skipped]
            planned = [entry for entry in planned if entry[0].listed.provider_file_id not in skipped]
            pdf_paths = {
                item.file_id: path for item in written
                if (path := pdf_paths.get(item.file_id)) is not None
            }
            planned_paths = [
                path for _, markdown_path, processed_path in planned for path in (markdown_path, processed_path)
            ] + list(pdf_paths.values())
            if not written:
                return skipped
        committed_outcomes = dict(outcomes)
        for item in accepted:
            provider_file_id = item.listed.provider_file_id
            if provider_file_id in skipped:
                reason, measured, limit = skipped[provider_file_id]
                committed_outcomes[provider_file_id] = FileOutcome(
                    provider_file_id,
                    "left_out",
                    reason,
                    measured_value=measured,
                    limit_value=limit,
                    display_name=item.public_display_name,
                )
            else:
                committed_outcomes[provider_file_id] = FileOutcome(
                    provider_file_id,
                    "added",
                    file_id=item.file_id,
                    display_name=item.public_display_name,
                )
        committed_result = AddResult(
            files=tuple(committed_outcomes[chosen.provider_file_id] for chosen in ordered)
        )
        for item, markdown_path, processed_path in planned:
            saved_markdown = await _finish_mutation(
                _save_source_markdown(markdown=item.markdown, file_id=item.file_id, user_id=subject)
            )
            saved_json = await _finish_mutation(
                _save_processed_json(elements=item.prepared.elements, file_id=item.file_id, user_id=subject)
            )
            if (saved_markdown, saved_json) != (markdown_path, processed_path):
                raise SupplementAddError("stored_file_path_mismatch")
            if item.pdf is not None:
                await _finish_mutation(asyncio.to_thread(_save_supplement_pdf, item.pdf.file, pdf_paths[item.file_id]))
        for item in written:
            await stage_checkpoint("vector_storage")
            await _store_supplement_pieces(item, document_id, subject, weaviate_client)
        await stage_checkpoint("finishing")
        await _finish_mutation(commit())
        return skipped
    except BaseException as exc:
        if not commit_state.committed:
            rollback = _undo(
                document_id,
                subject,
                [item.file_id for item in written],
                planned_paths,
                caller_reports_failure=True,
            )
            if isinstance(exc, (asyncio.CancelledError, PDFCancellationError)):
                await _drain_after_cancel(
                    rollback,
                    operation="supplement_add_cancelled_rollback_failed",
                    message="Supplement rollback failed during cancellation",
                )
            else:
                try:
                    await _finish_mutation(
                        rollback,
                        operation="supplement_add_cancelled_rollback_failed",
                        message="Supplement rollback failed during cancellation",
                    )
                except asyncio.CancelledError:
                    if isinstance(exc, Exception):
                        _report_supplement_failure(
                            exc,
                            operation="supplement_add_displaced_write_failed",
                            message="Supplement write failed before cancellation",
                        )
                    raise
        raise


def _save_supplement_pdf(spooled: BinaryIO, relative_path: str) -> None:
    """Copy a spooled supplement PDF to its stored path under the owner's folder."""

    import shutil

    from src.config import get_pdf_storage_path
    from src.lib.storage_permissions import ensure_writable_directory

    target = Path(get_pdf_storage_path()) / relative_path
    ensure_writable_directory(target.parent)
    spooled.seek(0)
    with open(target, "wb") as stored:
        shutil.copyfileobj(spooled, stored)


def _report_after_add_failure(exc: Exception, document_id: UUID) -> None:
    from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error

    message = f"Updating the paper after an add failed ({type(exc).__name__})"
    logger.warning(message, extra={"sentry_skip_event": True})
    try:
        report_runtime_exception(
            sanitized_runtime_error(message),
            component="document_files",
            operation="supplement_add_finish_failed",
            level="warning",
            context={"document_id": str(document_id)},
            fingerprint=["supplement_add_finish_failed"],
            include_request=False,
        )
    except Exception:
        logger.warning("Supplement failure reporting unavailable", extra={"sentry_skip_event": True})


def _new_row(
    item: _Accepted,
    *,
    document_id: UUID,
    owner_user_id: int,
    tab_order: int,
    markdown_path: str,
    processed_path: str,
    pdf_path: str | None = None,
) -> PDFDocumentFile:
    from datetime import datetime, timezone

    original = item.listed.source_artifact
    converted = item.listed.converted_artifact
    assert converted is not None
    if item.pdf is not None:
        assert pdf_path is not None
        # A PDF supplement: the viewer shows its stored PDF; its pieces come from the text.
        stored = {
            "display_mode": DISPLAY_MODE_LOCAL_PDF, "file_path": pdf_path,
            "file_hash": _scoped_file_hash(owner_user_id, item.pdf.sha256), "file_size": item.pdf.size,
            "page_count": item.pdf.page_count, "source_provider_pdf_artifact_id": original.artifact_id,
        }
    else:
        content_sha256 = item.stored_sha256 or item.sha256
        stored = {
            "display_mode": DISPLAY_MODE_TEXT, "file_path": markdown_path,
            "file_hash": _scoped_file_hash(owner_user_id, content_sha256),
            "file_size": len(item.markdown.encode("utf-8")), "page_count": None,
        }
    return PDFDocumentFile(
        id=item.file_id,
        document_id=document_id,
        role=FILE_ROLE_SUPPLEMENT,
        display_name=item.storage_name,
        status=FILE_STATUS_PENDING,
        tab_order=tab_order,
        **stored,
        processed_json_path=processed_path,
        source_markdown_path=markdown_path,
        source_provider_source_file_id=original.artifact_id,
        source_provider_converted_artifact_id=converted.artifact_id,
        source_md5=normalize_md5(original.md5sum),
        source_converted_artifact_sha256=item.sha256,
        source_file_class=str(converted.metadata.get("file_class") or converted.role.value),
        source_file_extension=str(converted.metadata.get("file_extension") or converted.artifact_format.value),
        source_artifact_status=converted.status.value,
        source_import_status="processing",
        source_imported_at=datetime.now(timezone.utc),
        source_access_scope=original.access_policy.scope.value,
        source_access_group_ids=list(original.access_policy.group_ids),
        sheet_summary=item.sheet_summary.to_dict() if item.sheet_summary is not None else None,
    )


def _paper_state(document_id: UUID, owner_user_id: int) -> _PaperState:
    from src.lib.document_files.service import FileRangeMissingError
    from src.models.sql.database import SessionLocal
    from src.models.sql.user import User
    from src.services.document_access import require_owned_document

    with SessionLocal() as session:
        paper: PDFDocument = require_owned_document(
            session, document_id, owner_user_id, include_reference_link=True,
        )
        subject = session.scalar(select(User.auth_sub).where(User.id == owner_user_id))
        if not subject:
            raise SupplementAddError("owner_without_subject")
        # Failed leftovers and files being removed never count against the paper's limits.
        live = [row for row in paper.files if row.status not in _NOT_LIVE]
        ready_bytes = 0
        for row in live:
            if row.status == FILE_STATUS_READY:
                if row.text_bytes is None:
                    raise FileRangeMissingError(f"Ready file {row.id} has no measured text size")
                ready_bytes += row.text_bytes
            elif row.text_bytes is not None:
                ready_bytes += row.text_bytes
        leftovers = tuple(
            _Leftover.from_row(row)
            for row in paper.files
            if row.status == FILE_STATUS_FAILED and row.role == FILE_ROLE_SUPPLEMENT
        )
        live_provider_file_ids = frozenset(
            identifier
            for row in live
            for identifier in (row.source_provider_source_file_id, row.source_provider_pdf_artifact_id)
            if identifier
        )
        removed_provider_file_ids = frozenset(
            identifier
            for row in paper.files
            if row.status == FILE_STATUS_REMOVED
            for identifier in (row.source_provider_source_file_id, row.source_provider_pdf_artifact_id)
            if identifier
        )
        from src.lib.document_sources.file_listing_service import resolve_paper_provider_reference

        (
            resolved_provider,
            resolved_reference_id,
            resolved_reference_curie,
            resolved_reference_source,
        ) = resolve_paper_provider_reference(paper)
        return _PaperState(
            owner_subject=subject,
            status=paper.status,
            file_count=len(live),
            ready_text_bytes=ready_bytes,
            next_tab_order=max((row.tab_order for row in paper.files), default=-1) + 1,
            leftovers=leftovers,
            source_provider=resolved_provider,
            source_provider_reference_id=resolved_reference_id,
            source_provider_reference_curie=resolved_reference_curie,
            live_provider_file_ids=live_provider_file_ids,
            removed_provider_file_ids=removed_provider_file_ids,
            reference_source=resolved_reference_source,
        )


def _row_copy_ids(
    source_id: str | None,
    copy_ids_by_file: Mapping[str, tuple[str, ...]] | None,
) -> tuple[str, ...]:
    if not source_id:
        return ()
    if copy_ids_by_file is not None and source_id in copy_ids_by_file:
        known = copy_ids_by_file[source_id]
        return known if source_id in known else (source_id, *known)
    return (source_id,)


def _insert_rows(
    document_id: UUID,
    rows: list[PDFDocumentFile],
    copy_ids_by_file: Mapping[str, tuple[str, ...]] | None = None,
    text_bytes_by_file: Mapping[str, int] | None = None,
    *,
    expected_curator_link: tuple[str, str] | None = None,
    on_insert_in_session: Callable[[Any], None] | None = None,
) -> dict[str, tuple[FileReason, int | None, int | None]]:
    from src.lib.document_files.service import FileRangeMissingError
    from src.lib.document_sources.file_listing_service import FileListingUnavailable
    from src.lib.openai_agents.config import (
        get_document_max_files_per_paper,
        get_document_paper_max_text_bytes,
    )
    from src.models.sql.database import SessionLocal
    from src.models.sql.pdf_document import DocumentReferenceLink

    max_files = get_document_max_files_per_paper()
    max_text_bytes = get_document_paper_max_text_bytes()
    with SessionLocal() as session, session.begin():
        # Acquire PdfProcessingJob FOR UPDATE before PDFDocument FOR UPDATE to match
        # the canonical lock order used by stale recovery, cancellation, and mark_files_ready.
        if on_insert_in_session is not None:
            on_insert_in_session(session)
        # Serialize with other writers of the paper's files and curator reference link
        # mutations (which also lock PDFDocument FOR UPDATE).
        session.execute(select(PDFDocument.id).where(PDFDocument.id == document_id).with_for_update())
        if expected_curator_link is not None:
            expected_provider, expected_curie = expected_curator_link
            current_link = session.execute(
                select(DocumentReferenceLink).where(DocumentReferenceLink.document_id == document_id)
            ).scalar_one_or_none()
            if (
                current_link is None
                or (current_link.provider or "").strip().lower() != expected_provider.strip().lower()
            ):
                raise FileListingUnavailable("not_imported_from_provider")
            if (
                not expected_curie.strip()
                or (current_link.reference_curie or "").strip().upper() != expected_curie.strip().upper()
            ):
                raise FileListingUnavailable("paper_reference_mismatch")
        existing = session.execute(
            select(
                PDFDocumentFile.id,
                PDFDocumentFile.status,
                PDFDocumentFile.source_provider_source_file_id,
                PDFDocumentFile.source_provider_pdf_artifact_id,
                PDFDocumentFile.tab_order,
                PDFDocumentFile.text_bytes,
            ).where(PDFDocumentFile.document_id == document_id)
        ).all()
        removed_ids = {
            identifier
            for _, status, source_id, pdf_id, _, _ in existing
            if status == FILE_STATUS_REMOVED
            for identifier in (source_id, pdf_id)
            if identifier
        }
        active_ids = {
            identifier
            for _, status, source_id, pdf_id, _, _ in existing
            if status != FILE_STATUS_REMOVED
            for identifier in (source_id, pdf_id)
            if identifier
        }
        for row in rows:
            row_copy_ids = _row_copy_ids(row.source_provider_source_file_id, copy_ids_by_file)
            if any(cid in removed_ids for cid in row_copy_ids):
                raise FileRemovalUnfinished(document_id)
        skipped: dict[str, tuple[FileReason, int | None, int | None]] = {}
        to_insert: list[PDFDocumentFile] = []
        live_count = sum(1 for _, status, _, _, _, _ in existing if status not in _NOT_LIVE)
        reserved_text_bytes = 0
        for file_id, status, _, _, _, text_bytes in existing:
            if status == FILE_STATUS_READY:
                if text_bytes is None:
                    raise FileRangeMissingError(f"Ready file {file_id} has no measured text size")
                reserved_text_bytes += text_bytes
            elif status not in _NOT_LIVE and text_bytes is not None:
                # Include text bytes already reserved by overlapping pending writers.
                reserved_text_bytes += text_bytes
        next_tab_order = max((tab_order for _, _, _, _, tab_order, _ in existing), default=-1) + 1
        for row in rows:
            source_id = row.source_provider_source_file_id
            row_copy_ids = _row_copy_ids(source_id, copy_ids_by_file)
            if source_id and any(cid in active_ids for cid in row_copy_ids):
                skipped[source_id] = (FileReason.ALREADY_IN_PAPER, None, None)
                continue
            if live_count + 1 > max_files:
                if source_id:
                    skipped[source_id] = (FileReason.PAPER_FILE_LIMIT, live_count + 1, max_files)
                continue
            row_text_bytes = (
                text_bytes_by_file[source_id]
                if text_bytes_by_file is not None and source_id and source_id in text_bytes_by_file
                else None
            )
            if row_text_bytes is not None and reserved_text_bytes + row_text_bytes > max_text_bytes:
                assert source_id is not None
                skipped[source_id] = (
                    FileReason.PAPER_TEXT_LIMIT,
                    reserved_text_bytes + row_text_bytes,
                    max_text_bytes,
                )
                continue
            row.tab_order = next_tab_order
            next_tab_order += 1
            live_count += 1
            if row_text_bytes is not None:
                row.text_bytes = row_text_bytes
                reserved_text_bytes += row_text_bytes
            active_ids.update(row_copy_ids)
            to_insert.append(row)
        if to_insert:
            session.add_all(to_insert)
        return skipped


def _rollback_predicate(file_ids: Sequence[UUID]):
    return and_(
        PDFDocumentFile.id.in_(file_ids),
        PDFDocumentFile.role == FILE_ROLE_SUPPLEMENT,
        PDFDocumentFile.status.in_((FILE_STATUS_PENDING, FILE_STATUS_FAILED)),
    )


def _delete_rows(document_id: UUID, file_ids: Sequence[UUID]) -> None:
    from sqlalchemy import delete

    from src.models.sql.database import SessionLocal

    with SessionLocal() as session, session.begin():
        session.execute(delete(PDFDocumentFile).where(
            PDFDocumentFile.document_id == document_id, _rollback_predicate(file_ids),
        ))


def _mark_pending_rows_failed(document_id: UUID, file_ids: Sequence[UUID]) -> None:
    """Demote only this add's surviving pending rows to failed so a retry can clear them."""
    if not file_ids:
        return
    from sqlalchemy import update

    from src.models.sql.database import SessionLocal

    with SessionLocal() as session, session.begin():
        session.execute(
            update(PDFDocumentFile)
            .where(
                PDFDocumentFile.document_id == document_id,
                PDFDocumentFile.id.in_(file_ids),
                PDFDocumentFile.role == FILE_ROLE_SUPPLEMENT,
                PDFDocumentFile.status == FILE_STATUS_PENDING,
            )
            .values(
                status=FILE_STATUS_FAILED,
                source_import_status="failed",
                error_message=_MESSAGE_FAILED,
            )
        )


def _rollback_files(document_id: UUID, file_ids: Sequence[UUID]) -> list[_Leftover] | None:
    """Read both sides of a possible paper deletion in one snapshot. None means the parent is gone."""
    from src.models.sql.database import SessionLocal

    with SessionLocal() as session:
        rows = session.execute(
            select(PDFDocument.id, PDFDocumentFile)
            .outerjoin(PDFDocument.files.and_(_rollback_predicate(file_ids)))
            .where(PDFDocument.id == document_id)
        ).all()
        if not rows:
            return None
        return [_Leftover.from_row(row) for _, row in rows if row is not None]


def _remove_stored_files(paths: Sequence[str], subject: str) -> None:
    from src.lib.document_files.service import remove_stored_files

    remove_stored_files(paths, owner_subject=subject)


async def _delete_pieces(
    document_id: UUID,
    subject: str,
    ranges: Sequence[tuple[int, int]],
    *,
    caller_reports_failure: bool = False,
) -> None:
    from src.lib.weaviate_client.chunks import delete_chunk_range

    for start, end in ranges:
        await asyncio.to_thread(
            delete_chunk_range,
            str(document_id),
            subject,
            start=start,
            end=end,
            caller_reports_failure=caller_reports_failure,
        )


async def _undo(
    document_id: UUID,
    subject: str,
    file_ids: list[UUID],
    planned_paths: list[str],
    *,
    caller_reports_failure: bool = False,
) -> None:
    """Remove what this add wrote: pieces in its ranges, its stored files, its rows.

    When the paper itself was deleted while the add ran, its rows (and so the ranges)
    are gone with it: every piece still filed under the paper's id is deleted instead,
    since no other file can own them.

    If rollback fails before deleting this add's rows, demote only this add's surviving
    ``pending`` rows to ``failed`` so a later retry clears them via ``leftovers`` without
    disturbing any concurrent writer's ``pending`` rows.
    """

    try:
        leftovers = await asyncio.to_thread(_rollback_files, document_id, file_ids)
        if leftovers is not None:
            await _remove_leftovers(
                document_id, subject, leftovers, caller_reports_failure=caller_reports_failure,
            )
            return
        piece_delete_error: Exception | None = None
        try:
            await _delete_pieces_of_deleted_paper(
                document_id, subject, caller_reports_failure=caller_reports_failure,
            )
        except Exception as exc:
            piece_delete_error = exc
        # The paper and its SQL rows are already gone, so no retry row remains to
        # find these paths later; clear stored files even when piece deletion failed.
        try:
            await asyncio.to_thread(_remove_stored_files, planned_paths, subject)
        except Exception as file_exc:
            if piece_delete_error is None:
                raise
            _report_supplement_failure(
                file_exc,
                operation="supplement_add_deleted_paper_file_cleanup_failed",
                message="Supplement add rollback could not remove stored files for deleted paper",
            )
        if piece_delete_error is not None:
            raise piece_delete_error
    except Exception:
        if file_ids:
            try:
                await asyncio.to_thread(_mark_pending_rows_failed, document_id, file_ids)
            except Exception as mark_exc:
                _report_supplement_failure(
                    mark_exc,
                    operation="supplement_add_rollback_row_fail_failed",
                    message="Supplement add rollback could not mark surviving rows failed",
                )
        raise


async def _delete_pieces_of_deleted_paper(
    document_id: UUID,
    subject: str,
    *,
    caller_reports_failure: bool = False,
) -> None:
    from src.lib.weaviate_client.chunks import delete_pieces_of_deleted_paper

    await asyncio.to_thread(
        delete_pieces_of_deleted_paper,
        str(document_id),
        subject,
        caller_reports_failure=caller_reports_failure,
    )


async def _remove_leftovers(
    document_id: UUID,
    subject: str,
    leftovers: Sequence[_Leftover],
    *,
    caller_reports_failure: bool = False,
) -> None:
    ranges = [
        (item.chunk_index_start, item.chunk_index_end)
        for item in leftovers
        if item.chunk_index_start is not None and item.chunk_index_end is not None
    ]
    await _delete_pieces(document_id, subject, ranges, caller_reports_failure=caller_reports_failure)
    await asyncio.to_thread(
        _remove_stored_files, [path for item in leftovers for path in item.paths], subject,
    )
    await asyncio.to_thread(_delete_rows, document_id, [item.file_id for item in leftovers])


async def _after_add(document_id: UUID, subject: str, weaviate_client: Any) -> None:
    """The paper's piece count on its search-index object, and the document cache.

    Serialized per paper with ``paper_operation_lock`` so concurrent refreshes or
    file removals cannot publish an older SQL count over a newer one. Reads SQL on
    the advisory-lock connection so a one-connection pool never exhausts while
    holding the lock. Only the two counts are written (the Library's chunk column
    and vector-count filter read them); the object's processing and embedding
    status are never touched by an add.
    """

    from sqlalchemy.orm import Session

    from src.lib.document_cache import invalidate_cache
    from src.lib.document_files.paper_lock import PaperOperationInProgress, paper_operation_lock
    from src.lib.document_files.service import ready_piece_total
    from src.lib.openai_agents.config import get_document_file_piece_count_lock_wait_seconds
    from src.lib.pipeline.store import update_document_piece_count

    def total_if_present(lock_connection: Any) -> int | None:
        with Session(bind=lock_connection) as session:
            if session.get(PDFDocument, document_id) is None:
                return None
            return ready_piece_total(session, document_id)

    deadline = asyncio.get_running_loop().time() + get_document_file_piece_count_lock_wait_seconds()
    while True:
        try:
            async with paper_operation_lock(document_id) as lock_connection:
                stored = await asyncio.to_thread(total_if_present, lock_connection)
                if stored is None:
                    return
                await update_document_piece_count(
                    str(document_id), stored, weaviate_client, subject, caller_reports_failure=True,
                )
                invalidate_cache(subject, str(document_id))
                return
        except PaperOperationInProgress:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise
            # Short internal-plumbing poll wait (exempt from operational-limit config per AGENTS.md §7).
            await asyncio.sleep(min(0.05, remaining))


# ---------------------------------------------------------------------------
# The curator's "add files" request: one job, run in the background.
# ---------------------------------------------------------------------------

# Curator-facing job messages shown in the jobs panel (approved wording, N30).
_NOT_LIVE = (FILE_STATUS_FAILED, FILE_STATUS_REMOVED)
_MESSAGE_ADDED = "Added {added} of {chosen} files."
_MESSAGE_NONE_ADDED = "None of the chosen files could be added."
_MESSAGE_FAILED = "Adding files failed."
_MESSAGE_TIMED_OUT = "Adding files took too long and was stopped."


@dataclass(frozen=True, slots=True)
class SupplementAddJobRequest:
    """One add, as the background task runs it. ``user_id`` is the owner's subject."""

    job_id: UUID
    document_id: UUID
    user_id: str
    owner_user_id: int
    context: DocumentSourceRequestContext
    files: tuple[ChosenFile, ...]
    wait_plan: SupplementPlan | None = None


class FileRemovalUnfinished(RuntimeError):
    """A chosen file's earlier removal has not finished; the add is refused (409)."""

    code = "file_removal_unfinished"


class SupplementAddRequestError(ValueError):
    """The add request is refused before any job exists; ``code`` says why (422)."""

    def __init__(self, code: str, *, limit_value: int | None = None):
        super().__init__(code)
        self.code = code
        self.limit_value = limit_value


def supplement_add_wait_plan(
    files: Sequence[ChosenFile], owner_user_id: int, context: DocumentSourceRequestContext, claims: Mapping[str, Any],
) -> SupplementPlan | None:
    from src.lib.openai_agents.config import get_document_source_request_supplement_conversion

    if all(file.converted_md5 is not None for file in files):
        return None
    if context.bearer_kind is not ProviderBearerKind.CURATOR or not get_document_source_request_supplement_conversion():
        raise SupplementAddRequestError(FileReason.FILE_NOT_TICKABLE.value)
    return SupplementPlan(
        chosen=tuple(ChosenSupplement(file.provider_file_id, file.md5, file.converted_md5) for file in files),
        request_context=context, login_expires_at=curator_login_expires_at(claims, context.bearer_kind),
        owner_user_id=owner_user_id,
    )


def start_supplement_add(
    document_id: UUID, owner_user_id: int, files: Sequence[ChosenFile], wait_plan: SupplementPlan | None = None,
):
    """Check the request's shape, lock the paper row and create the add's job, in one transaction.

    Raises ``SupplementAddRequestError`` (422 codes), the ownership ``HTTPException``
    (404 for a missing or frozen benchmark paper, 403 for another curator's) and
    ``ActiveJobExistsError`` (409) when the paper already has an active job.
    """

    from src.lib.document_files.paper_lock import try_lock_paper_for_add
    from src.lib.openai_agents.config import get_document_max_files_per_paper
    from src.lib.pdf_jobs.service import (
        JOB_KIND_KEY,
        SUPPLEMENT_ADD_JOB_KIND,
        WAITING_FOR_SUPPLEMENTS_STAGE,
        ActiveJobExistsError,
        create_job_in_session,
    )
    from src.models.sql.database import SessionLocal
    from src.services.document_access import require_owned_document

    if not files:
        raise SupplementAddRequestError("no_files_chosen")
    ids = [chosen.provider_file_id for chosen in files]
    if len(set(ids)) != len(ids):
        raise SupplementAddRequestError("file_chosen_twice")
    max_files = get_document_max_files_per_paper()
    with SessionLocal() as session:
        # Ordered against a delete of the same paper (paper_lock.py), without waiting: while
        # a delete holds the paper's lock the add is refused as another operation in progress.
        if not try_lock_paper_for_add(session, document_id):
            session.rollback()
            raise ActiveJobExistsError(document_id)
        paper = require_owned_document(session, document_id, owner_user_id, for_update=True)
        live = sum(1 for row in paper.files if row.status not in _NOT_LIVE)
        if live + len(files) > max_files:
            session.rollback()
            raise SupplementAddRequestError("paper_file_limit", limit_value=max_files)
        # A removal of the same provider file has not finished clearing its row; adding the
        # file again succeeds once that row is gone (removing it again finishes the removal).
        if any(
            row.status == FILE_STATUS_REMOVED and row.source_provider_source_file_id in ids
            for row in paper.files
        ):
            session.rollback()
            raise FileRemovalUnfinished(document_id)
        if wait_plan is not None:
            from src.lib.document_sources.supplement_wait import queued_entries

            if paper.status != PAPER_STATUS_COMPLETED:
                raise SupplementAddRequestError("paper_not_completed")
            return create_job_in_session(
                session, document_id=document_id, user_id=owner_user_id, filename=paper.filename,
                current_stage=WAITING_FOR_SUPPLEMENTS_STAGE,
                metadata={JOB_KIND_KEY: SUPPLEMENT_ADD_JOB_KIND, "supplements": queued_entries(wait_plan),
                          "selection_checksums": wait_plan.selection_checksums()},
            )
        # The paper's name, never its id, names the job; its kind keeps it out of the paper's status.
        return create_job_in_session(
            session, document_id=document_id, user_id=owner_user_id, filename=paper.filename,
            metadata={
                JOB_KIND_KEY: SUPPLEMENT_ADD_JOB_KIND,
                "supplements": [
                    {
                        "provider_file_id": chosen.provider_file_id,
                        "display_name": None,
                        "state": SupplementState.ADDING.value,
                        "reason_code": None,
                        "observed_at": None,
                        "file_id": None,
                        "measured_value": None,
                        "limit_value": None,
                    }
                    for chosen in files
                ],
            },
        )


def _supplement_entry(item: FileOutcome) -> dict[str, Any]:
    return {
        "provider_file_id": item.provider_file_id,
        "display_name": item.display_name,
        "state": (SupplementState.ADDED if item.outcome == "added" else SupplementState.LEFT_OUT).value,
        "reason_code": item.reason_code.value if item.reason_code else None,
        "observed_at": None,
        "file_id": str(item.file_id) if item.file_id else None,
        "measured_value": item.measured_value,
        "limit_value": item.limit_value,
    }


def _supplement_entries(result: AddResult) -> list[dict[str, Any]]:
    """The job's ``metadata.supplements`` entries (interface I1)."""

    return [_supplement_entry(item) for item in result.files]


_INTERNAL_INVARIANT_ERROR_CODES = frozenset({
    "stored_file_path_mismatch",
    "owner_without_subject",
})


def _report_nothing_added(result: AddResult, document_id: UUID) -> None:
    """One warning when every chosen file was left out: codes and numbers, never names or text."""

    from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
    from src.lib.observability.sentry import hash_sentry_identifier
    from src.lib.openai_agents.config import get_document_max_files_per_paper

    message = "Every chosen file was left out of the add"
    logger.warning(message, extra={"sentry_skip_event": True})
    try:
        report_runtime_exception(
            sanitized_runtime_error(message),
            component="document_files",
            operation="supplement_add_nothing_added",
            level="warning",
            context={
                "document_id": str(document_id),
                "reason_counts": Counter(item.reason_code.value for item in result.files if item.reason_code),
                "refusals": [
                    {
                        "reason_code": item.reason_code.value if item.reason_code else None,
                        "measured_value": item.measured_value,
                        "limit_value": item.limit_value,
                        "artifact_id_hash": hash_sentry_identifier(item.provider_file_id),
                    }
                    for item in result.files[:get_document_max_files_per_paper()]
                ],
            },
            fingerprint=["supplement_add_nothing_added"],
            include_request=False,
        )
    except Exception:
        logger.warning("Supplement failure reporting unavailable", extra={"sentry_skip_event": True})


def _cancel_checkpoint(job_id: UUID, *, document_id: UUID | None = None) -> Checkpoint:
    from src.lib.document_files.service import DocumentFileError
    from src.lib.exceptions import PDFCancellationError
    from src.lib.pdf_jobs import service as pdf_job_service
    from src.services.processing_status_policy import TERMINAL_PDF_JOB_STATUSES

    async def checkpoint(stage: str) -> None:
        if await asyncio.to_thread(
            pdf_job_service.is_cancel_requested, job_id=job_id, document_id=document_id,
        ):
            raise PDFCancellationError("Processing cancelled by user request")
        updated = await asyncio.to_thread(
            pdf_job_service.update_progress,
            job_id=job_id,
            document_id=document_id,
            stage=stage,
            status="running",
        )
        if updated is not None:
            if updated.cancel_requested or updated.status == "cancelled":
                raise PDFCancellationError("Processing cancelled by user request")
            if updated.status in TERMINAL_PDF_JOB_STATUSES:
                raise DocumentFileError("Supplement add job is not active")

    return checkpoint


async def _close_provider(provider: DocumentSourceProvider | None) -> None:
    """Close a constructed provider without altering or masking the job's durable outcome."""

    if provider is None:
        return
    try:
        await provider.aclose()
    except Exception as exc:
        _report_supplement_failure(
            exc,
            operation="supplement_add_provider_cleanup_failed",
            message="Supplement add provider cleanup failed",
            level="warning",
        )


def _write_job_terminal_state(write: Callable[[], Any]) -> None:
    """Persist a terminal job status without leaking raw DB errors or masking other outcomes."""

    from src.lib.pdf_jobs.service import WaitAttemptEnded

    try:
        write()
    except WaitAttemptEnded:
        # The current worker owns subsequent writes for this job.
        return
    except Exception as exc:
        _report_supplement_failure(
            exc,
            operation="supplement_add_job_status_write_failed",
            message="Supplement add job status write failed",
        )


def _report_drained_task_exception(
    task_exc: BaseException | None,
    *,
    committed: bool,
    during: str,
) -> None:
    from src.lib.document_sources.file_listing_service import FileListingUnavailable
    from src.lib.exceptions import PDFCancellationError

    if not isinstance(task_exc, Exception) or isinstance(
        task_exc,
        (PDFCancellationError, FileListingUnavailable, DocumentSourceLoginExpired, FileRemovalUnfinished),
    ):
        return
    if isinstance(task_exc, SupplementAddError):
        if task_exc.code in _INTERNAL_INVARIANT_ERROR_CODES:
            _report_supplement_failure(
                task_exc,
                operation="supplement_add_internal_invariant_failed",
                message="Supplement add internal invariant failed",
                extra_context={"error_code": task_exc.code},
            )
        return
    message = (
        "Supplement add job failed after commit"
        if committed
        else f"Supplement add job failed during {during}"
    )
    _report_supplement_failure(
        task_exc,
        operation="supplement_add_failed",
        message=message,
    )


async def _drain_add_task(task: asyncio.Task[AddResult]) -> asyncio.CancelledError | None:
    """Wait until a cancelled add task finishes its shielded commit or rollback."""

    outer = asyncio.current_task()
    external_cancel: asyncio.CancelledError | None = None
    while not task.done():
        cancelling_before = outer.cancelling() if outer is not None else 0
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as cancel_exc:
            if outer is not None and outer.cancelling() > cancelling_before:
                if external_cancel is None:
                    external_cancel = cancel_exc
                continue
            # The child task itself completed as cancelled; nothing cancelled the caller.
            break
        except BaseException:
            if not task.done():
                raise
            break
    return external_cancel


def _login_expired_entries(
    files: Sequence[ChosenFile],
    *,
    settled_outcomes: Mapping[str, FileOutcome] | None = None,
    display_names: Mapping[str, str | None] | None = None,
) -> list[dict[str, Any]]:
    """Per-file ``metadata.supplements`` entries (interface I1) when the login expired during an add.

    Preserves earlier settled per-file refusals (with their display names and limit/measured
    values) and marks only unfinished files ``login_expired``.
    """

    settled = settled_outcomes or {}
    names = display_names or {}
    entries: list[dict[str, Any]] = []
    for chosen in files:
        prior = settled.get(chosen.provider_file_id)
        if prior is not None:
            entries.append(_supplement_entry(prior))
        else:
            entries.append({
                "provider_file_id": chosen.provider_file_id,
                "display_name": names.get(chosen.provider_file_id),
                "state": SupplementState.LEFT_OUT.value,
                "reason_code": FileReason.LOGIN_EXPIRED.value,
                "observed_at": None,
                "file_id": None,
                "measured_value": None,
                "limit_value": None,
            })
    return entries


def start_add_wait(
    job_id: str, document_id: str, plan: SupplementPlan, *,
    resume_entries: list[dict] | None = None,
    resume_outage_counts: dict[str, int] | None = None,
    lifetime_ends_at: float | None = None,
) -> asyncio.Task:
    from src.lib.document_sources import supplement_wait
    from src.lib.document_sources.file_listing_service import list_files_for_paper, list_files_for_paper_from_artifacts
    from src.lib.document_sources.registry import get_configured_document_source_provider
    from src.lib.weaviate_client.connection import get_connection

    outcomes = supplement_wait.SupplementJobOutcomes(job_id)
    started_at = time.time()

    async def run() -> None:
        provider = get_configured_document_source_provider()
        try:
            await supplement_wait.run_supplement_stage(
                job_id=job_id, document_id=document_id, owner_user_id=plan.owner_user_id,
                plan=plan, conversion_requested=False, last_answer=None, main_ready_at=started_at,
                request_for_add=resume_entries is None, resume_entries=resume_entries,
                resume_outage_counts=resume_outage_counts, lifetime_ends_at=lifetime_ends_at,
                provider=provider, weaviate_client=get_connection(caller_reports_failure=True),
                outcomes=outcomes, list_files=list_files_for_paper,
                list_files_from_artifacts=list_files_for_paper_from_artifacts, add_files=add_files_to_paper_with_listing,
                caller_reports_download_outages=True,
            )
        finally:
            await _close_provider(provider)

    return supplement_wait.start_supplement_stage(job_id=job_id, run=run, outcomes=outcomes)


@costed_document_processing
async def run_supplement_add_job(request: SupplementAddJobRequest) -> None:
    """Run one add as its job: completed, failed or cancelled; the paper is never touched."""

    from src.lib.document_sources.file_listing_service import FileListingUnavailable
    from src.lib.document_sources.registry import get_configured_document_source_provider
    from src.lib.exceptions import PDFCancellationError
    from src.lib.openai_agents.config import get_document_source_import_timeout_seconds
    from src.lib.pdf_jobs import service as pdf_job_service
    from src.lib.weaviate_client.connection import get_connection

    if request.wait_plan is not None:
        await start_add_wait(str(request.job_id), str(request.document_id), request.wait_plan)
        return

    job_id = request.job_id
    document_id = request.document_id
    provider: DocumentSourceProvider | None = None
    commit_state = SupplementAddCommit()
    settled_outcomes: dict[str, FileOutcome] = {}
    display_names: dict[str, str | None] = {}
    deferred_cancel: asyncio.CancelledError | None = None
    try:
        try:
            provider = get_configured_document_source_provider()
            weaviate_client = get_connection(caller_reports_failure=True)
            timeout_seconds = get_document_source_import_timeout_seconds()
            task: asyncio.Task[AddResult] = asyncio.create_task(
                add_files_to_paper(
                    document_id, request.owner_user_id, request.context, request.files,
                    job_id=job_id, provider=provider, weaviate_client=weaviate_client,
                    stage_checkpoint=_cancel_checkpoint(job_id, document_id=document_id),
                    commit_state=commit_state,
                    complete_job_on_commit=True,
                    settled_outcomes=settled_outcomes,
                    display_names=display_names,
                )
            )
            deadline = asyncio.timeout(timeout_seconds)
            try:
                async with deadline:
                    result = await asyncio.shield(task)
            except TimeoutError as exc:
                if not deadline.expired():
                    raise
                task.cancel("deadline")
                external_cancel = await _drain_add_task(task)
                task_exc = None if task.cancelled() else task.exception()
                if commit_state.committed:
                    _report_drained_task_exception(task_exc, committed=True, during="timeout cleanup")
                    if external_cancel is not None:
                        raise external_cancel from None
                    return
                if not task.cancelled() and task_exc is None:
                    deferred_cancel = external_cancel
                    result = task.result()
                else:
                    _write_job_terminal_state(
                        lambda: pdf_job_service.mark_failed(
                            job_id=job_id,
                            document_id=document_id,
                            message=_MESSAGE_TIMED_OUT,
                            stage="timed_out",
                            metadata={"error_code": "add_timed_out"},
                            reconcile_document=False,
                        )
                    )
                    _report_supplement_failure(
                        exc,
                        operation="supplement_add_timed_out",
                        message="Supplement add job timed out",
                    )
                    _report_drained_task_exception(task_exc, committed=False, during="timeout cleanup")
                    if external_cancel is not None:
                        raise external_cancel from None
                    return
            except asyncio.CancelledError as cancel_exc:
                task.cancel(cancel_exc.args[0] if len(cancel_exc.args) == 1 else None)
                await _drain_add_task(task)
                task_exc = None if task.cancelled() else task.exception()
                if commit_state.committed:
                    _report_drained_task_exception(task_exc, committed=True, during="cancellation")
                else:
                    _write_job_terminal_state(
                        lambda: pdf_job_service.mark_cancelled(
                            job_id=job_id, document_id=document_id, reconcile_document=False,
                        )
                    )
                    _report_drained_task_exception(task_exc, committed=False, during="cancellation")
                raise
        except PDFCancellationError:
            if not commit_state.committed:
                _write_job_terminal_state(
                    lambda: pdf_job_service.mark_cancelled(
                        job_id=job_id, document_id=document_id, reconcile_document=False,
                    )
                )
            return
        except DocumentSourceLoginExpired:
            if not commit_state.committed:
                _write_job_terminal_state(
                    lambda: pdf_job_service.mark_failed(
                        job_id=job_id,
                        document_id=document_id,
                        message=_MESSAGE_NONE_ADDED,
                        stage="failed",
                        metadata={
                            "error_code": FileReason.LOGIN_EXPIRED.value,
                            "supplements": _login_expired_entries(
                                request.files,
                                settled_outcomes=settled_outcomes,
                                display_names=display_names,
                            ),
                        },
                        reconcile_document=False,
                    )
                )
            return
        except (SupplementAddError, FileListingUnavailable, FileRemovalUnfinished) as stopped:
            error_code = stopped.code
            if not commit_state.committed:
                _write_job_terminal_state(
                    lambda: pdf_job_service.mark_failed(
                        job_id=job_id,
                        document_id=document_id,
                        message=_MESSAGE_FAILED,
                        stage="failed",
                        metadata={"error_code": error_code},
                        reconcile_document=False,
                    )
                )
            if isinstance(stopped, SupplementAddError) and error_code in _INTERNAL_INVARIANT_ERROR_CODES:
                _report_supplement_failure(
                    stopped,
                    operation="supplement_add_internal_invariant_failed",
                    message="Supplement add internal invariant failed",
                    extra_context={"error_code": error_code},
                )
            return
        except Exception as exc:
            if commit_state.committed:
                _report_supplement_failure(
                    exc,
                    operation="supplement_add_failed",
                    message="Supplement add job failed after commit",
                )
                return
            _write_job_terminal_state(
                lambda: pdf_job_service.mark_failed(
                    job_id=job_id,
                    document_id=document_id,
                    message=_MESSAGE_FAILED,
                    stage="failed",
                    metadata={"error_code": "add_failed"},
                    reconcile_document=False,
                )
            )
            _report_supplement_failure(
                exc,
                operation="supplement_add_failed",
                message="Supplement add job failed",
            )
            return

        if not result.added:
            metadata = {"supplements": _supplement_entries(result)}
            terminal_job: list[Any] = []
            _write_job_terminal_state(
                lambda: terminal_job.append(
                    pdf_job_service.mark_failed(
                        job_id=job_id,
                        document_id=document_id,
                        message=_MESSAGE_NONE_ADDED,
                        stage="failed",
                        metadata=metadata,
                        reconcile_document=False,
                        respect_cancel_requested=True,
                    )
                )
            )
            job_was_cancelled = bool(
                terminal_job
                and terminal_job[0] is not None
                and getattr(terminal_job[0], "status", None) == "cancelled"
            )
            # Choosing files that are all in the paper already (a repeated click) is not worth a warning.
            if not job_was_cancelled and any(
                item.reason_code is not FileReason.ALREADY_IN_PAPER for item in result.files
            ):
                _report_nothing_added(result, request.document_id)
        if deferred_cancel is not None:
            raise deferred_cancel from None
    finally:
        await _close_provider(provider)
