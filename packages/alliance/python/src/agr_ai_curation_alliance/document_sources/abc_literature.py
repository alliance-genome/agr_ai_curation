"""ABC Literature document-source provider adapter."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import Enum
import logging
import re
from typing import Any, Self, TypeGuard

from src.lib.document_sources.import_selection import (
    artifact_is_bound_to_source,
    source_artifact_is_authorized,
)
from src.lib.document_sources.models import (
    DocumentSourceAccessDenied,
    DocumentSourceArtifactNotFound,
    DocumentSourceArtifactTooLarge,
    DocumentSourceConfigError,
    DocumentSourceError,
    DocumentSourceMarkdownValidationError,
    DocumentSourceMarkdownValidatorUnavailable,
    DocumentSourceUnavailable,
    DocumentSourceUploadRejected,
    DocumentSourceReferenceNotFound,
    DocumentSourceHealth,
    DocumentSourceLoginExpired,
    DocumentSourceProvider,
    NormalizedSourceIdentifier,
    SourceAccessPolicy,
    SourceAccessScope,
    SourceArtifact,
    SourceArtifactFormat,
    SourceArtifactRole,
    SourceArtifactStatus,
    SourceSupplementUploadResult,
    SupplementFileCategory,
    SourceConversionFileStatus,
    SourceConversionResult,
    SourceConversionStatus,
    SourceReference,
    SourceReferenceScopeWarning,
)
from src.lib.observability.runtime import (
    report_runtime_exception,
    sanitized_runtime_error,
)
from src.lib.observability.sentry import hash_sentry_identifier
from agr_ai_curation_alliance.literature.client import (
    ABCLiteratureClient,
    ABCLiteratureClientError,
    ABCLiteratureConfigError,
    ABCLiteratureHTTPError,
)
from agr_ai_curation_alliance.literature.corpus import (
    MOD_CORPUS_ASSOCIATIONS_KEY,
    canonical_alliance_mods,
    format_mod_list,
    in_corpus_mods_from_associations,
    parse_mod_corpus_associations,
)

from agr_ai_curation_alliance.document_sources import ABC_LITERATURE_PROVIDER_ID

# Spreadsheet extensions whose converted Markdown is organized into ``## ``
# worksheets checked individually (KANBAN-2294).
_SPREADSHEET_SUPPLEMENT_EXTENSIONS = frozenset({"xlsx", "xlsm"})

# Supplement extensions ABC converts to Markdown in-process
# (``pdf2md_utils.OFFICE_SUPPLEMENT_FORMATS``, SCRUM-6589).
_OFFICE_SUPPLEMENT_EXTENSIONS = _SPREADSHEET_SUPPLEMENT_EXTENSIONS | frozenset({"docx", "docm"})

# Converted text classes whose ``show_all`` row carries ``source``, the original
# it was made from (``referencefile_crud._find_source_for_derived``). Such a row
# is linked to that original and keeps its own access rule; both must allow a
# reader.
_SOURCE_LINKED_CONVERTED_FILE_CLASSES = frozenset({"converted_merged_supplement"})

# ABC's supplementary file classes listed as files of a paper: ``supplement`` (Office,
# PDF and other uploads) and ``htp_supplement`` (large data files ABC keeps but does
# not convert).
_SUPPLEMENT_FILE_CLASS = "supplement"
_LARGE_DATA_FILE_CLASS = "htp_supplement"
# Extensions whose supplements ABC converts to ``converted_merged_supplement`` text:
# Office files in-process and PDFs through its PDF converter.
# A PDF supplement is ready only once ABC lists its converted text; AI Curation never
# converts a supplement itself (ALL-1460 decision N2). This list mirrors ABC's
# file-type gate, so a type ABC starts converting later stays "type not supported"
# here until the list changes. ABC's other rules (which groups, which sizes) are
# never copied: the listing observes what ABC converted.
_CONVERTIBLE_SUPPLEMENT_EXTENSIONS = _OFFICE_SUPPLEMENT_EXTENSIONS | {"pdf"}
_PUBLISHED_STATUS = "final"

# ABC's per-file conversion statuses (``conversion_job_manager.PerFileProgress``).
_ABC_FILE_PROGRESS_STATUSES = {
    "pending": SourceConversionFileStatus.PENDING,
    "success": SourceConversionFileStatus.CONVERTED,
    "failed": SourceConversionFileStatus.FAILED,
}
_FILE_STATUS_PRECEDENCE = {
    SourceConversionFileStatus.CONVERTED: 0,
    SourceConversionFileStatus.PENDING: 1,
    SourceConversionFileStatus.FAILED: 2,
}

_FIGURE_METADATA_FILE_CLASSES = {
    "converted_main_figure_metadata",
    "converted_supplement_figure_metadata",
}

_PAGE_PROVENANCE_MAIN_FILE_CLASS = "converted_page_provenance_main"
_PAGE_PROVENANCE_SUPPLEMENT_FILE_CLASS = "converted_page_provenance_supplement"
_PAGE_PROVENANCE_FILE_CLASSES = frozenset({
    _PAGE_PROVENANCE_MAIN_FILE_CLASS,
    _PAGE_PROVENANCE_SUPPLEMENT_FILE_CLASS,
})

# Download answers meaning ABC or its storage could not be reached: 502 from
# ABC's storage (PR 1392) or the client's transport failure, 503 when the
# service in front of ABC reports it unavailable, 504 from the client's
# timeout. Asking again may succeed.
_UNAVAILABLE_HTTP_STATUSES = frozenset({502, 503, 504})

_ARTIFACT_STATUS_KEYS = (
    "status",
    "conversion_status",
    "file_publication_status",
)

# ABC cross-reference prefix -> provider-neutral external-ID key read by core.
_CROSS_REFERENCE_PREFIX_KEYS = {
    "PMID": "pmid",
    "DOI": "doi",
    "PMCID": "pmcid",
}

# Artifact metadata key holding a file's named MODs from ``referencefile_mods``.
# Source-PDF ranking reads it; the access policy records named MODs only when
# they restrict the file.
_MOD_ABBREVIATIONS_METADATA_KEY = "mod_abbreviations"

# Reference metadata key holding parsed ``mod_corpus_associations`` states
# (``mod_abbreviation -> True | False | None``) returned by ABC reference lookups.
_MOD_CORPUS_ASSOCIATIONS_METADATA_KEY = MOD_CORPUS_ASSOCIATIONS_KEY

_REFERENCE_NOT_FOUND_MESSAGE = (
    "No matching reference was found in ABC Literature. "
    "Check the publication identifier or upload the PDF."
)

# These ABC schema findings describe recoverable document structure. The modern
# Markdown parser can still produce useful pipeline elements, so retain the
# diagnostics without rejecting the entire document. Unknown/future validator
# errors remain blocking by default.
_NON_BLOCKING_MARKDOWN_RULES = frozenset({"S01", "S02", "S07"})

logger = logging.getLogger(__name__)


def _validated_issue_parts(issue: object) -> tuple[str, str, int | None]:
    rule_id = getattr(issue, "rule_id", None)
    message = getattr(issue, "message", None)
    line = getattr(issue, "line", None)
    if (
        not isinstance(rule_id, str)
        or not rule_id.strip()
        or not isinstance(message, str)
        or not message.strip()
        or (line is not None and (isinstance(line, bool) or not isinstance(line, int)))
    ):
        raise TypeError("ABC Markdown validator returned malformed issue entry")
    return rule_id.strip(), message, line


def _validation_issue_message(issue: object) -> str:
    rule_id, message, line = _validated_issue_parts(issue)
    parts = [rule_id]
    if line:
        parts.append(f"line {line}")
    parts.append(message)
    return ": ".join(parts)


def _validator_unavailable(message: str) -> DocumentSourceMarkdownValidatorUnavailable:
    """Build a chain-free operational error so raw validator text never leaks."""
    try:
        raise DocumentSourceMarkdownValidatorUnavailable(message) from None
    except DocumentSourceMarkdownValidatorUnavailable as sanitized:
        sanitized.__context__ = None
        sanitized.__cause__ = None
        return sanitized


def _canonical_publication_identifier(identifier: str) -> str:
    """ABC cross-reference lookup requires ZFIN's full publication CURIE."""
    normalized = identifier.strip()
    if re.fullmatch(r"ZDB-PUB-\d{6}-\d+", normalized):
        return f"ZFIN:{normalized}"
    return normalized


class ABCLiteratureDocumentSourceProvider(DocumentSourceProvider):
    """Map ABC Literature REST payloads into provider-neutral source objects."""

    provider_id = ABC_LITERATURE_PROVIDER_ID

    def __init__(self, client: ABCLiteratureClient):
        self._client = client

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def resolve_reference(
        self,
        identifier: str,
        *,
        request_bearer_token: str | None = None,
    ) -> SourceReference:
        normalized = _canonical_publication_identifier(identifier)
        if not normalized:
            raise DocumentSourceError("identifier is required")

        try:
            upper = normalized.upper()
            if normalized.isdigit() or upper.startswith("PMID:"):
                payload = await self._client.lookup_external_curie(
                    f"PMID:{normalized}" if normalized.isdigit() else normalized,
                    request_bearer_token=request_bearer_token,
                )
                # The PMID lookup returns only the ABC curie and title; the
                # reference record carries the cross-references (PMID, DOI).
                # No curie means ABC does not hold the paper.
                found_curie = _first_string(payload, "reference_curie")
                if found_curie is None:
                    raise DocumentSourceReferenceNotFound(_REFERENCE_NOT_FOUND_MESSAGE)
                payload = await self._client.show_reference(
                    found_curie,
                    request_bearer_token=request_bearer_token,
                )
            elif upper.startswith(("AGRKB:", "ABC:")):
                payload = await self._client.show_reference(
                    normalized,
                    request_bearer_token=request_bearer_token,
                )
            else:
                payload = await self._client.lookup_cross_reference(
                    normalized,
                    request_bearer_token=request_bearer_token,
                )
        except ABCLiteratureHTTPError as exc:
            _raise_if_login_refused(exc, "ABC Literature reference lookup failed")
            if exc.status_code == 404 and exc.endpoint.startswith("/reference/"):
                raise DocumentSourceReferenceNotFound(
                    _REFERENCE_NOT_FOUND_MESSAGE
                ) from exc
            if exc.status_code in _UNAVAILABLE_HTTP_STATUSES or 500 <= exc.status_code < 600:
                raise DocumentSourceUnavailable(
                    "ABC Literature reference lookup failed"
                ) from exc
            raise DocumentSourceError("ABC Literature reference lookup failed") from exc
        except ABCLiteratureClientError as exc:
            raise DocumentSourceError("ABC Literature reference lookup failed") from exc

        return self._map_reference(payload)

    def normalize_identifier(self, identifier: str) -> NormalizedSourceIdentifier:
        original = (identifier or "").strip()
        if not original:
            return NormalizedSourceIdentifier(
                original=identifier,
                normalized=None,
                error="Identifier is empty",
            )
        if original.isdigit():
            return NormalizedSourceIdentifier(original=original, normalized=f"PMID:{original}")

        upper = original.upper()
        for prefix in ("PMID:", "AGRKB:", "ABC:"):
            if upper.startswith(prefix):
                value = original.split(":", 1)[1].strip()
                if value:
                    return NormalizedSourceIdentifier(
                        original=original,
                        normalized=f"{prefix}{value}",
                    )

        pubmed_prefix = "PUBMED ID"
        if upper.startswith(pubmed_prefix):
            value = original[len(pubmed_prefix):].strip(" :#")
            if value.isdigit():
                return NormalizedSourceIdentifier(
                    original=original,
                    normalized=f"PMID:{value}",
                )

        if _looks_like_provider_cross_reference(original):
            return NormalizedSourceIdentifier(
                original=original, normalized=_canonical_publication_identifier(original),
            )

        return NormalizedSourceIdentifier(
            original=original,
            normalized=None,
            error=(
                "Unsupported identifier. Use PMID, PubMed ID, AGRKB, ABC, "
                "or an ABC Literature cross-reference such as FBrf."
            ),
        )

    def is_main_text_artifact(self, artifact: SourceArtifact) -> bool:
        file_class = _artifact_file_class(artifact)
        if file_class != "converted_merged_main":
            return False
        # Removed TEI-only main-text fallback — ABC's canonical contract requires
        # non-TEI converted_merged_main text (ALL-665 follow-up).
        return not _artifact_is_tei_derived(artifact)

    def checksum_match_uses_local_pdf(self, source_artifact: SourceArtifact) -> bool:
        """Keep checksum-matched supplements tied to their exact uploaded bytes."""

        return _artifact_file_class(source_artifact) == "supplement"

    def main_text_artifact_sort_key(self, artifact: SourceArtifact) -> tuple[int, ...]:
        display_name = str(artifact.display_name or "").strip().lower()
        return (0,) if "_nxml" in display_name else (1,)

    def is_reference_source_artifact(self, artifact: SourceArtifact) -> bool:
        """Accept any ``main``-class PDF file as a candidate for the paper.

        Supplements and every other file class are never the paper an
        identifier import brings in. Main PDFs of any publication status or
        PDF type stay candidates: some older papers hold only an OCR or TIF
        scan, and the ranking puts ABC's standard final PDF first.
        """

        return (
            str(artifact.metadata.get("file_class") or "").strip().casefold() == "main"
            and artifact.artifact_format is SourceArtifactFormat.PDF
        )

    def supplement_file_category(self, artifact: SourceArtifact) -> SupplementFileCategory | None:
        """List published ``supplement`` and ``htp_supplement`` originals only.

        Main files, derived rows (converted text, figures, metadata, embeddings)
        and rows whose ``file_publication_status`` is not ``final`` are not files of
        the listing.
        """

        if not _is_published(artifact):
            return None
        file_class = _artifact_file_class(artifact)
        if file_class == _LARGE_DATA_FILE_CLASS:
            return SupplementFileCategory.LARGE_DATA_FILE
        if file_class != _SUPPLEMENT_FILE_CLASS:
            return None
        extension = str(artifact.metadata.get("file_extension") or "").strip().lower()
        if extension in _CONVERTIBLE_SUPPLEMENT_EXTENSIONS:
            return SupplementFileCategory.CONVERTIBLE
        return SupplementFileCategory.UNSUPPORTED_TYPE

    def is_listed_converted_supplement_text(self, artifact: SourceArtifact) -> bool:
        """Only published ``converted_merged_supplement`` rows linked to their original."""

        return (
            _artifact_file_class(artifact) in _SOURCE_LINKED_CONVERTED_FILE_CLASSES
            and _is_published(artifact)
            and artifact.parent_artifact_id is not None
        )

    def supplement_text_artifact_sort_key(self, artifact: SourceArtifact) -> tuple[int, ...]:
        """ABC's ``_merged`` text is canonical; a legacy ``_tei`` text ranks after it.

        ABC's pdf2md accepts both suffixes for one supplement and deletes ``_tei``
        rows when it re-converts.
        """

        return (1,) if _artifact_is_tei_derived(artifact) else (0,)

    def converted_text_has_single_title(self, original: SourceArtifact) -> bool:
        """ABC's Office converter gives a converted Word or Excel file exactly one title."""

        extension = str(original.metadata.get("file_extension") or "").strip().lower()
        return extension in _OFFICE_SUPPLEMENT_EXTENSIONS

    def converted_text_uses_per_worksheet_checks(self, original: SourceArtifact) -> bool:
        """ABC's spreadsheet converter emits one ``## `` section per worksheet."""

        extension = str(original.metadata.get("file_extension") or "").strip().lower()
        return extension in _SPREADSHEET_SUPPLEMENT_EXTENSIONS

    def validate_markdown(self, markdown: str) -> list[str]:
        """Validate ABC-converted Markdown with ``agr_abc_document_parsers``.

        Rules ``S01``, ``S02``, and ``S07`` describe recoverable document
        structure and are returned as non-blocking warnings. Any other
        validation error raises ``DocumentSourceMarkdownValidationError``.
        Missing or failing validator dependencies raise
        ``DocumentSourceMarkdownValidatorUnavailable`` so callers never
        misclassify an operational failure as corrupt file content.
        """

        unavailable: DocumentSourceMarkdownValidatorUnavailable | None = None
        try:
            from agr_abc_document_parsers import (
                validate_markdown as abc_validate_markdown,
            )
        except ImportError as exc:
            unavailable = _validator_unavailable(
                f"ABC Markdown validator package is unavailable ({type(exc).__name__})"
            )
        if unavailable is not None:
            raise unavailable

        try:
            result = abc_validate_markdown(markdown)
            raw_errors = result.errors
            raw_warnings = result.warnings
            if (
                not isinstance(raw_errors, Sequence)
                or isinstance(raw_errors, (str, bytes, bytearray))
                or not isinstance(raw_warnings, Sequence)
                or isinstance(raw_warnings, (str, bytes, bytearray))
            ):
                raise TypeError("ABC Markdown validator returned invalid result")
            errors = list(raw_errors)
            warnings = list(raw_warnings)
            non_blocking_errors = []
            blocking_errors = []
            for error in errors:
                rule_id, _message, _line = _validated_issue_parts(error)
                if rule_id in _NON_BLOCKING_MARKDOWN_RULES:
                    non_blocking_errors.append(error)
                else:
                    blocking_errors.append(error)
            for warning in warnings:
                _validated_issue_parts(warning)
            blocking_diagnostics = (
                "; ".join(_validation_issue_message(error) for error in blocking_errors)
                if blocking_errors
                else ""
            )
            diagnostics = (
                []
                if blocking_errors
                else [
                    _validation_issue_message(issue)
                    for issue in [*non_blocking_errors, *warnings]
                ]
            )
        except Exception as exc:
            unavailable = _validator_unavailable(
                f"ABC Markdown validator failed unexpectedly ({type(exc).__name__})"
            )
        if unavailable is not None:
            raise unavailable

        if blocking_errors:
            raise DocumentSourceMarkdownValidationError(
                f"Provider Markdown failed schema validation: {blocking_diagnostics}"
            )
        if non_blocking_errors:
            logger.warning(
                "Provider Markdown has recoverable schema findings: %s",
                "; ".join(diagnostics),
                extra={"sentry_skip_event": True},
            )
        return diagnostics

    def reference_source_artifact_sort_key(
        self,
        artifact: SourceArtifact,
        authorized_group_ids: tuple[str, ...] | list[str] | set[str],
    ) -> tuple[int, ...]:
        """Prefer a curator's MOD PDF over ABC's shared PMC fallback.

        Callers rank only main PDFs (``is_reference_source_artifact``). ABC
        intentionally keeps one final main PDF per MOD plus at most one
        shared/null-MOD PMC PDF. Its own main-PDF lookup considers only final
        main PDFs whose PDF type is ``pdf`` and applies this precedence for a
        requested MOD: a PDF with an entry for that MOD, then a PDF with a
        no-MOD entry. Other main PDFs (OCR or TIF scans, temporary files, a
        null ``pdf_type``) rank after every standard final PDF, so they are
        imported only when the reference has no standard final PDF the curator
        may use; among them the same MOD order applies. The MOD tier reads the file's own MOD
        entries, so a PDF tagged both no-MOD and with the curator's MOD still
        ranks first.

        Below ABC's precedence, AI Curation adds its own tie-break, which ABC
        does not have (ABC takes whichever no-MOD PDF it reads first): among
        PDFs open beyond the curator's MOD (``GLOBAL`` or ``ANY_GROUP``), one
        with no named MOD entries (the general copy) outranks one that also
        names another MOD. This keeps the general copy and avoids an
        ambiguous-match error when a reference holds both. Any remaining equal
        ranks stay tied so callers do not guess, for example when a curator
        spans several MODs or two PDFs are both no-MOD only.
        """

        publication_status = str(
            artifact.metadata.get("file_publication_status") or ""
        ).strip().casefold()
        pdf_type = str(artifact.metadata.get("pdf_type") or "").strip().casefold()
        # Every standard final PDF (ABC's own main-PDF candidates) before any
        # other main PDF; the MOD order below applies within each tier.
        tier = 0 if publication_status == "final" and pdf_type == "pdf" else 1

        authorized = {
            str(group_id).strip().casefold()
            for group_id in authorized_group_ids
            if str(group_id).strip()
        }
        artifact_mods = {
            str(mod).strip().casefold()
            for mod in artifact.metadata.get(_MOD_ABBREVIATIONS_METADATA_KEY) or ()
            if str(mod).strip()
        }
        if authorized.intersection(artifact_mods):
            return (tier, 0)
        if artifact.access_policy.scope in {
            SourceAccessScope.GLOBAL,
            SourceAccessScope.ANY_GROUP,
        }:
            # AI Curation's own tie-break (not ABC's): the general copy, with no
            # named MOD entries, before a shared PDF that names another MOD.
            return (tier, 1) if not artifact_mods else (tier, 2)
        return (tier, 10)

    def conversion_exposes_main_text(self, result: SourceConversionResult) -> bool:
        if "converted_merged_main" in result.converted_classes:
            return True
        for progress in result.per_file_progress:
            converted = progress.get("converted")
            if not isinstance(converted, Mapping):
                continue
            if converted.get("file_class") != "converted_merged_main":
                continue
            # ABC lists legacy TEI-derived rows in per-file progress until its
            # overwrite_tei_md conversion replaces them; they are not main text.
            if _display_name_is_tei_derived(converted.get("display_name")):
                continue
            return True
        return False

    def conversion_progress_percentage(self, result: SourceConversionResult) -> int:
        if result.status is SourceConversionStatus.RUNNING:
            # Never vary progress on reference-wide readiness hints before this
            # import selects an authorized main artifact (ALL-1343).
            return 20
        if result.status is SourceConversionStatus.CONVERTED:
            return 35
        if result.status in {
            SourceConversionStatus.FAILED,
            SourceConversionStatus.NO_SOURCES,
            SourceConversionStatus.NOT_CONVERTED,
        }:
            return 100
        return 15

    def conversion_progress_message(self, result: SourceConversionResult) -> str:
        if result.status is SourceConversionStatus.RUNNING:
            # No file count (owner, 23 Nov 2026) and no reference-wide readiness
            # hint: another group's conversion must not change curator-visible
            # progress before this import selects an authorized artifact (ALL-1343).
            return "ABC Literature conversion running"
        if result.status is SourceConversionStatus.CONVERTED:
            return "ABC Literature conversion completed; locating converted Markdown"
        if result.status is SourceConversionStatus.FAILED:
            return self.conversion_failure_message(result)
        if result.status is SourceConversionStatus.NO_SOURCES:
            return "ABC Literature found no convertible source files"
        if result.status is SourceConversionStatus.NOT_CONVERTED:
            return "ABC Literature has no active conversion"
        return "Waiting for ABC Literature conversion status"

    def conversion_failure_message(self, result: SourceConversionResult) -> str:
        """Return aggregate-only ABC conversion failure wording safe for curators.

        ABC's ``conversion_request`` endpoint is reference-wide, so ``error_message``
        and ``per_file_progress`` can name or describe failures on files restricted
        to other groups (ALL-1343). Keep only the aggregate failure state and optional
        conversion job ID here; per-file details are logged server-side only.
        """
        job_id = (result.job_id or "").strip()
        if job_id:
            return f"ABC Literature conversion failed (job {job_id})"
        return "ABC Literature conversion failed"

    def conversion_file_statuses(
        self, result: SourceConversionResult
    ) -> dict[str, SourceConversionFileStatus]:
        """ABC's ``per_file_progress`` status per original, keyed by ``source.referencefile_id``.

        Entries of ABC's current job carry their source's id; entries ABC merges
        in from converted rows carry an id it inferred from the display name, or
        ``source: null``, which are skipped (the file listing decides those). When
        one original has several entries, a failure outranks a pending entry,
        which outranks a success. ``error`` is free text and never read.
        """

        statuses: dict[str, SourceConversionFileStatus] = {}
        for progress in result.per_file_progress:
            source_id = _source_referencefile_id(progress)
            if source_id is None:
                continue
            raw_status = _first_string(progress, "status")
            status = _ABC_FILE_PROGRESS_STATUSES.get((raw_status or "").lower())
            if status is None:
                raise DocumentSourceError(
                    "ABC Literature conversion returned an unknown per-file status"
                )
            current = statuses.get(source_id)
            if current is None or (
                _FILE_STATUS_PRECEDENCE[status] > _FILE_STATUS_PRECEDENCE[current]
            ):
                statuses[source_id] = status
        return statuses

    def provider_metadata_artifacts_for_source(
        self,
        source_artifact: SourceArtifact,
        artifacts: list[SourceArtifact] | tuple[SourceArtifact, ...],
    ) -> tuple[SourceArtifact, ...]:
        """Return ABC figure-metadata JSON sidecars for a source PDF.

        Sidecars of the source's own class are kept (``converted_main_figure_metadata``
        for a main PDF), preferring those named after its figures or starting
        with ``{source}_image_``; when no name matches, every sidecar of that
        class is kept, so a main paper whose main text came from another main
        PDF keeps that text's sidecars. Sidecars of the other class are never
        used in place of the source's own: a main paper without main-figure
        metadata gets no supplement sidecars.
        """

        metadata_candidates = [
            artifact
            for artifact in artifacts
            if artifact.role is SourceArtifactRole.PROVIDER_METADATA
            and artifact.artifact_format is SourceArtifactFormat.JSON
            and artifact.status in {
                SourceArtifactStatus.AVAILABLE,
                SourceArtifactStatus.UNKNOWN,
            }
            and _same_reference(source_artifact, artifact)
        ]
        expected_class = _expected_figure_metadata_file_class(source_artifact)
        if expected_class:
            metadata_candidates = [
                artifact
                for artifact in metadata_candidates
                if _artifact_file_class(artifact) == expected_class
            ]
        if not metadata_candidates:
            return ()

        exact_display_names = _figure_artifact_display_names_for_source(
            source_artifact=source_artifact,
            artifacts=artifacts,
        )
        if exact_display_names:
            metadata_candidates = [
                artifact
                for artifact in metadata_candidates
                if str(artifact.display_name or "").strip() in exact_display_names
            ]
        else:
            display_prefixes = _source_display_prefixes(source_artifact)
            if display_prefixes:
                display_matched = [
                    artifact
                    for artifact in metadata_candidates
                    if _artifact_display_name_matches_prefix(artifact, display_prefixes)
                ]
                if display_matched:
                    metadata_candidates = display_matched

        return tuple(
            sorted(
                metadata_candidates,
                key=lambda artifact: (
                    str(artifact.display_name or "").strip().lower(),
                    artifact.artifact_id,
                ),
            )
        )

    def conversion_page_provenance_status(
        self,
        result: SourceConversionResult,
        *,
        converted_artifact_id: str,
    ) -> tuple[bool, str | None]:
        """Return ``(declared, artifact_id_or_none)`` from ABC's conversion response."""

        return _conversion_page_provenance_id(
            result,
            converted_artifact_id=converted_artifact_id,
        )

    def page_provenance_artifact_for_converted_text(
        self,
        *,
        source_artifact: SourceArtifact,
        converted_artifact: SourceArtifact,
        artifacts: Sequence[SourceArtifact] = (),
        conversion_result: SourceConversionResult | None = None,
        authorized_group_ids: tuple[str, ...] | list[str] | set[str] | None = None,
        require_source_binding: bool = False,
    ) -> SourceArtifact | None:
        """Return the ABC page-provenance JSON sidecar for a PDF-converted Markdown artifact.

        Prefers the explicit ``page_provenance_referencefile_id`` from
        ``conversion_request`` when present (respecting explicit ``null`` so
        PMC XML and pre-SCRUM-6977 conversions remain page-less), and otherwise
        matches ``FINAL`` ``converted_page_provenance_main`` /
        ``converted_page_provenance_supplement`` rows from ``show_all`` by exact
        ABC ``display_name`` match with ``converted_artifact`` and non-conflicting
        source PDF binding. Caller group authorization and (under ``SERVICE``
        bearers) source-PDF binding are applied before selecting the newest
        candidate. Exact Markdown and PDF SHA-256 verification still runs at
        ingestion time.
        """
        if source_artifact.artifact_format is not SourceArtifactFormat.PDF:
            return None
        if _artifact_is_tei_derived(converted_artifact) or _display_name_is_nxml_derived(
            converted_artifact.display_name
        ):
            return None

        converted_class = _artifact_file_class(converted_artifact)
        if converted_class == "converted_merged_main":
            expected_class = _PAGE_PROVENANCE_MAIN_FILE_CLASS
            is_supplement = False
        elif converted_class == "converted_merged_supplement":
            expected_class = _PAGE_PROVENANCE_SUPPLEMENT_FILE_CLASS
            is_supplement = True
        else:
            return None

        if conversion_result is not None:
            found_entry, explicit_id = _conversion_page_provenance_id(
                conversion_result,
                converted_artifact_id=converted_artifact.artifact_id,
            )
            if found_entry:
                if explicit_id is None:
                    return None
                listed = next(
                    (
                        artifact
                        for artifact in artifacts
                        if artifact.artifact_id == explicit_id
                    ),
                    None,
                )
                if listed is not None:
                    if require_source_binding and not artifact_is_bound_to_source(
                        listed, source_artifact
                    ):
                        return None
                    if authorized_group_ids is not None and not source_artifact_is_authorized(
                        listed,
                        authorized_group_ids=authorized_group_ids,
                    ):
                        return None
                    return listed
                synthesized = SourceArtifact(
                    provider=self.provider_id,
                    artifact_id=explicit_id,
                    role=SourceArtifactRole.PAGE_PROVENANCE,
                    artifact_format=SourceArtifactFormat.JSON,
                    status=SourceArtifactStatus.AVAILABLE,
                    reference_id=converted_artifact.reference_id,
                    reference_curie=converted_artifact.reference_curie,
                    access_policy=source_artifact.access_policy,
                    metadata={
                        "file_class": expected_class,
                        "file_extension": "json",
                        "file_publication_status": _PUBLISHED_STATUS,
                    },
                )
                if require_source_binding and not artifact_is_bound_to_source(
                    synthesized, source_artifact
                ):
                    return None
                if authorized_group_ids is not None and not source_artifact_is_authorized(
                    synthesized,
                    authorized_group_ids=authorized_group_ids,
                ):
                    return None
                return synthesized

        converted_display_name = _abc_display_name(converted_artifact)
        if not converted_display_name:
            return None
        converted_source_id = _provenance_source_id(converted_artifact)
        if (
            converted_source_id is not None
            and converted_source_id != source_artifact.artifact_id
        ):
            return None

        candidates: list[SourceArtifact] = []
        for artifact in artifacts:
            if (
                artifact.role is not SourceArtifactRole.PAGE_PROVENANCE
                or artifact.artifact_format is not SourceArtifactFormat.JSON
                or artifact.status is not SourceArtifactStatus.AVAILABLE
                or not _is_published(artifact)
                or _artifact_file_class(artifact) != expected_class
                or not _same_reference(converted_artifact, artifact)
            ):
                continue
            if _abc_display_name(artifact) != converted_display_name:
                continue
            cand_source_id = _provenance_source_id(artifact)
            if cand_source_id is not None and (
                cand_source_id != source_artifact.artifact_id
                or (
                    converted_source_id is not None
                    and cand_source_id != converted_source_id
                )
            ):
                continue
            if is_supplement and cand_source_id != source_artifact.artifact_id:
                continue
            if require_source_binding and not artifact_is_bound_to_source(
                artifact, source_artifact
            ):
                continue
            if authorized_group_ids is not None and not source_artifact_is_authorized(
                artifact,
                authorized_group_ids=authorized_group_ids,
            ):
                continue
            candidates.append(artifact)

        if not candidates:
            return None
        return max(candidates, key=_artifact_id_sort_key)

    async def list_artifacts(
        self,
        reference: SourceReference | str,
        *,
        request_bearer_token: str | None = None,
    ) -> list[SourceArtifact]:
        reference_lookup = _reference_lookup_value(reference)
        try:
            payload = await self._client.show_referencefiles(
                reference_lookup,
                request_bearer_token=request_bearer_token,
            )
        except ABCLiteratureHTTPError as exc:
            _raise_if_login_refused(exc, "ABC Literature artifact listing failed")
            if exc.status_code in _UNAVAILABLE_HTTP_STATUSES or 500 <= exc.status_code < 600:
                raise DocumentSourceUnavailable(
                    "ABC Literature artifact listing failed"
                ) from exc
            raise DocumentSourceError("ABC Literature artifact listing failed") from exc
        except ABCLiteratureClientError as exc:
            raise DocumentSourceError("ABC Literature artifact listing failed") from exc
        files = _extract_referencefiles(payload)
        # ``show_all`` is one flat row per file. A converted text row names the
        # file it was made from in ``source`` (ABC's own lineage); that row is
        # mapped after its original so it can carry the original's id and
        # access policy.
        mapped: dict[int, SourceArtifact] = {}
        artifacts_by_id: dict[str, SourceArtifact] = {}
        linked_rows: list[tuple[int, Mapping[str, Any]]] = []
        page_provenance_rows: list[tuple[int, Mapping[str, Any]]] = []
        for index, file_payload in enumerate(files):
            if _is_source_linked_converted_payload(file_payload):
                linked_rows.append((index, file_payload))
                continue
            if _is_page_provenance_payload(file_payload):
                page_provenance_rows.append((index, file_payload))
                continue
            artifact = self._map_referencefile(
                file_payload,
                reference=reference,
                default_available_when_status_missing=_is_converted_payload(
                    file_payload
                ),
            )
            mapped[index] = artifact
            artifacts_by_id.setdefault(artifact.artifact_id, artifact)
        for index, file_payload in linked_rows:
            source_id = _source_referencefile_id(file_payload)
            if source_id is None:
                # ABC could not tell which file this text came from, so it can
                # carry no file's access rule: never offered.
                continue
            original = artifacts_by_id.get(source_id)
            if original is None:
                # ABC builds ``source`` from the same listing, so this means an
                # inconsistent ABC answer. Leave this one file out, report it,
                # and keep listing the paper's other files.
                _report_converted_row_with_unlisted_source(
                    converted_artifact_id=_first_string(
                        file_payload, "referencefile_id", "id"
                    ),
                    source_artifact_id=source_id,
                    reference=reference_lookup,
                )
                continue
            # The row keeps its own access rule, as ABC's ``download_file``
            # applies it to this row (no-MOD grant included); the original's
            # rule is read from the original through ``parent_artifact_id``.
            # A reader must check both, separately.
            mapped[index] = self._map_referencefile(
                file_payload,
                reference=reference,
                parent_artifact_id=original.artifact_id,
                source_reference_id=original.reference_id,
                source_reference_curie=original.reference_curie,
                default_available_when_status_missing=True,
                null_mod_grants_any_group=True,
            )
        for index, file_payload in page_provenance_rows:
            source_id = _source_referencefile_id(file_payload)
            original = artifacts_by_id.get(source_id) if source_id is not None else None
            mapped[index] = self._map_referencefile(
                file_payload,
                reference=reference,
                parent_artifact_id=(
                    original.artifact_id if original is not None else source_id
                ),
                source_reference_id=original.reference_id if original is not None else None,
                source_reference_curie=(
                    original.reference_curie if original is not None else None
                ),
                default_available_when_status_missing=False,
                null_mod_grants_any_group=True,
            )
        artifacts: list[SourceArtifact] = []
        seen_artifact_ids: set[str] = set()
        for index in sorted(mapped):
            artifact = mapped[index]
            if artifact.artifact_id in seen_artifact_ids:
                continue
            artifacts.append(artifact)
            seen_artifact_ids.add(artifact.artifact_id)
        return artifacts

    async def find_artifacts_by_checksum(
        self,
        checksum: str,
        *,
        request_bearer_token: str | None = None,
    ) -> list[SourceArtifact]:
        try:
            payloads = await self._client.lookup_referencefile_by_md5(
                checksum,
                request_bearer_token=request_bearer_token,
            )
        except ABCLiteratureClientError as exc:
            _raise_if_login_refused(exc, "ABC Literature checksum lookup failed")
            raise DocumentSourceError("ABC Literature checksum lookup failed") from exc
        artifacts: list[SourceArtifact] = []
        references: dict[str, SourceReference] = {}
        for payload in payloads:
            curie = _first_string(payload, "reference_curie")
            is_open_access = payload.get("open_access") is True
            if curie is None:
                raise DocumentSourceError(
                    "ABC Literature checksum match missing reference_curie"
                )
            # by_md5 omits cross_references (PMID/DOI) for every match and
            # collapses an unset license flag to false for non-open-access
            # rows. Fetch the reference once per curie so both license
            # checks and external_ids come from the authoritative record.
            if curie not in references:
                references[curie] = await self.resolve_reference(
                    curie, request_bearer_token=request_bearer_token
                )
            reference = references[curie]
            reference_id = _first_string(payload, "reference_id")
            if reference.reference_curie != curie or (
                reference_id is not None and reference.reference_id != reference_id
            ):
                raise DocumentSourceError("ABC Literature checksum reference mismatch")
            if not is_open_access and (
                "copyright_license_name" not in reference.metadata
                or "copyright_license_open_access" not in reference.metadata
            ):
                raise DocumentSourceError("ABC Literature checksum reference lacks license metadata")
            source_artifact = self._map_referencefile(payload, reference=reference)
            artifacts.append(source_artifact)
            for converted in _extract_converted_referencefiles(payload):
                artifacts.append(
                    self._map_referencefile(
                        converted,
                        parent_artifact_id=source_artifact.artifact_id,
                        inherited_access_policy=source_artifact.access_policy,
                        source_reference_id=source_artifact.reference_id,
                        source_reference_curie=source_artifact.reference_curie,
                        default_available_when_status_missing=True,
                    )
                )
        return artifacts

    async def download_artifact(
        self,
        artifact_id: str,
        *,
        request_bearer_token: str | None = None,
        max_bytes: int | None = None,
    ) -> bytes:
        """Download one ABC file, stopping mid-stream once ``max_bytes`` is passed.

        ABC's ``download_file`` answers 403 when the caller may not read the
        file, 404 when the stored file is missing and 502 when its storage
        cannot be reached (ABC PR 1392; before it, a missing stored file was an
        unhandled 500, which stays a generic download failure here). The client
        reports a timeout as 504, a transport failure as 502 and a stream over
        ``max_bytes`` as 413.
        """
        try:
            return await self._client.download_referencefile(
                artifact_id,
                request_bearer_token=request_bearer_token,
                max_bytes=max_bytes,
            )
        except ABCLiteratureHTTPError as exc:
            _raise_if_login_refused(exc, "ABC Literature artifact download failed")
            if exc.status_code == 403:
                raise DocumentSourceAccessDenied(
                    "Document-source artifact access was denied"
                ) from exc
            if exc.status_code == 404:
                raise DocumentSourceArtifactNotFound(
                    "ABC Literature has no stored file for this artifact"
                ) from exc
            if exc.status_code in _UNAVAILABLE_HTTP_STATUSES:
                raise DocumentSourceUnavailable(
                    "ABC Literature or its file storage could not be reached"
                ) from exc
            if exc.status_code == 413 and max_bytes is not None:
                raise DocumentSourceArtifactTooLarge(
                    f"ABC Literature artifact is larger than {max_bytes} bytes",
                    max_bytes=max_bytes,
                ) from exc
            raise DocumentSourceError(
                "ABC Literature artifact download failed"
            ) from exc
        except ABCLiteratureClientError as exc:
            raise DocumentSourceError("ABC Literature artifact download failed") from exc

    async def check_conversion_status(
        self,
        reference: SourceReference | SourceArtifact | str,
        *,
        request_bearer_token: str | None = None,
    ) -> SourceConversionResult:
        return await self.request_conversion(reference, dry_run=True, request_bearer_token=request_bearer_token)

    async def request_conversion(
        self,
        reference: SourceReference | SourceArtifact | str,
        *,
        wait: bool = False,
        dry_run: bool = False,
        request_bearer_token: str | None = None,
    ) -> SourceConversionResult:
        reference_lookup = _conversion_reference_lookup_value(reference)
        try:
            payload = await self._client.request_referencefile_conversion(
                reference_lookup,
                wait=wait,
                dry_run=dry_run,
                request_bearer_token=request_bearer_token,
            )
        except ABCLiteratureClientError as exc:
            _raise_if_login_refused(exc, "ABC Literature conversion request failed")
            if isinstance(exc, ABCLiteratureHTTPError) and exc.status_code == 403:
                raise DocumentSourceAccessDenied("Document-source conversion access was denied") from exc
            if isinstance(exc, ABCLiteratureHTTPError) and 500 <= exc.status_code < 600:
                message = (
                    "ABC Literature conversion status unavailable" if dry_run
                    else "ABC Literature conversion request failed"
                )
                raise DocumentSourceUnavailable(message) from exc
            raise DocumentSourceError("ABC Literature conversion request failed") from exc
        return _map_conversion_result(payload, provider=self.provider_id)

    def will_convert_uploaded_supplement(self, file_extension: str) -> bool:
        """Return whether ABC converts a final supplement with ``file_extension``."""
        normalized_ext = str(file_extension or "").strip().lower().lstrip(".")
        return normalized_ext in _CONVERTIBLE_SUPPLEMENT_EXTENSIONS

    async def upload_supplement_artifact(
        self,
        *,
        reference_curie: str,
        filename: str,
        display_name: str,
        file_extension: str,
        content: bytes,
        content_type: str,
        group_id: str,
        request_bearer_token: str,
    ) -> SourceSupplementUploadResult:
        """Upload a final supplementary file to ABC Literature as the authenticated curator."""
        normalized_curie = str(reference_curie or "").strip()
        normalized_display = str(display_name or "").strip()
        normalized_ext = str(file_extension or "").strip().lower().lstrip(".")
        normalized_mod = str(group_id or "").strip()
        token = str(request_bearer_token or "").strip()
        if not token:
            raise DocumentSourceLoginExpired("Curator sign-in is required to upload supplements to ABC Literature")
        if not normalized_curie:
            raise DocumentSourceConfigError("reference_curie is required for ABC supplement upload")
        if not normalized_mod:
            raise DocumentSourceConfigError("mod_abbreviation is required for ABC supplement upload")

        try:
            rows = await self._client.upload_supplement_referencefile(
                reference_curie=normalized_curie,
                display_name=normalized_display,
                file_extension=normalized_ext,
                mod_abbreviation=normalized_mod,
                filename=filename,
                content=content,
                content_type=content_type,
                request_bearer_token=token,
            )
        except ABCLiteratureConfigError as exc:
            raise DocumentSourceConfigError(str(exc)) from exc
        except ABCLiteratureHTTPError as exc:
            _raise_if_login_refused(exc, "ABC Literature supplement upload failed")
            if exc.status_code == 403:
                raise DocumentSourceAccessDenied(
                    "ABC Literature denied permission to upload a supplement to this reference."
                ) from exc
            if exc.status_code == 422:
                raise DocumentSourceUploadRejected(
                    "ABC Literature could not accept this supplement for the reference "
                    "(the paper may not be in your MOD's corpus or a classification/extraction "
                    "job may currently be running in ABC). You can retry or upload locally to "
                    "AI Curation only.",
                    status_code=422,
                    can_retry_local_only=True,
                ) from exc
            if exc.status_code in _UNAVAILABLE_HTTP_STATUSES or 500 <= exc.status_code < 600:
                raise DocumentSourceUnavailable(
                    "ABC Literature is temporarily unavailable for supplement uploads."
                ) from exc
            raise DocumentSourceError("ABC Literature supplement upload failed") from exc
        except ABCLiteratureClientError as exc:
            raise DocumentSourceError("ABC Literature supplement upload failed") from exc

        selected_row = next(
            (
                row
                for row in rows
                if str(row.get("file_class") or "").strip().casefold() == _SUPPLEMENT_FILE_CLASS
                and _first_string(row, "referencefile_id", "id")
            ),
            None,
        )
        if selected_row is None:
            raise DocumentSourceError(
                "ABC Literature supplement upload returned no valid supplement file record"
            )
        enriched_row = dict(selected_row)
        for key, fallback in (
            ("file_class", _SUPPLEMENT_FILE_CLASS),
            ("file_extension", normalized_ext),
            ("file_publication_status", _PUBLISHED_STATUS),
            ("display_name", normalized_display),
            ("reference_curie", normalized_curie),
        ):
            if not enriched_row.get(key):
                enriched_row[key] = fallback
        if not enriched_row.get("referencefile_mods"):
            enriched_row["referencefile_mods"] = [{"mod_abbreviation": normalized_mod}]
        artifact = self._map_referencefile(
            enriched_row,
            reference=normalized_curie,
            default_available_when_status_missing=True,
        )
        return SourceSupplementUploadResult(
            provider=self.provider_id,
            artifact=artifact,
            reference_curie=normalized_curie,
            group_id=normalized_mod,
            will_provider_convert=self.will_convert_uploaded_supplement(normalized_ext),
        )

    async def health(self) -> DocumentSourceHealth:
        try:
            await self._client.search_references({"limit": 1})
        except ABCLiteratureHTTPError as exc:
            if exc.status_code == 401:
                return DocumentSourceHealth(
                    provider=self.provider_id,
                    ok=True,
                    message="ABC Literature endpoint reachable; request authentication required",
                    metadata={"auth": "request_bearer"},
                )
            return DocumentSourceHealth(
                provider=self.provider_id,
                ok=False,
                message=str(exc),
            )
        except ABCLiteratureClientError as exc:
            return DocumentSourceHealth(
                provider=self.provider_id,
                ok=False,
                message=str(exc),
            )
        return DocumentSourceHealth(
            provider=self.provider_id,
            ok=True,
            message="ABC Literature search endpoint reachable",
        )

    def reference_scope_warning(
        self,
        reference: SourceReference,
        *,
        authorized_group_ids: Sequence[str],
    ) -> SourceReferenceScopeWarning | None:
        """Warn when an ABC reference is not in any of the curator's MOD corpora.

        Uses ``mod_corpus_associations`` already returned by ABC's reference
        endpoint so Resolve makes zero extra HTTP calls. Returns ``None`` when:
        - the caller has no canonical Alliance MOD group,
        - corpus associations were absent or unreadable on the reference, or
        - at least one of the caller's MODs has ``corpus is True``.
        """

        valid_mods = canonical_alliance_mods()
        curator_mods = tuple(
            sorted(
                {
                    normalized
                    for group_id in authorized_group_ids
                    if isinstance(group_id, str)
                    and (normalized := group_id.strip().upper()) in valid_mods
                }
            )
        )
        if not curator_mods:
            return None

        raw_associations = reference.metadata.get(_MOD_CORPUS_ASSOCIATIONS_METADATA_KEY)
        if not isinstance(raw_associations, Mapping):
            return None

        if any(raw_associations.get(mod) is True for mod in curator_mods):
            return None

        in_corpus_mods = in_corpus_mods_from_associations(raw_associations)
        currently_in_text = (
            f"currently in: {', '.join(in_corpus_mods)}" if in_corpus_mods else ""
        )
        currently_in_suffix = f" ({currently_in_text})" if currently_in_text else ""

        if len(curator_mods) == 1:
            mod = curator_mods[0]
            if raw_associations.get(mod) is False:
                return SourceReferenceScopeWarning(
                    code="outside_corpus",
                    label=f"Outside {mod} corpus",
                    message=(
                        f"This reference is marked outside the {mod} corpus"
                        f"{currently_in_suffix}. Saving topic tags in ABC will "
                        f"move it into the {mod} corpus."
                    ),
                    member_groups=in_corpus_mods,
                )
            if mod in raw_associations:
                return SourceReferenceScopeWarning(
                    code="unconfirmed_corpus",
                    label=f"Not confirmed in {mod} corpus",
                    message=(
                        f"This reference is not yet confirmed in the {mod} corpus"
                        f"{currently_in_suffix}. Saving topic tags in ABC will "
                        f"add it to the {mod} corpus."
                    ),
                    member_groups=in_corpus_mods,
                )
            return SourceReferenceScopeWarning(
                code="not_in_corpus",
                label=f"Not in {mod} corpus",
                message=(
                    f"This reference is not in the {mod} corpus"
                    f"{currently_in_suffix}. Saving topic tags in ABC will "
                    f"add it to the {mod} corpus."
                ),
                member_groups=in_corpus_mods,
            )

        outside_mods = tuple(
            mod for mod in curator_mods if raw_associations.get(mod) is False
        )
        unconfirmed_mods = tuple(
            mod
            for mod in curator_mods
            if mod in raw_associations and raw_associations.get(mod) is None
        )
        mod_list_and = format_mod_list(curator_mods, conjunction="and")
        mod_list_or = format_mod_list(curator_mods, conjunction="or")

        if len(outside_mods) == len(curator_mods):
            return SourceReferenceScopeWarning(
                code="outside_corpus",
                label="Outside your MOD corpus",
                message=(
                    f"This reference is marked outside the {mod_list_and} corpora"
                    f"{currently_in_suffix}. Saving topic tags in ABC will move "
                    "it into that MOD's corpus."
                ),
                member_groups=in_corpus_mods,
            )
        if len(unconfirmed_mods) == len(curator_mods):
            return SourceReferenceScopeWarning(
                code="unconfirmed_corpus",
                label="Not confirmed in your MOD corpus",
                message=(
                    f"This reference is not yet confirmed in the {mod_list_or} corpus"
                    f"{currently_in_suffix}. Saving topic tags in ABC will add it "
                    "to that MOD's corpus."
                ),
                member_groups=in_corpus_mods,
            )
        if outside_mods:
            detail_parts = [f"marked outside: {', '.join(outside_mods)}"]
            if currently_in_text:
                detail_parts.append(currently_in_text)
            detail_suffix = f" ({'; '.join(detail_parts)})"
            return SourceReferenceScopeWarning(
                code="outside_corpus",
                label="Outside your MOD corpus",
                message=(
                    f"This reference is not in the {mod_list_or} corpus"
                    f"{detail_suffix}. Saving topic tags in ABC will add or move "
                    "it into that MOD's corpus."
                ),
                member_groups=in_corpus_mods,
            )
        return SourceReferenceScopeWarning(
            code="not_in_corpus",
            label="Not in your MOD corpus",
            message=(
                f"This reference is not in the {mod_list_or} corpus"
                f"{currently_in_suffix}. Saving topic tags in ABC will add it "
                "to that MOD's corpus."
            ),
            member_groups=in_corpus_mods,
        )

    def _map_reference(self, payload: Mapping[str, Any]) -> SourceReference:
        reference_id = _first_string(payload, "reference_id", "id")
        reference_curie = _first_string(payload, "reference_curie", "curie")
        metadata = dict(
            _compact_metadata(
                payload,
                exclude={
                    "abstract",
                    "full_text",
                    "files",
                    "referencefiles",
                    _MOD_CORPUS_ASSOCIATIONS_METADATA_KEY,
                },
            )
        )
        mod_corpus_associations = parse_mod_corpus_associations(payload)
        if mod_corpus_associations is not None:
            metadata[_MOD_CORPUS_ASSOCIATIONS_METADATA_KEY] = mod_corpus_associations
        raw_open_access = metadata.get("copyright_license_open_access")
        open_access = raw_open_access if isinstance(raw_open_access, bool) else None
        return SourceReference(
            provider=self.provider_id,
            reference_id=reference_id,
            reference_curie=reference_curie,
            title=_first_string(payload, "title", "display_name"),
            external_ids=_extract_external_ids(payload),
            metadata=metadata,
            open_access=open_access,
        )

    def _map_referencefile(
        self,
        payload: Mapping[str, Any],
        *,
        reference: SourceReference | str | None = None,
        parent_artifact_id: str | None = None,
        inherited_access_policy: SourceAccessPolicy | None = None,
        source_reference_id: str | None = None,
        source_reference_curie: str | None = None,
        default_available_when_status_missing: bool = False,
        null_mod_grants_any_group: bool | None = None,
    ) -> SourceArtifact:
        artifact_id = _first_string(payload, "referencefile_id", "id")
        if not artifact_id:
            raise DocumentSourceError("ABC Literature referencefile payload missing id")

        reference_id = (
            source_reference_id
            or _first_string(payload, "reference_id")
            or _reference_id(reference)
        )
        reference_curie = (
            source_reference_curie
            or _first_string(payload, "reference_curie")
            or _reference_curie(reference)
        )
        file_class = _first_string(payload, "file_class") or ""
        file_extension = _first_string(payload, "file_extension") or ""
        role = _map_artifact_role(file_class=file_class, extension=file_extension)
        status = _map_artifact_status(payload)
        if (
            default_available_when_status_missing
            and status is SourceArtifactStatus.UNKNOWN
            and not _has_artifact_status_signal(payload)
        ):
            status = SourceArtifactStatus.AVAILABLE
        mod_abbreviations = _extract_access_group_ids(payload)
        access_policy = inherited_access_policy or _map_access_policy(
            payload,
            mod_abbreviations=mod_abbreviations,
            null_mod_grants_any_group=(
                _is_original_file_class(file_class)
                if null_mod_grants_any_group is None
                else null_mod_grants_any_group
            ),
            license_access=_license_access(payload, reference),
        )
        metadata = dict(
            _compact_metadata(
                payload,
                exclude={"converted_referencefiles", "referencefile_mods"},
            )
        )
        if mod_abbreviations:
            metadata[_MOD_ABBREVIATIONS_METADATA_KEY] = tuple(sorted(mod_abbreviations))
        source_referencefile_id = _source_referencefile_id(payload)
        if source_referencefile_id is not None:
            metadata["source_referencefile_id"] = source_referencefile_id
        metadata["abc_display_name"] = _first_string(payload, "display_name")
        if isinstance(reference, SourceReference) and reference.external_ids:
            metadata["external_ids"] = {
                key: list(value) if isinstance(value, (list, tuple)) else value
                for key, value in reference.external_ids.items()
            }

        return SourceArtifact(
            provider=self.provider_id,
            artifact_id=artifact_id,
            role=role,
            artifact_format=_map_artifact_format(file_extension),
            status=status,
            reference_id=reference_id,
            reference_curie=reference_curie,
            display_name=_first_string(payload, "display_name", "filename", "name"),
            md5sum=_first_string(payload, "md5sum", "md5"),
            parent_artifact_id=parent_artifact_id,
            access_policy=access_policy,
            metadata=metadata,
            size_bytes=_non_negative_int_or_none(payload.get("file_size")),
        )


def _reference_lookup_value(reference: SourceReference | str) -> str:
    if isinstance(reference, SourceReference):
        value = reference.reference_curie or reference.reference_id
    else:
        value = reference
    if not value:
        raise DocumentSourceError("reference_curie or reference_id is required")
    return value


def _conversion_reference_lookup_value(reference: SourceReference | SourceArtifact | str) -> str:
    if isinstance(reference, SourceArtifact):
        value = reference.reference_curie or reference.reference_id
    else:
        value = _reference_lookup_value(reference)
    if not value:
        raise DocumentSourceError("reference_curie or reference_id is required")
    return value


def _reference_id(reference: SourceReference | str | None) -> str | None:
    if isinstance(reference, SourceReference):
        return reference.reference_id
    return None


def _map_conversion_result(
    payload: Mapping[str, Any],
    *,
    provider: str,
) -> SourceConversionResult:
    converted_classes = list(_string_tuple(payload.get("converted_classes")))
    if any(
        item.get("main_converted") is True
        for item in _mapping_tuple(payload.get("per_mod_status"))
    ) and "converted_merged_main" not in converted_classes:
        converted_classes.append("converted_merged_main")

    return SourceConversionResult(
        provider=provider,
        status=_map_conversion_status(_first_string(payload, "status")),
        reference_id=_first_string(payload, "reference_id"),
        reference_curie=_first_string(payload, "reference_curie"),
        job_id=_first_string(payload, "job_id"),
        error_message=_first_string(payload, "error_message"),
        converted_classes=tuple(converted_classes),
        per_file_progress=_mapping_tuple(payload.get("per_file_progress")),
        metadata=_compact_metadata(
            payload,
            exclude={"per_file_progress", "per_mod_status"},
        ),
    )


def _map_conversion_status(status: str | None) -> SourceConversionStatus:
    normalized = (status or "").strip().lower()
    if normalized == "not_converted":
        return SourceConversionStatus.NOT_CONVERTED
    if normalized == "converted":
        return SourceConversionStatus.CONVERTED
    if normalized == "running":
        return SourceConversionStatus.RUNNING
    if normalized == "failed":
        return SourceConversionStatus.FAILED
    if normalized == "no_sources":
        return SourceConversionStatus.NO_SOURCES
    return SourceConversionStatus.UNKNOWN


def _string_tuple(value: object) -> tuple[str, ...]:
    if not _is_non_string_sequence(value):
        return ()
    return tuple(item for item in (_string_or_none(raw) for raw in value) if item)


def _mapping_tuple(value: object) -> tuple[Mapping[str, Any], ...]:
    if not _is_non_string_sequence(value):
        return ()
    return tuple(item for item in value if isinstance(item, Mapping))


def _reference_curie(reference: SourceReference | str | None) -> str | None:
    if isinstance(reference, SourceReference):
        return reference.reference_curie
    if isinstance(reference, str) and ":" in reference:
        return reference
    return None


def _extract_referencefiles(
    payload: Mapping[str, Any] | Sequence[Any],
) -> list[Mapping[str, Any]]:
    if _is_non_string_sequence(payload):
        return [item for item in payload if isinstance(item, Mapping)]

    if not isinstance(payload, Mapping):
        return []

    for key in ("referencefiles", "reference_files", "files", "results"):
        value = payload.get(key)
        if _is_non_string_sequence(value):
            return [item for item in value if isinstance(item, Mapping)]

    return []


def _extract_converted_referencefiles(
    payload: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    value = payload.get("converted_referencefiles")
    if not _is_non_string_sequence(value):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def _report_converted_row_with_unlisted_source(
    *,
    converted_artifact_id: str | None,
    source_artifact_id: str,
    reference: str,
) -> None:
    """Log and report a converted row whose ``source`` is not in the listing."""

    logger.warning(
        "ABC Literature converted file %s names source file %s, which is not "
        "in the listing of %s; the converted file is left out",
        converted_artifact_id,
        source_artifact_id,
        reference,
        extra={"sentry_skip_event": True},
    )
    report_runtime_exception(
        sanitized_runtime_error("ABC converted file names a source missing from the listing"),
        component="document_source",
        operation="converted_source_not_listed",
        tags={"provider": ABC_LITERATURE_PROVIDER_ID},
        context={
            "artifact_id_hash": hash_sentry_identifier(converted_artifact_id),
            "source_artifact_id_hash": hash_sentry_identifier(source_artifact_id),
        },
        level="warning",
        fingerprint=("document_source", "converted_source_not_listed"),
    )


def _is_source_linked_converted_payload(payload: Mapping[str, Any]) -> bool:
    """Whether a ``show_all`` row is converted text that ABC links to its original."""

    file_class = (_first_string(payload, "file_class") or "").lower()
    return file_class in _SOURCE_LINKED_CONVERTED_FILE_CLASSES


def _is_page_provenance_payload(payload: Mapping[str, Any]) -> bool:
    """Whether a ``show_all`` row is an ABC page-provenance sidecar."""

    file_class = (_first_string(payload, "file_class") or "").lower()
    return file_class in _PAGE_PROVENANCE_FILE_CLASSES


def _raise_if_login_refused(exc: ABCLiteratureClientError, message: str) -> None:
    """ABC's 401: the curator's login was refused, in practice because it expired.

    The error keeps the same text this call failed with before (``message``).
    """

    if isinstance(exc, ABCLiteratureHTTPError) and exc.status_code == 401:
        raise DocumentSourceLoginExpired(message) from exc


def _source_referencefile_id(payload: Mapping[str, Any]) -> str | None:
    """The ``referencefile_id`` of ABC's ``source`` object on a ``show_all`` row."""

    source = payload.get("source")
    if not isinstance(source, Mapping):
        return None
    return _first_string(source, "referencefile_id")


def _is_converted_payload(payload: Mapping[str, Any]) -> bool:
    file_class = _first_string(payload, "file_class", "class") or ""
    extension = _first_string(
        payload,
        "file_extension",
        "extension",
        "file_type",
        "type",
    ) or ""
    return _map_artifact_role(
        file_class=file_class,
        extension=extension,
    ) is SourceArtifactRole.CONVERTED_TEXT


def _looks_like_provider_cross_reference(identifier: str) -> bool:
    normalized = identifier.strip()
    if not normalized or any(char.isspace() for char in normalized):
        return False
    lowered = normalized.lower()
    if lowered.startswith(("http://", "https://", "doi:")):
        return False
    return any(char.isalpha() for char in normalized) and any(
        char.isdigit() for char in normalized
    )


def _extract_external_ids(
    payload: Mapping[str, Any],
) -> dict[str, str | Sequence[str]]:
    """Read publication identifiers from ABC's ``cross_references`` objects.

    ABC reference records carry PMID, DOI and PMCID only as cross-references
    (``{"curie": "PMID:123", "curie_prefix": "PMID", "is_obsolete": ...}``).
    Obsolete entries are skipped. ``pmid``/``doi``/``pmcid`` are chosen by
    ``curie_prefix`` and hold the local identifier after the curie's first
    ``:`` (``"123"``, ``"10.1/x"``); an entry without ``curie_prefix`` is
    listed under ``cross_references`` only. ABC allows at most
    one current cross-reference per prefix on a reference; if a payload ever
    carries more than one, no identifier is chosen for that prefix and the
    curies stay listed under ``cross_references``.
    """

    raw_cross_references = payload.get("cross_references")
    if not _is_non_string_sequence(raw_cross_references):
        return {}

    curies: list[str] = []
    local_ids_by_key: dict[str, list[str]] = {}
    for item in raw_cross_references:
        if not isinstance(item, Mapping) or item.get("is_obsolete") is True:
            continue
        curie = _first_string(item, "curie")
        if curie is None:
            continue
        curies.append(curie)
        curie_prefix = _first_string(item, "curie_prefix")
        key = _CROSS_REFERENCE_PREFIX_KEYS.get(curie_prefix) if curie_prefix else None
        _, separator, local_id = curie.partition(":")
        if key is not None and separator and local_id.strip():
            local_ids_by_key.setdefault(key, []).append(local_id.strip())

    external_ids: dict[str, str | Sequence[str]] = {}
    for key, local_ids in local_ids_by_key.items():
        if len(local_ids) == 1:
            external_ids[key] = local_ids[0]
            continue
        logger.warning(
            "ABC reference %s has %d current %s cross-references; leaving %s unset",
            _first_string(payload, "curie", "reference_curie"),
            len(local_ids),
            key,
            key,
        )
    if curies:
        external_ids["cross_references"] = curies
    return external_ids


class _LicenseAccess(Enum):
    """What a reference's copyright license decides in ABC's ``download_file``."""

    OPEN = "open"  # open_access true: every caller, even one with no MOD access
    REFUSED = "refused"  # license with open_access unset: no caller at all
    MOD_RULE = "mod_rule"  # no license, or open_access false: the MOD rows decide


def _license_access(
    payload: Mapping[str, Any],
    reference: SourceReference | str | None,
) -> _LicenseAccess:
    """Read the license decision from the structured ABC fields in hand."""

    if payload.get("open_access") is True:
        return _LicenseAccess.OPEN
    if isinstance(reference, str):
        # Conversion and figure re-listings use an already authorized source.
        return _LicenseAccess.MOD_RULE
    if reference is None:
        return _LicenseAccess.REFUSED
    open_access = (
        reference.open_access
        if reference.open_access is not None
        else reference.metadata.get("copyright_license_open_access")
    )
    if open_access is True:
        return _LicenseAccess.OPEN
    if open_access is False or (
        open_access is None and reference.metadata.get("copyright_license_name") is None
    ):
        return _LicenseAccess.MOD_RULE
    return _LicenseAccess.REFUSED


def _map_access_policy(
    payload: Mapping[str, Any],
    *,
    mod_abbreviations: set[str],
    null_mod_grants_any_group: bool,
    license_access: _LicenseAccess,
) -> SourceAccessPolicy:
    """Map one ABC file row to the access ABC's ``download_file`` grants.

    ABC serves a file when its reference's copyright license is open access
    (any caller); otherwise, unless the license's flag is unset (no caller),
    to a caller with some MOD access when any ``referencefile_mods`` row has
    no MOD, or to a caller whose MOD a row names. The no-MOD grant is honored
    on every original file (main and supplement PDFs, Word and Excel
    supplements, nXML) and on converted supplement rows linked to their
    original, which keep their own rule as ABC applies it. Converted rows
    nested under a ``by_md5`` match still inherit their source's policy, and a
    no-MOD row on any other derived row (main text, figures, figure metadata,
    embeddings) alone grants nothing. A file with no usable MOD rows and no open-access signal stays
    ``UNKNOWN`` and is denied.
    """

    if license_access is _LicenseAccess.OPEN:
        return SourceAccessPolicy(scope=SourceAccessScope.GLOBAL)
    if license_access is _LicenseAccess.REFUSED:
        return SourceAccessPolicy(scope=SourceAccessScope.UNKNOWN)
    if null_mod_grants_any_group and _has_null_mod_entry(payload):
        return SourceAccessPolicy(scope=SourceAccessScope.ANY_GROUP)
    if mod_abbreviations:
        return SourceAccessPolicy(
            scope=SourceAccessScope.RESTRICTED,
            group_ids=tuple(sorted(mod_abbreviations)),
        )
    return SourceAccessPolicy(scope=SourceAccessScope.UNKNOWN)


def _extract_access_group_ids(payload: Mapping[str, Any]) -> set[str]:
    raw_mods = payload.get("referencefile_mods") or []
    if not _is_non_string_sequence(raw_mods):
        return set()

    group_ids: set[str] = set()
    for item in raw_mods:
        if not isinstance(item, Mapping) or "mod_abbreviation" not in item:
            continue
        value = item.get("mod_abbreviation")
        if isinstance(value, str) and value.strip():
            group_ids.add(value.strip())
    return group_ids


def _has_null_mod_entry(payload: Mapping[str, Any]) -> bool:
    raw_mods = payload.get("referencefile_mods") or []
    if not _is_non_string_sequence(raw_mods):
        return False

    for item in raw_mods:
        if (
            isinstance(item, Mapping)
            and "mod_abbreviation" in item
            and item["mod_abbreviation"] is None
        ):
            return True
    return False


def _is_original_file_class(file_class: str) -> bool:
    """Whether an ABC row gets the no-MOD grant as an original file.

    Every class except the ``converted_*`` classes (Markdown, figures, figure
    metadata) and ``embedding`` parquets counts: ``main``, ``supplement``,
    ``nXML``, ``htp_supplement`` and the rest, but also some classes ABC
    derives without the ``converted_`` prefix (``tei``, ``figure``,
    ``thumbnail``, ``inline_image``, ``bw_duplicate``). That is never wider
    than ABC, whose ``download_file`` gives the no-MOD grant to a row of any
    class.
    """

    normalized = file_class.strip().lower()
    return not (normalized.startswith("converted") or normalized == "embedding")


def _same_reference(source_artifact: SourceArtifact, artifact: SourceArtifact) -> bool:
    if source_artifact.reference_id and artifact.reference_id:
        return source_artifact.reference_id == artifact.reference_id
    if source_artifact.reference_curie and artifact.reference_curie:
        return source_artifact.reference_curie == artifact.reference_curie
    return not artifact.reference_id and not artifact.reference_curie


def _is_published(artifact: SourceArtifact) -> bool:
    return (
        str(artifact.metadata.get("file_publication_status") or "").strip().casefold()
        == _PUBLISHED_STATUS
    )


def _artifact_file_class(artifact: SourceArtifact) -> str:
    return str(artifact.metadata.get("file_class") or "").strip().lower()


def _artifact_is_tei_derived(artifact: SourceArtifact) -> bool:
    return _display_name_is_tei_derived(artifact.display_name)


def _display_name_is_tei_derived(display_name: object) -> bool:
    return "_tei" in str(display_name or "").strip().lower()


def _display_name_is_nxml_derived(display_name: object) -> bool:
    return "_nxml" in str(display_name or "").strip().lower()


def _artifact_id_sort_key(artifact: SourceArtifact) -> tuple[int, str]:
    return (len(artifact.artifact_id), artifact.artifact_id)


def _provenance_source_id(artifact: SourceArtifact) -> str | None:
    return artifact.parent_artifact_id or _string_or_none(
        artifact.metadata.get("source_referencefile_id")
    )


def _abc_display_name(artifact: SourceArtifact) -> str | None:
    """Return ABC's explicit ``display_name`` without falling back to ``filename``/``name``."""

    return _string_or_none(artifact.metadata.get("abc_display_name"))


def _conversion_page_provenance_id(
    result: SourceConversionResult,
    *,
    converted_artifact_id: str,
) -> tuple[bool, str | None]:
    """Read ``page_provenance_referencefile_id`` for one converted Markdown entry.

    Returns ``(found_entry_with_field, artifact_id_or_none)`` so an explicit
    ``null`` from ABC suppresses fallback guessing while an absent entry or
    pre-SCRUM-6977 response still permits ``show_all`` matching.
    """

    saw_explicit_null = False
    for progress in result.per_file_progress:
        converted = progress.get("converted")
        if not isinstance(converted, Mapping):
            continue
        if _first_string(converted, "referencefile_id", "id") != converted_artifact_id:
            continue
        if "page_provenance_referencefile_id" not in converted:
            continue
        raw_id = converted.get("page_provenance_referencefile_id")
        if isinstance(raw_id, bool):
            saw_explicit_null = True
            continue
        prov_id = _string_or_none(raw_id)
        if prov_id is not None:
            return True, prov_id
        saw_explicit_null = True
    return (True, None) if saw_explicit_null else (False, None)


def _expected_figure_metadata_file_class(
    source_artifact: SourceArtifact,
) -> str | None:
    source_class = _artifact_file_class(source_artifact)
    if source_class == "main":
        return "converted_main_figure_metadata"
    if source_class == "supplement":
        return "converted_supplement_figure_metadata"
    return None


def _expected_figure_file_class(source_artifact: SourceArtifact) -> str | None:
    source_class = _artifact_file_class(source_artifact)
    if source_class == "main":
        return "converted_main_figure"
    if source_class == "supplement":
        return "converted_supplement_figure"
    return None


def _figure_artifact_display_names_for_source(
    *,
    source_artifact: SourceArtifact,
    artifacts: list[SourceArtifact] | tuple[SourceArtifact, ...],
) -> set[str]:
    expected_class = _expected_figure_file_class(source_artifact)
    prefixes = _source_display_prefixes(source_artifact)
    display_names: set[str] = set()
    for artifact in artifacts:
        artifact_class = _artifact_file_class(artifact)
        if expected_class and artifact_class != expected_class:
            continue
        if not expected_class and artifact_class not in {
            "converted_main_figure",
            "converted_supplement_figure",
        }:
            continue
        if artifact.status not in {
            SourceArtifactStatus.AVAILABLE,
            SourceArtifactStatus.UNKNOWN,
        }:
            continue
        if not _same_reference(source_artifact, artifact):
            continue
        display_name = str(artifact.display_name or "").strip()
        if not display_name:
            continue
        if prefixes and not any(display_name.startswith(prefix) for prefix in prefixes):
            continue
        display_names.add(display_name)
    return display_names


def _source_display_prefixes(source_artifact: SourceArtifact) -> tuple[str, ...]:
    display_name = str(source_artifact.display_name or "").strip()
    if not display_name:
        return ()
    prefixes = [f"{display_name}_image_"]
    if "." in display_name:
        stem = display_name.rsplit(".", 1)[0]
        if stem and stem != display_name:
            prefixes.append(f"{stem}_image_")
    return tuple(dict.fromkeys(prefixes))


def _artifact_display_name_matches_prefix(
    artifact: SourceArtifact,
    prefixes: tuple[str, ...],
) -> bool:
    display_name = str(artifact.display_name or "").strip()
    return any(display_name.startswith(prefix) for prefix in prefixes)


def _map_artifact_role(*, file_class: str, extension: str) -> SourceArtifactRole:
    normalized_class = file_class.strip().lower()
    normalized_extension = extension.strip().lower()
    if (
        normalized_class == "supplement"
        and normalized_extension in _OFFICE_SUPPLEMENT_EXTENSIONS
    ):
        return SourceArtifactRole.SOURCE_SUPPLEMENT
    if normalized_extension == "pdf" or normalized_class in {
        "main",
        "source_pdf",
        "pdf",
    }:
        return SourceArtifactRole.SOURCE_PDF
    if normalized_class in _PAGE_PROVENANCE_FILE_CLASSES:
        if normalized_extension in {"", "json"}:
            return SourceArtifactRole.PAGE_PROVENANCE
        return SourceArtifactRole.UNKNOWN
    if (
        normalized_class in _FIGURE_METADATA_FILE_CLASSES
        and normalized_extension == "json"
    ):
        return SourceArtifactRole.PROVIDER_METADATA
    if normalized_class.startswith("converted") or normalized_extension in {
        "md",
        "xml",
        "txt",
    }:
        return SourceArtifactRole.CONVERTED_TEXT
    return SourceArtifactRole.UNKNOWN


def _map_artifact_format(extension: str) -> SourceArtifactFormat:
    normalized = extension.strip().lower()
    if normalized == "pdf":
        return SourceArtifactFormat.PDF
    if normalized in {"md", "markdown"}:
        return SourceArtifactFormat.MARKDOWN
    if normalized == "xml":
        return SourceArtifactFormat.XML
    if normalized == "txt":
        return SourceArtifactFormat.TEXT
    if normalized == "json":
        return SourceArtifactFormat.JSON
    return SourceArtifactFormat.UNKNOWN


def _map_artifact_status(payload: Mapping[str, Any]) -> SourceArtifactStatus:
    status = _first_string(payload, *_ARTIFACT_STATUS_KEYS)
    normalized = (status or "").strip().lower()
    if normalized in {
        "available",
        "done",
        "complete",
        "completed",
        "final",
        "published",
    }:
        return SourceArtifactStatus.AVAILABLE
    if normalized in {"running", "pending", "processing", "in_progress"}:
        return SourceArtifactStatus.RUNNING
    if normalized in {"failed", "error"}:
        return SourceArtifactStatus.FAILED
    return SourceArtifactStatus.UNKNOWN


def _has_artifact_status_signal(payload: Mapping[str, Any]) -> bool:
    for key in _ARTIFACT_STATUS_KEYS:
        value = payload.get(key)
        if isinstance(value, str):
            if value.strip():
                return True
            continue
        if value is not None:
            return True
    return False


def _first_string(payload: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = payload.get(key)
        normalized = _string_or_none(value)
        if normalized is not None:
            return normalized
    return None


def _string_or_none(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, int):
        return str(value)
    return None


def _non_negative_int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _compact_metadata(
    payload: Mapping[str, Any],
    *,
    exclude: set[str],
) -> Mapping[str, Any]:
    metadata: dict[str, Any] = {}
    for key, value in payload.items():
        if key in exclude:
            continue
        if isinstance(value, str | int | float | bool) or value is None:
            metadata[key] = value
    return metadata


def _is_non_string_sequence(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, Sequence) and not isinstance(
        value,
        (str, bytes, bytearray),
    )
