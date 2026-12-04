"""Provider-normalized Markdown ingestion into the local document pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from collections.abc import Awaitable, Callable
from uuid import UUID

from src.lib.document_files.service import main_file_id, mark_file_failed, mark_file_pending
from src.lib.document_sources.models import DocumentSourceError
from src.lib.document_sources.figure_metadata import (
    apply_provider_figure_page_provenance,
    render_provider_figure_metadata_appendix,
)
from src.lib.document_sources.provenance import sanitize_document_source_provenance
from src.lib.openai_agents.config import get_pdf_document_error_message_max_chars
from src.lib.observability.sentry import application_owned_terminal_failure_capture
from src.lib.observability.runtime import report_runtime_exception
from src.lib.observability.cost_context import costed_document_processing
from src.lib.pipeline.orchestrator import ProcessingResult
from src.lib.pipeline.pdfx_page_provenance import (
    MergedPageProvenance,
    parse_merged_page_provenance,
)
from src.lib.pipeline.processing_receipt import PDFProcessingReceipt
from src.lib.pipeline.text_cleanup import run_text_cleanup
from src.lib.storage_permissions import ensure_writable_directory
from src.models.pipeline import ProcessingStage
from src.models.strategy import ChunkingStrategy

logger = logging.getLogger(__name__)


# These provider schema findings describe recoverable document structure. The
# modern Markdown parser can still produce useful pipeline elements, so retain
# the diagnostics without rejecting the entire document. Unknown/future
# validator errors remain blocking by default.
_NON_BLOCKING_PROVIDER_MARKDOWN_RULES = frozenset({"S01", "S02", "S07"})


class DocumentSourceIngestionError(DocumentSourceError):
    """Raised when provider-backed Markdown cannot be ingested safely."""


class DocumentSourceMarkdownValidationError(DocumentSourceIngestionError):
    """Raised when provider-backed Markdown fails validation."""


class _DocumentHierarchyError(RuntimeError):
    """Content-free hierarchy failure safe for operational reporting."""


def _report_hierarchy_failure(exc: Exception, document_id: str) -> None:
    # Model and database exceptions can contain document text or SQL params.
    try:
        raise _DocumentHierarchyError(
            f"Document hierarchy resolution or persistence failed ({type(exc).__name__})"
        ) from None
    except _DocumentHierarchyError as sanitized:
        sanitized.__context__ = None
        sanitized.__cause__ = None
        error = sanitized

    logger.warning(
        "%s for %s; continuing flat", error, document_id, extra={"sentry_skip_event": True}
    )
    try:
        report_runtime_exception(
            error,
            component="document_ingestion",
            operation="hierarchy_resolution_failed",
            context={"document_id": document_id},
        )
    except Exception:
        # Reporting must not interrupt the explicitly supported flat indexing.
        logger.warning(
            "Document hierarchy failure reporting unavailable for %s",
            document_id,
            extra={"sentry_skip_event": True},
        )


@dataclass(frozen=True, slots=True)
class ProviderMarkdownIngestionRequest:
    """Input for ingesting downloaded provider Markdown into AI Curation."""

    document_id: str
    user_id: str
    document_owner_user_id: int
    markdown: str
    source_provenance: Mapping[str, Any]
    filename: str | None = None
    strategy: ChunkingStrategy | None = None
    provider_figure_metadata: tuple[Mapping[str, Any], ...] = ()
    page_provenance_raw: bytes | str | None = None
    expected_pdf_sha256: str | None = None
    caller_reports_figure_failure: bool = False
    receipt: PDFProcessingReceipt | None = None


@dataclass(frozen=True, slots=True)
class ProviderMarkdownIngestionResult:
    """Result of provider Markdown ingestion."""

    processing_result: ProcessingResult
    element_count: int
    chunk_count: int
    source_markdown_path: str
    processed_json_path: str
    validation_warnings: list[str] = field(default_factory=list)


def resolve_provider_page_provenance(
    raw_page_provenance: MergedPageProvenance | bytes | str | None,
    *,
    markdown: str,
    expected_pdf_sha256: str | None = None,
    context_id: str | None = None,
) -> MergedPageProvenance | None:
    """Validate optional provider page provenance against exact Markdown and PDF bytes.

    Any malformed payload, Markdown SHA-256/length mismatch, or viewer PDF
    SHA-256 mismatch logs a sanitized warning and falls back to ``None`` so
    imports never fail or attach wrong page numbers.
    """

    if raw_page_provenance is None:
        return None
    markdown_bytes = markdown.encode("utf-8")
    if isinstance(raw_page_provenance, MergedPageProvenance):
        if raw_page_provenance.markdown_size_bytes != len(markdown_bytes):
            logger.warning(
                "Ignoring provider page provenance for %s: merged Markdown size mismatch",
                context_id or "document",
                extra={"sentry_skip_event": True},
            )
            return None
        resolved = raw_page_provenance
    else:
        if isinstance(raw_page_provenance, str):
            raw_bytes = raw_page_provenance.encode("utf-8")
        elif isinstance(raw_page_provenance, (bytes, bytearray)):
            raw_bytes = bytes(raw_page_provenance)
        else:
            logger.warning(
                "Ignoring provider page provenance for %s: unsupported payload type %s",
                context_id or "document",
                type(raw_page_provenance).__name__,
                extra={"sentry_skip_event": True},
            )
            return None
        try:
            resolved = parse_merged_page_provenance(
                raw_bytes, merged_markdown=markdown_bytes
            )
        except ValueError as exc:
            logger.warning(
                "Ignoring invalid provider page provenance for %s: %s",
                context_id or "document",
                exc,
                extra={"sentry_skip_event": True},
            )
            return None

    normalized_expected_pdf_sha256 = (
        expected_pdf_sha256.strip().lower()
        if isinstance(expected_pdf_sha256, str) and expected_pdf_sha256.strip()
        else None
    )
    if normalized_expected_pdf_sha256 is None:
        logger.warning(
            "Ignoring provider page provenance for %s: missing expected PDF SHA-256",
            context_id or "document",
            extra={"sentry_skip_event": True},
        )
        return None
    if resolved.pdf_sha256.lower() != normalized_expected_pdf_sha256:
        logger.warning(
            "Ignoring provider page provenance for %s: PDF SHA-256 mismatch",
            context_id or "document",
            extra={"sentry_skip_event": True},
        )
        return None
    return resolved


def provider_markdown_to_pipeline_elements(
    markdown: str,
    provider_figure_metadata: tuple[Mapping[str, Any], ...] = (),
    *,
    page_provenance: MergedPageProvenance | bytes | str | None = None,
    expected_pdf_sha256: str | None = None,
    context_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate provider main-text Markdown and convert it to pipeline elements.

    Returns the elements and non-blocking validation warnings. This step has no
    storage or indexing side effects.
    """

    warnings = _validate_provider_markdown(markdown)
    resolved_provenance = resolve_provider_page_provenance(
        page_provenance,
        markdown=markdown,
        expected_pdf_sha256=expected_pdf_sha256,
        context_id=context_id,
    )
    element_markdown, line_offsets = _prepare_element_markdown_with_source_offsets(
        markdown,
        provider_figure_metadata,
        track_offsets=resolved_provenance is not None,
    )
    if line_offsets is None:
        resolved_provenance = None

    from src.lib.pipeline.pdfx_parser import markdown_to_pipeline_elements

    if resolved_provenance is not None:
        elements = markdown_to_pipeline_elements(
            element_markdown,
            page_provenance=resolved_provenance,
            line_content_byte_offsets=line_offsets,
        )
    else:
        elements = markdown_to_pipeline_elements(element_markdown)
    apply_provider_figure_page_provenance(
        elements,
        provider_figure_metadata,
    )
    if not elements:
        raise DocumentSourceMarkdownValidationError(
            "Provider Markdown produced no usable pipeline elements"
        )
    return elements, warnings


@costed_document_processing
async def ingest_provider_markdown_document(
    request: ProviderMarkdownIngestionRequest,
    *,
    weaviate_client: Any,
) -> ProviderMarkdownIngestionResult:
    """Validate and ingest provider Markdown without invoking PDFX."""

    started_at = datetime.now(timezone.utc)
    stages_completed: list[ProcessingStage] = []
    strategy = request.strategy or ChunkingStrategy.get_research_strategy()
    document_id = _require_non_empty("document_id", request.document_id)
    receipt = request.receipt or PDFProcessingReceipt(document_id=document_id)
    user_id = _require_non_empty("user_id", request.user_id)
    owner_user_id = _require_positive_int(
        "document_owner_user_id", request.document_owner_user_id
    )
    markdown = _require_non_empty_preserving_text("markdown", request.markdown)
    source_provenance = _require_ingestable_provenance(request.source_provenance)
    # Validate the server-captured artifact identity before any ingestion effects.
    # Strict UTF-8 decode/encode preserves BOM, line endings and surrounding whitespace.
    artifact_digest = request.source_provenance.get("converted_artifact_sha256")
    if (
        not source_provenance.get("converted_artifact_id")
        or not isinstance(artifact_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", artifact_digest) is None
        or hashlib.sha256(markdown.encode("utf-8")).hexdigest() != artifact_digest
    ):
        raise DocumentSourceIngestionError("Converted artifact identity does not match supplied Markdown")

    file_id = None
    try:
        await _require_owned_document(document_id, user_id, owner_user_id)
        file_id = await asyncio.to_thread(main_file_id, document_id)
        await _sync_sql_document_status(
            document_id,
            user_id=user_id,
            owner_user_id=owner_user_id,
            status="processing",
        )
        await asyncio.to_thread(mark_file_pending, file_id)
        if request.page_provenance_raw is not None:
            elements, warnings = await run_text_cleanup(
                provider_markdown_to_pipeline_elements,
                markdown,
                request.provider_figure_metadata,
                page_provenance=request.page_provenance_raw,
                expected_pdf_sha256=request.expected_pdf_sha256,
                context_id=document_id,
                log_id=document_id,
            )
        else:
            elements, warnings = await run_text_cleanup(
                provider_markdown_to_pipeline_elements,
                markdown,
                request.provider_figure_metadata,
                log_id=document_id,
            )
        stages_completed.append(ProcessingStage.PARSING)

        source_markdown_path = await _save_source_markdown(
            markdown=markdown,
            file_id=file_id,
            user_id=user_id,
        )
        processed_json_path = await _save_processed_json(
            elements=elements,
            file_id=file_id,
            user_id=user_id,
        )
        await _persist_ingestion_metadata(
            document_id=document_id,
            file_id=file_id,
            user_id=user_id,
            owner_user_id=owner_user_id,
            source_provenance=source_provenance,
            source_markdown_path=source_markdown_path,
            processed_json_path=processed_json_path,
            filename=request.filename,
        )

        chunk_count = await index_owned_document_elements(
            elements,
            document_id=document_id,
            file_id=file_id,
            user_id=user_id,
            owner_user_id=owner_user_id,
            weaviate_client=weaviate_client,
            strategy=strategy,
            sectioning=model_sections(document_id, receipt=receipt),
            receipt=receipt,
            provider_figure_metadata=request.provider_figure_metadata,
            caller_reports_figure_failure=request.caller_reports_figure_failure,
        )
        stages_completed.extend((ProcessingStage.CHUNKING, ProcessingStage.STORING))

        await finalize_new_paper(
            document_id,
            user_id=user_id,
            owner_user_id=owner_user_id,
            weaviate_client=weaviate_client,
        )
        duration_seconds = (datetime.now(timezone.utc) - started_at).total_seconds()
        processing_result = ProcessingResult(
            success=True,
            document_id=document_id,
            stages_completed=stages_completed,
            total_chunks=chunk_count,
            total_embeddings=chunk_count,
            duration_seconds=duration_seconds,
            observability_receipt=receipt.finalize("completed"),
        )
        return ProviderMarkdownIngestionResult(
            processing_result=processing_result,
            element_count=len(elements),
            chunk_count=chunk_count,
            source_markdown_path=source_markdown_path,
            processed_json_path=processed_json_path,
            validation_warnings=warnings,
        )

    except Exception as exc:
        if file_id is not None:
            await asyncio.to_thread(mark_file_failed, file_id, error_message=_safe_error_message(exc))
        await _sync_sql_document_status(
            document_id,
            user_id=user_id,
            owner_user_id=owner_user_id,
            status="failed",
            error_message=_safe_error_message(exc),
        )
        if isinstance(exc, DocumentSourceIngestionError):
            raise
        raise DocumentSourceIngestionError("Provider Markdown ingestion failed") from exc


# How a file's elements get their sections: ``model_sections`` for a paper's main
# file, ``structural_sections`` for a supplement. Returns the sectioned elements and
# the record kept in the file's ``hierarchy_metadata`` column (or ``None``).
FileSectioning = Callable[[list[dict[str, Any]]], Awaitable[tuple[list[dict[str, Any]], Any]]]


def model_sections(document_id: str, *, receipt: PDFProcessingReceipt | None = None) -> FileSectioning:
    """Sections from the hierarchy model, for a paper's main file.

    A model or storage failure leaves the elements flat and is reported, as before.
    """

    async def sectioning(elements: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], Any]:
        try:
            from src.lib.pipeline.hierarchy_resolution import resolve_document_hierarchy

            with receipt.observe_stage("hierarchy") if receipt else nullcontext():
                return await resolve_document_hierarchy(elements)
        except Exception as exc:
            _report_hierarchy_failure(exc, document_id)
            return elements, None

    return sectioning


def structural_sections(*, file_title_is_first_heading: bool, fallback_section: str) -> FileSectioning:
    """Sections from the heading structure alone, for a supplement (no model)."""

    async def sectioning(elements: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], Any]:
        from src.lib.pipeline.structural_sections import apply_structural_sections

        return apply_structural_sections(
            elements, file_title_is_first_heading=file_title_is_first_heading,
            fallback_section=fallback_section,
        ), None

    return sectioning


@dataclass(frozen=True, slots=True)
class PreparedFile:
    """One file's sectioned elements and pieces, before any piece number is reserved."""

    elements: list[dict[str, Any]]
    chunks: list[Any]
    text_bytes: int
    hierarchy_metadata: Any


async def prepare_file_pieces(
    elements: list[dict[str, Any]],
    *,
    document_id: str,
    sectioning: FileSectioning,
    strategy: ChunkingStrategy,
    receipt: PDFProcessingReceipt | None = None,
    stage_checkpoint: Callable[[str], Awaitable[None]] | None = None,
) -> PreparedFile:
    """Section and chunk one file's elements. Nothing is stored."""

    from src.lib.document_files.service import element_text_bytes
    from src.lib.pipeline.chunk import chunk_parsed_document

    # Sectioning never changes element text, so this is the size of the saved elements.
    text_bytes = element_text_bytes(elements)
    if stage_checkpoint is not None:
        await stage_checkpoint("hierarchy")
    sectioned, hierarchy_metadata = await sectioning(elements)
    if stage_checkpoint is not None:
        await stage_checkpoint("chunking")
    with receipt.observe_stage("chunking") if receipt else nullcontext():
        chunks = await chunk_parsed_document(sectioned, strategy, document_id)
    return PreparedFile(
        elements=sectioned, chunks=chunks, text_bytes=text_bytes, hierarchy_metadata=hierarchy_metadata,
    )


async def store_file_pieces(
    prepared: PreparedFile,
    *,
    document_id: str,
    file_id: UUID,
    user_id: str,
    weaviate_client: Any,
    added_to_finished_paper: bool,
    provider_figure_metadata: tuple[Mapping[str, Any], ...] = (),
    caller_reports_figure_failure: bool = False,
    receipt: PDFProcessingReceipt | None = None,
    stage_checkpoint: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[int, int]:
    """Reserve the file's piece range and store its pieces there; returns the range.

    A paper's main file: figure locators run (its text came from the paper's PDF)
    and storing marks the paper's own search-index object as embedding. A file
    added to a finished paper (``added_to_finished_paper``): no figure locators (a
    supplement's tables are never figure candidates) and the paper's own object is
    never written. The file is not marked ready here.
    """

    from src.lib.document_files.service import reserve_file_chunk_range
    from src.lib.pipeline.chunk import offset_chunk_indices
    from src.lib.pipeline.store import store_added_file_pieces, store_to_weaviate

    range_start = await asyncio.to_thread(
        reserve_file_chunk_range, document_id, file_id, len(prepared.chunks)
    )
    chunks = offset_chunk_indices(prepared.chunks, range_start)
    if not added_to_finished_paper:
        from src.lib.pipeline.figure_locator_resolution import resolve_figure_locators

        if stage_checkpoint is not None:
            await stage_checkpoint("figure_locators")
        with (
            receipt.observe_stage("figure_locator") if receipt else nullcontext(),
            application_owned_terminal_failure_capture(sdk_exceptions=True)
            if caller_reports_figure_failure else nullcontext()
        ):
            chunks = await resolve_figure_locators(
                chunks, provider_figure_metadata=provider_figure_metadata,
                record_batch_count=receipt.record_figure_locator_batch_count if receipt else None,
            )
    if stage_checkpoint is not None:
        await stage_checkpoint("vector_storage")
    range_end = range_start + len(chunks) - 1
    store = store_added_file_pieces if added_to_finished_paper else store_to_weaviate
    with receipt.observe_stage("embedding_storage") if receipt else nullcontext():
        await store(chunks, document_id, weaviate_client, user_id, chunk_range=(range_start, range_end))
    return range_start, range_end


async def index_owned_document_elements(
    elements: list[dict[str, Any]],
    *,
    document_id: str,
    file_id: UUID,
    user_id: str,
    owner_user_id: int,
    weaviate_client: Any,
    strategy: ChunkingStrategy,
    sectioning: FileSectioning,
    provider_figure_metadata: tuple[Mapping[str, Any], ...] = (),
    caller_reports_figure_failure: bool = False,
    receipt: PDFProcessingReceipt | None = None,
    stage_checkpoint: Callable[[str], Awaitable[None]] | None = None,
) -> int:
    """Index one main file of a paper: sections, chunking, figures and vector storage.

    This is the per-file part. It reserves the file's piece range, stores and
    verifies that range, and marks the file ready with its text size. The
    caller owns document creation, source-artifact persistence, the paper's
    status and ``finalize_new_paper``. It does not fetch original sources.
    """

    await _require_owned_document(document_id, user_id, owner_user_id)
    from src.lib.document_files.service import mark_file_ready

    prepared = await prepare_file_pieces(
        elements, document_id=document_id, sectioning=sectioning, strategy=strategy,
        stage_checkpoint=stage_checkpoint, receipt=receipt,
    )
    if prepared.hierarchy_metadata:
        try:
            await _store_hierarchy_metadata(
                document_id, file_id, user_id, owner_user_id, prepared.hierarchy_metadata
            )
        except Exception as exc:
            _report_hierarchy_failure(exc, document_id)
    await store_file_pieces(
        prepared, document_id=document_id, file_id=file_id, user_id=user_id,
        weaviate_client=weaviate_client, added_to_finished_paper=False,
        provider_figure_metadata=provider_figure_metadata, stage_checkpoint=stage_checkpoint, receipt=receipt,
        caller_reports_figure_failure=caller_reports_figure_failure,
    )
    await asyncio.to_thread(mark_file_ready, file_id, text_bytes=prepared.text_bytes)
    return len(prepared.chunks)


async def finalize_new_paper(
    document_id: str,
    *,
    user_id: str,
    owner_user_id: int,
    weaviate_client: Any,
) -> None:
    """The paper part, run once after all of a new paper's files are stored.

    Writes the search-index document's status and summed piece count, then
    marks the paper completed (which sets its completion time).
    """

    from src.lib.document_files.service import ready_piece_total
    from src.lib.pipeline.store import update_document_metadata
    from src.models.sql.database import SessionLocal

    def _total() -> int:
        with SessionLocal() as session:
            return ready_piece_total(session, document_id)

    stored_chunks = await asyncio.to_thread(_total)
    await update_document_metadata(
        document_id,
        {"stored_chunks": stored_chunks, "failed_chunks": 0},
        weaviate_client,
        user_id,
    )
    await _sync_sql_document_status(
        document_id,
        user_id=user_id,
        owner_user_id=owner_user_id,
        status="completed",
    )


def _validate_provider_markdown(markdown: str) -> list[str]:
    try:
        from agr_abc_document_parsers import validate_markdown
    except ModuleNotFoundError as exc:  # pragma: no cover - environment guard
        raise DocumentSourceMarkdownValidationError(
            "Markdown validator package is unavailable"
        ) from exc

    result = validate_markdown(markdown)
    errors = getattr(result, "errors", None) or []
    non_blocking_errors = [
        error
        for error in errors
        if str(getattr(error, "rule_id", "")).strip()
        in _NON_BLOCKING_PROVIDER_MARKDOWN_RULES
    ]
    blocking_errors = [error for error in errors if error not in non_blocking_errors]
    if blocking_errors:
        diagnostics = "; ".join(
            _validation_issue_message(error) for error in blocking_errors
        )
        raise DocumentSourceMarkdownValidationError(
            f"Provider Markdown failed schema validation: {diagnostics}"
        )
    warnings = getattr(result, "warnings", None) or []
    diagnostics = [
        _validation_issue_message(issue)
        for issue in [*non_blocking_errors, *warnings]
    ]
    if non_blocking_errors:
        logger.warning(
            "Provider Markdown has recoverable schema findings: %s",
            "; ".join(diagnostics),
        )
    return diagnostics


_IMAGE_ASSET_RE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")


def _strip_markdown_image_assets(markdown: str) -> str:
    """Drop image URLs while keeping alt text available to chunking."""

    return _IMAGE_ASSET_RE.sub(r"\1", markdown)


def _strip_markdown_image_assets_with_source_offsets(
    markdown: str,
) -> tuple[str, list[int | None]]:
    """Strip Markdown image URLs while retaining each line's first original UTF-8 byte."""

    stripped_parts: list[str] = []
    line_first_bytes: list[int | None] = [None]
    orig_byte = 0
    cursor = 0
    prev_was_cr = False

    def _consume_segment(text: str, start_byte: int) -> None:
        nonlocal prev_was_cr
        seg_byte = start_byte
        idx = 0
        length = len(text)
        while idx < length:
            ch = text[idx]
            if ch == "\n":
                if prev_was_cr:
                    # Completes a CRLF split across a stripped empty-alt image.
                    prev_was_cr = False
                else:
                    line_first_bytes.append(None)
                seg_byte += 1
                idx += 1
                continue
            if ch == "\r":
                if idx + 1 < length and text[idx + 1] == "\n":
                    prev_was_cr = False
                    line_first_bytes.append(None)
                    seg_byte += 2
                    idx += 2
                else:
                    prev_was_cr = True
                    line_first_bytes.append(None)
                    seg_byte += 1
                    idx += 1
                continue
            prev_was_cr = False
            if line_first_bytes[-1] is None and not ch.isspace():
                line_first_bytes[-1] = seg_byte
            seg_byte += len(ch.encode("utf-8"))
            idx += 1

    for match in _IMAGE_ASSET_RE.finditer(markdown):
        before = markdown[cursor : match.start()]
        if before:
            stripped_parts.append(before)
            _consume_segment(before, orig_byte)
            orig_byte += len(before.encode("utf-8"))
        alt_prefix = markdown[match.start() : match.start(1)]
        alt_text = match.group(1)
        alt_start_byte = orig_byte + len(alt_prefix.encode("utf-8"))
        if alt_text:
            stripped_parts.append(alt_text)
            _consume_segment(alt_text, alt_start_byte)
        orig_byte += len(match.group(0).encode("utf-8"))
        cursor = match.end()

    tail = markdown[cursor:]
    if tail:
        stripped_parts.append(tail)
        _consume_segment(tail, orig_byte)

    return "".join(stripped_parts), line_first_bytes


def _prepare_element_markdown_with_source_offsets(
    markdown: str,
    provider_figure_metadata: tuple[Mapping[str, Any], ...],
    *,
    track_offsets: bool,
) -> tuple[str, list[int | None] | None]:
    """Append figure metadata and strip image assets, optionally preserving original byte offsets."""

    appendix = render_provider_figure_metadata_appendix(provider_figure_metadata)
    if not track_offsets:
        if not appendix:
            return _strip_markdown_image_assets(markdown), None
        base = markdown.rstrip()
        separator = "\n\n---\n\n" if base else ""
        return _strip_markdown_image_assets(f"{base}{separator}{appendix}\n"), None

    if not appendix:
        return _strip_markdown_image_assets_with_source_offsets(markdown)

    base = markdown.rstrip()
    if not base:
        return _strip_markdown_image_assets(f"{appendix}\n"), None

    from src.lib.pipeline.pdfx_parser import _markdown_lines_with_byte_starts

    stripped_base, base_offsets = _strip_markdown_image_assets_with_source_offsets(base)
    stripped_appendix = _strip_markdown_image_assets(f"\n\n---\n\n{appendix}\n")
    element_markdown = f"{stripped_base}{stripped_appendix}"
    total_lines = len(_markdown_lines_with_byte_starts(element_markdown)[0])
    # If stripped_base ends with a bare CR (e.g. "Page 1\r![](x)"), joining the
    # leading "\n" of stripped_appendix fuses into one CRLF; base_offsets[-1] is
    # already the trailing None slot for that line, so only the remaining lines
    # need padding.
    line_offsets = base_offsets + [None] * (total_lines - len(base_offsets))
    return element_markdown, line_offsets


def _validation_issue_message(issue: object) -> str:
    rule_id = getattr(issue, "rule_id", None)
    message = getattr(issue, "message", None)
    line = getattr(issue, "line", None)
    parts = []
    if rule_id:
        parts.append(str(rule_id))
    if line:
        parts.append(f"line {line}")
    if message:
        parts.append(str(message))
    return ": ".join(parts) if parts else str(issue)


def _require_ingestable_provenance(raw: Mapping[str, Any]) -> dict[str, Any]:
    provenance = sanitize_document_source_provenance(raw)
    if not provenance:
        raise DocumentSourceIngestionError(
            "Provider Markdown ingestion requires source provenance"
        )
    access_scope = str(provenance.get("access_scope") or "").strip().lower()
    if not access_scope:
        raise DocumentSourceIngestionError(
            "Provider Markdown ingestion requires source access scope"
        )
    if access_scope not in {"global", "any_group", "restricted"}:
        raise DocumentSourceIngestionError(
            "Provider Markdown ingestion requires source access scope to be "
            "global, any_group or restricted"
        )
    provenance["access_scope"] = access_scope
    if access_scope == "restricted":
        group_ids = provenance.get("access_group_ids") or []
        if not group_ids:
            raise DocumentSourceIngestionError(
                "Restricted provider Markdown ingestion requires source access group IDs"
            )
    return provenance


async def _save_source_markdown(
    *,
    markdown: str,
    file_id: UUID,
    user_id: str,
) -> str:
    """Save one file's provider Markdown under its file id (a paper may hold several)."""
    from src.config import get_pdf_storage_path

    pdf_storage = get_pdf_storage_path()
    output_dir = ensure_writable_directory(Path(pdf_storage) / user_id / "source_markdown")
    file_path = output_dir / f"{file_id}.md"
    await asyncio.get_event_loop().run_in_executor(
        None,
        lambda: file_path.write_text(markdown, encoding="utf-8"),
    )
    return str(file_path.relative_to(pdf_storage))


async def _save_processed_json(
    *,
    elements: list[dict[str, Any]],
    file_id: UUID,
    user_id: str,
) -> str:
    """Save one file's processed elements under its file id (a paper may hold several)."""
    from src.config import get_pdf_storage_path

    pdf_storage = get_pdf_storage_path()
    output_dir = ensure_writable_directory(Path(pdf_storage) / user_id / "processed_json")
    file_path = output_dir / f"{file_id}.json"
    await asyncio.get_event_loop().run_in_executor(
        None,
        lambda: file_path.write_text(json.dumps(elements, indent=2), encoding="utf-8"),
    )
    return str(file_path.relative_to(pdf_storage))


async def _persist_ingestion_metadata(
    *,
    document_id: str,
    file_id: UUID,
    user_id: str,
    owner_user_id: int,
    source_provenance: Mapping[str, Any],
    source_markdown_path: str,
    processed_json_path: str,
    filename: str | None,
) -> None:
    from src.models.sql.pdf_document import PDFDocumentFile

    from src.models.sql.database import SessionLocal
    from src.models.sql.pdf_document import PDFDocument
    from src.models.sql.user import User

    session = SessionLocal()
    try:
        document = _query_owned_document(
            session,
            PDFDocument,
            User,
            document_id=document_id,
            user_id=user_id,
            owner_user_id=owner_user_id,
        )
        if not document:
            raise DocumentSourceIngestionError(
                "Document row not found or user mismatch for provider ingestion"
            )

        file_row = session.get(PDFDocumentFile, file_id)
        if file_row is None or file_row.document_id != document.id:
            raise DocumentSourceIngestionError(
                "File row not found for provider ingestion"
            )

        if filename:
            document.filename = filename
            if file_row.role == "main":
                file_row.display_name = filename
        document.source_provider = source_provenance.get("provider")
        document.source_provider_reference_id = source_provenance.get("reference_id")
        document.source_provider_reference_curie = source_provenance.get("reference_curie")
        document.source_external_ids = source_provenance.get("external_ids")
        file_row.processed_json_path = processed_json_path
        file_row.source_markdown_path = source_markdown_path
        file_row.source_provider_source_file_id = source_provenance.get("source_file_id")
        file_row.source_provider_pdf_artifact_id = source_provenance.get("pdf_artifact_id")
        file_row.source_provider_converted_artifact_id = source_provenance.get(
            "converted_artifact_id"
        )
        file_row.source_converted_artifact_sha256 = source_provenance["converted_artifact_sha256"]
        file_row.source_md5 = source_provenance.get("source_md5")
        file_row.source_file_class = source_provenance.get("file_class")
        file_row.source_file_extension = source_provenance.get("file_extension")
        file_row.source_artifact_status = source_provenance.get("artifact_status")
        file_row.source_import_status = "processing"
        file_row.source_imported_at = datetime.now(timezone.utc)
        file_row.source_access_scope = source_provenance.get("access_scope")
        file_row.source_access_group_ids = source_provenance.get("access_group_ids")
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


async def _store_hierarchy_metadata(
    document_id: str,
    file_id: UUID,
    user_id: str,
    owner_user_id: int,
    hierarchy_metadata: Any,
) -> None:
    await asyncio.to_thread(
        _store_hierarchy_metadata_sync, document_id, file_id, user_id, owner_user_id,
        hierarchy_metadata,
    )


def _store_hierarchy_metadata_sync(
    document_id: str,
    file_id: UUID,
    user_id: str,
    owner_user_id: int,
    hierarchy_metadata: Any,
) -> None:
    from src.models.sql.database import SessionLocal
    from src.models.sql.pdf_document import PDFDocument, PDFDocumentFile
    from src.models.sql.user import User

    session = SessionLocal()
    try:
        document = _query_owned_document(
            session,
            PDFDocument,
            User,
            document_id=document_id,
            user_id=user_id,
            owner_user_id=owner_user_id,
        )
        if document:
            file_row = session.get(PDFDocumentFile, file_id)
            if file_row is None or file_row.document_id != document.id:
                raise DocumentSourceIngestionError("File row not found for hierarchy metadata")
            file_row.hierarchy_metadata = hierarchy_metadata.model_dump()
            session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


async def _sync_sql_document_status(
    document_id: str,
    *,
    user_id: str,
    owner_user_id: int,
    status: str,
    error_message: str | None = None,
) -> None:
    await asyncio.to_thread(
        _update_sql_document_status, document_id, user_id=user_id,
        owner_user_id=owner_user_id, status=status, error_message=error_message,
    )


def _update_sql_document_status(
    document_id: str,
    *,
    user_id: str,
    owner_user_id: int,
    status: str,
    error_message: str | None = None,
) -> None:
    from src.models.sql.database import SessionLocal
    from src.models.sql.pdf_document import PDFDocument
    from src.models.sql.user import User

    now = datetime.now(timezone.utc)
    session = SessionLocal()
    try:
        document = _query_owned_document(
            session,
            PDFDocument,
            User,
            document_id=document_id,
            user_id=user_id,
            owner_user_id=owner_user_id,
        )
        if not document:
            return

        document.status = status
        if status == "processing":
            if document.processing_started_at is None:
                document.processing_started_at = now
            document.processing_completed_at = None
            document.error_message = None
        elif status == "completed":
            if document.processing_started_at is None:
                document.processing_started_at = now
            document.processing_completed_at = now
            document.error_message = None
        elif status == "failed":
            if document.processing_started_at is None:
                document.processing_started_at = now
            document.processing_completed_at = now
            document.error_message = (
                error_message or "Provider Markdown ingestion failed"
            )[:get_pdf_document_error_message_max_chars()]
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


async def _require_owned_document(
    document_id: str,
    user_id: str,
    owner_user_id: int,
) -> None:
    await asyncio.to_thread(
        _require_owned_document_sync, document_id, user_id, owner_user_id,
    )


def _require_owned_document_sync(
    document_id: str,
    user_id: str,
    owner_user_id: int,
) -> None:
    from src.models.sql.database import SessionLocal
    from src.models.sql.pdf_document import PDFDocument
    from src.models.sql.user import User

    session = SessionLocal()
    try:
        document = _query_owned_document(
            session,
            PDFDocument,
            User,
            document_id=document_id,
            user_id=user_id,
            owner_user_id=owner_user_id,
        )
        if not document:
            raise DocumentSourceIngestionError(
                "Document row not found or user mismatch for provider ingestion"
            )
    finally:
        session.close()


def _query_owned_document(
    session: Any,
    document_model: Any,
    user_model: Any,
    *,
    document_id: str,
    user_id: str,
    owner_user_id: int,
) -> Any:
    return (
        session.query(document_model)
        .join(user_model, document_model.user_id == user_model.id)
        .filter(
            document_model.id == UUID(document_id),
            document_model.user_id == owner_user_id,
            user_model.auth_sub == user_id,
            user_model.is_active.is_(True),
        )
        .first()
    )


def _require_non_empty(field_name: str, value: str) -> str:
    value = (value or "").strip()
    if not value:
        raise DocumentSourceIngestionError(f"{field_name} is required")
    return value


def _require_non_empty_preserving_text(field_name: str, value: str) -> str:
    raw_value = value or ""
    if not raw_value.strip():
        raise DocumentSourceIngestionError(f"{field_name} is required")
    return raw_value


def _require_positive_int(field_name: str, value: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise DocumentSourceIngestionError(f"{field_name} is required") from exc
    if parsed <= 0:
        raise DocumentSourceIngestionError(f"{field_name} is required")
    return parsed


def _safe_error_message(exc: Exception) -> str:
    if isinstance(exc, DocumentSourceMarkdownValidationError):
        return str(exc)
    if isinstance(exc, DocumentSourceIngestionError):
        return str(exc)
    return "Provider Markdown ingestion failed"
