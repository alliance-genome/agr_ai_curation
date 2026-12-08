"""Prepare an isolated frozen paper using the normal document ingestion path.

This is an internal preparation operation, not a job admission API. The caller
must authorize the curator and durably record the fresh document ID before
calling it, fence its lease, and account for preparation separately from target
invocations. An uncertain/failed preparation must not be automatically replayed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select

from pydantic import Field

from src.config import get_pdf_storage_path
from src.lib.benchmarks.document_inputs import (
    BUNDLE_MEDIA_TYPE, BenchmarkDocumentError, BundleFileMetadata,
    FrozenBundleFile, decode_frozen_document, parse_frozen_bundle,
)
from src.lib.benchmarks.execution_context import BenchmarkCuratorContext
from src.lib.benchmarks.models import FrozenStrictModel
from src.lib.benchmarks.observability import sanitized_benchmark_error
from src.lib.document_files.service import element_text_bytes, mark_file_failed, mark_file_ready
from src.lib.document_sources.file_assessment import FileCheckLimits, FileProfile, assess_converted_file
from src.lib.document_sources.file_listing import current_file_check_limits
from src.lib.document_sources.file_reasons import FileReason
from src.lib.observability import runtime
from src.lib.openai_agents.config import get_document_max_files_per_paper, get_document_paper_max_text_bytes
from src.lib.document_sources.ingestion import (
    _sync_sql_document_status,
    finalize_new_paper,
    index_owned_document_elements,
    model_sections,
    prepare_file_pieces,
    store_file_pieces,
    structural_sections,
)
from src.lib.storage_permissions import ensure_writable_directory
from src.lib.weaviate_client.documents import create_document
from src.models.document import DocumentMetadata, PDFDocument as VectorDocument
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import (
    DISPLAY_MODE_TEXT,
    DOCUMENT_KIND_BENCHMARK_FROZEN,
    FILE_ROLE_MAIN,
    FILE_STATUS_PENDING,
    FILE_STATUS_READY,
    PDFDocument,
    PDFDocumentFile,
)
from src.models.sql.user import User
from src.models.strategy import ChunkingStrategy
from src.lib.pipeline.text_cleanup import run_text_cleanup
from src.lib.pipeline.text_preparation import TEXT_PREPARATION_VERSION


logger = logging.getLogger(__name__)


class PreparedBenchmarkFile(BundleFileMetadata):
    document_file_id: UUID
    source_path: str
    processed_json_path: str
    processed_json_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    chunk_index_start: int = Field(ge=0)
    chunk_index_end: int = Field(ge=0)


class PreparedBenchmarkDocument(FrozenStrictModel):
    document_id: UUID
    snapshot_digest: str
    source_path: str
    processed_json_path: str
    processed_json_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    chunk_count: int = Field(gt=0)
    # How the text was cleaned and cut (``TEXT_PREPARATION_VERSION``). Every new
    # preparation writes it; receipts saved before 0.12.0 never recorded one.
    text_preparation_version: str | None = None
    snapshot_bytes: int | None = Field(default=None, gt=0, exclude_if=lambda size: size is None)
    files: tuple[PreparedBenchmarkFile, ...] = Field(default=(), exclude_if=lambda files: not files)


def _write_artifacts(
    root: Path, document_id: UUID, content: bytes, elements: list[dict[str, Any]],
    file_id: UUID | None = None,
) -> tuple[str, str, str]:
    # Paths contain only a fixed namespace and server-generated UUID, never a
    # source filename, provider username, or subject from document contents.
    directory = root / "benchmark_documents" / str(document_id)
    if file_id is not None:
        directory = directory / str(file_id)
    directory = ensure_writable_directory(directory)
    source = directory / "source"
    processed = directory / "elements.json"
    with source.open("xb") as stream:
        stream.write(content)
    encoded = json.dumps(elements, ensure_ascii=False).encode("utf-8")
    with processed.open("xb") as stream:
        stream.write(encoded)
    return (
        str(source.relative_to(root)), str(processed.relative_to(root)),
        f"sha256:{hashlib.sha256(encoded).hexdigest()}",
    )


def verify_prepared_document(
    receipt: PreparedBenchmarkDocument, curator: BenchmarkCuratorContext,
) -> None:
    """Reject missing, replaced or changed prepared artifacts; never repair them.

    This verifies SQL ownership/status and file integrity. Vector-library
    mutation isolation is a separate boundary, not established by file hashes.
    """
    prefix = Path("benchmark_documents") / str(receipt.document_id)
    root = Path(get_pdf_storage_path()).resolve(strict=True)
    if receipt.source_path != str(prefix / "source"):
        raise ValueError("Prepared document artifact paths do not match its identity")
    with SessionLocal() as session:
        user = session.get(User, curator.db_user_id)
        document = session.get(PDFDocument, receipt.document_id)
        if (
            user is None or user.is_active is not True or user.auth_sub != curator.subject
            or document is None or document.user_id != curator.db_user_id
            or document.status != "completed"
            or document.document_kind != DOCUMENT_KIND_BENCHMARK_FROZEN
        ):
            raise PermissionError("Prepared document is unavailable for its curator")
        rows = session.scalars(select(PDFDocumentFile).where(
            PDFDocumentFile.document_id == receipt.document_id,
        ).order_by(PDFDocumentFile.tab_order)).all()

    if receipt.files:
        _verify_bundle(root, prefix, receipt, rows)
    else:
        if (len(rows) != 1 or rows[0].role != FILE_ROLE_MAIN
                or rows[0].file_path != receipt.source_path
                or receipt.processed_json_path != str(prefix / "elements.json")
                or rows[0].processed_json_path != receipt.processed_json_path):
            raise ValueError("Prepared document artifact paths do not match its identity")
        main = rows[0]
        if (main.status != FILE_STATUS_READY or main.chunk_index_start != 0
                or main.chunk_index_end != receipt.chunk_count - 1 or main.chunk_count != receipt.chunk_count):
            raise ValueError("Prepared main file is not ready with the recorded chunk range")
        _verify_artifact(root / receipt.source_path, receipt.snapshot_digest, rows[0].file_size)
        _verify_artifact(root / receipt.processed_json_path, receipt.processed_json_digest)


def _open_artifact(path: Path):
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Prepared document artifact is not an isolated regular file")
    return path.open("rb")


def _verify_artifact(path: Path, digest: str, size: int | None = None) -> None:
    with _open_artifact(path) as stream:
        actual = f"sha256:{hashlib.file_digest(stream, 'sha256').hexdigest()}"
    if actual != digest or (size is not None and path.stat().st_size != size):
        raise ValueError("Prepared document artifact failed integrity verification")


def _verify_bundle(
    root: Path, prefix: Path, receipt: PreparedBenchmarkDocument, rows: Sequence[PDFDocumentFile],
) -> None:
    if receipt.snapshot_bytes is None:
        raise ValueError("Prepared bundle receipt is missing its snapshot size")
    manifest_path = root / receipt.source_path
    with _open_artifact(manifest_path) as stream:
        # Bound allocation by the recorded size even if the file has been replaced.
        manifest_bytes = stream.read(receipt.snapshot_bytes + 1)
    if (len(manifest_bytes) != receipt.snapshot_bytes
            or "sha256:" + hashlib.sha256(manifest_bytes).hexdigest() != receipt.snapshot_digest):
        raise ValueError("Prepared bundle manifest failed integrity verification")
    manifest = parse_frozen_bundle(manifest_bytes)
    if len(manifest.files) != len(rows) or len(rows) != len(receipt.files):
        raise ValueError("Prepared bundle file count differs from its snapshot")

    next_chunk = 0
    for order, (source, file, row) in enumerate(zip(manifest.files, receipt.files, rows, strict=True)):
        directory = prefix / str(file.document_file_id)
        if (
            any(getattr(file, key) != getattr(source, key) for key in BundleFileMetadata.model_fields)
            or row.id != file.document_file_id or row.tab_order != order or row.role != file.role
            or row.display_name != file.file_name or row.status != FILE_STATUS_READY
            or row.chunk_index_start != file.chunk_index_start or row.chunk_index_end != file.chunk_index_end
            or file.chunk_index_start != next_chunk or file.chunk_index_end < next_chunk
            or row.chunk_count != file.chunk_index_end - next_chunk + 1
            or file.source_path != str(directory / "source") or row.file_path != file.source_path
            or file.processed_json_path != str(directory / "elements.json")
            or row.processed_json_path != file.processed_json_path
            or receipt.text_preparation_version != file.text_preparation_version
        ):
            raise ValueError("Prepared bundle file differs from its frozen receipt")
        _verify_artifact(root / file.source_path, file.checksum, row.file_size)
        _verify_artifact(root / file.processed_json_path, file.processed_json_digest)
        next_chunk = file.chunk_index_end + 1
    main = receipt.files[0]
    if (receipt.chunk_count != next_chunk or receipt.processed_json_path != main.processed_json_path
            or receipt.processed_json_digest != main.processed_json_digest):
        raise ValueError("Prepared bundle summary differs from its files")


@dataclass(frozen=True)
class _FileInput:
    content: bytes
    elements: list[dict[str, Any]]
    page_count: int
    metadata: FrozenBundleFile | None


def _decode_inputs(content: bytes, content_type: str, digest: str) -> list[_FileInput]:
    if digest != "sha256:" + hashlib.sha256(content).hexdigest():
        raise ValueError("Frozen document digest does not match preparation input")
    if content_type != BUNDLE_MEDIA_TYPE:
        return [_file_input(content, decode_frozen_document(content, content_type=content_type), None)]

    bundle = parse_frozen_bundle(content)
    if len(bundle.files) > get_document_max_files_per_paper():
        raise BenchmarkDocumentError(FileReason.PAPER_FILE_LIMIT.value)
    limits = current_file_check_limits()
    text_cap = get_document_paper_max_text_bytes()
    total = 0
    inputs = []
    for index, file in enumerate(bundle.files):
        if file.text_preparation_version != TEXT_PREPARATION_VERSION:
            raise BenchmarkDocumentError("unsupported_text_preparation_version", index)
        try:
            item = _decode_bundle_member(file, limits, index)
        except BenchmarkDocumentError:
            raise
        except ValueError:
            raise BenchmarkDocumentError("invalid_document", index) from None
        total += element_text_bytes(item.elements)
        if total > text_cap:
            raise BenchmarkDocumentError(FileReason.PAPER_TEXT_LIMIT.value, index)
        inputs.append(item)
    return inputs


def _decode_bundle_member(file: FrozenBundleFile, limits: FileCheckLimits, index: int) -> _FileInput:
    raw = file.content.encode()
    elements = None
    top_level_titles = None
    if file.content_type == "application/json":
        elements = decode_frozen_document(raw, content_type=file.content_type)
        parts = []
        top_level_titles = 0
        for element in elements:
            part = element["text"]
            if element.get("type") == "Title":
                level = element.get("metadata", {}).get("heading_level")
                if type(level) is int and 1 <= level <= 6:
                    top_level_titles += int(level == 1)
                    part = "#" * level + " " + part
                elif file.single_title_required:
                    raise BenchmarkDocumentError("missing_heading_level", index)
            parts.append(part)
        text = "\n\n".join(parts).encode()
    elif file.content_type == "application/xml":
        from agr_abc_document_parsers import convert_xml_to_markdown
        text = convert_xml_to_markdown(raw).encode()
    else:
        text = raw
    assessment = assess_converted_file(
        text, FileProfile(file.single_title_required), limits, top_level_title_count=top_level_titles,
    )
    if assessment.refused:
        assert assessment.reason is not None
        raise BenchmarkDocumentError(assessment.reason.value, index)
    if elements is None:
        elements = decode_frozen_document(text, content_type="text/markdown")
    return _file_input(raw, elements, file)


def _file_input(
    content: bytes, elements: list[dict[str, Any]], metadata: FrozenBundleFile | None,
) -> _FileInput:
    pages = [element.get("metadata", {}).get("page_number") for element in elements]
    page_count = max((page for page in pages if type(page) is int and page > 0), default=1)
    return _FileInput(content, elements, page_count, metadata)


async def prepare_frozen_document(
    *,
    document_id: UUID,
    content: bytes,
    content_type: str,
    snapshot_digest: str,
    curator: BenchmarkCuratorContext,
    weaviate_client: Any,
    stage_checkpoint: Callable[[str], Awaitable[None]],
) -> PreparedBenchmarkDocument:
    """Create a new owned runtime copy; never fetch or reuse a source document.

    Hierarchy, figure-location and embedding calls are the existing normal
    preparation pipeline. This function must run under the caller's durable
    preparation accounting, not a comparison-arm routing override.
    """
    inputs = await run_text_cleanup(
        _decode_inputs, content, content_type, snapshot_digest, log_id=str(document_id),
    )
    await asyncio.to_thread(_check_preparation_owner, document_id, curator)
    root = Path(get_pdf_storage_path())
    await stage_checkpoint("artifacts")
    main = inputs[0]
    bundle = main.metadata is not None
    main_id = uuid4() if bundle else None
    source_path, processed_path, processed_digest = await asyncio.to_thread(
        _write_artifacts, root, document_id, main.content, main.elements, main_id,
    )
    snapshot_path = source_path
    if bundle:
        snapshot_path = str(Path(source_path).parents[1] / "source")
        await asyncio.to_thread(_write_manifest, root / snapshot_path, content)
    filename = main.metadata.file_name if main.metadata else f"benchmark-{document_id}"
    checksum = snapshot_digest.removeprefix("sha256:")
    scoped_file_hash = hashlib.sha256(
        f"benchmark:{curator.db_user_id}:{document_id}:{checksum}".encode()
    ).hexdigest()
    file_id = await asyncio.to_thread(
        _insert_document, document_id, curator, filename, source_path,
        scoped_file_hash, len(main.content), processed_path, main_id,
    )

    now = datetime.now(timezone.utc)
    try:
        await stage_checkpoint("vector_document")
        created = await create_document(curator.subject, VectorDocument(
            id=str(document_id), filename=filename, file_size=len(content),
            creation_date=now, last_accessed_date=now,
            metadata=DocumentMetadata(
                # Text inputs need not have physical pagination. Original page
                # provenance remains on each decoded element and normal chunk.
                page_count=main.page_count, checksum=checksum, document_type="benchmark_frozen",
                last_processed_stage="parsing",
            ),
        ))
        if not created.get("success"):
            raise RuntimeError("Frozen runtime document creation failed")
        await _sync_sql_document_status(
            str(document_id), user_id=curator.subject, owner_user_id=curator.db_user_id,
            status="processing",
        )
        chunk_count = await index_owned_document_elements(
            main.elements, document_id=str(document_id), file_id=file_id, user_id=curator.subject,
            owner_user_id=curator.db_user_id, weaviate_client=weaviate_client,
            strategy=ChunkingStrategy.get_research_strategy(),
            sectioning=model_sections(str(document_id)),
            stage_checkpoint=stage_checkpoint,
        )
        files = []
        if main.metadata is not None:
            files.append(_file_receipt(main.metadata, file_id, source_path, processed_path,
                                       processed_digest, 0, chunk_count - 1))
        for order, supplement in enumerate(inputs[1:], start=1):
            # The failure handler can only mark a file after its row commits.
            file_id = None
            await stage_checkpoint("artifacts")
            new_id = uuid4()
            source, processed, digest = await asyncio.to_thread(
                _write_artifacts, root, document_id, supplement.content, supplement.elements, new_id,
            )
            metadata = supplement.metadata
            assert metadata is not None
            await asyncio.to_thread(
                _insert_supplement, document_id, new_id, metadata, order, source, processed,
            )
            file_id = new_id
            start, end = await _index_supplement(
                supplement.elements, metadata, file_id, document_id, curator, weaviate_client, stage_checkpoint,
            )
            files.append(_file_receipt(metadata, file_id, source, processed, digest, start, end))
            chunk_count += end - start + 1
        receipt = PreparedBenchmarkDocument(
            document_id=document_id, snapshot_digest=snapshot_digest,
            source_path=snapshot_path, processed_json_path=processed_path, files=tuple(files),
            snapshot_bytes=len(content) if bundle else None,
            processed_json_digest=processed_digest,
            chunk_count=chunk_count,
            text_preparation_version=TEXT_PREPARATION_VERSION,
        )
        await stage_checkpoint("ready")
        await finalize_new_paper(
            str(document_id), user_id=curator.subject, owner_user_id=curator.db_user_id,
            weaviate_client=weaviate_client,
        )
        return receipt
    except Exception:
        # Keep partial state at the already-recorded document identity for
        # explicit cleanup; never silently repeat paid preparation calls.
        if file_id is not None:
            try:
                await asyncio.to_thread(
                    mark_file_failed, file_id, error_message="Frozen benchmark preparation failed",
                )
            except Exception as exc:
                _report_reconciliation_failure("mark_file_failed", type(exc).__name__)
        try:
            await _sync_sql_document_status(
                str(document_id), user_id=curator.subject, owner_user_id=curator.db_user_id,
                status="failed", error_message="Frozen benchmark preparation failed",
            )
        except Exception as exc:
            _report_reconciliation_failure("sync_sql_document_status", type(exc).__name__)
        raise


def _report_reconciliation_failure(phase: str, error_type: str) -> None:
    try:
        runtime.report_runtime_exception(
            sanitized_benchmark_error(phase, error_type),
            component="benchmark_document_preparation",
            operation="reconcile_failed_preparation",
            tags={"phase": phase},
            include_request=False,
        )
    except Exception:
        logger.warning(
            "Could not report benchmark preparation reconciliation failure for %s", phase,
            extra={"sentry_skip_event": True},
        )


def _write_manifest(path: Path, content: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(content)


def _file_receipt(
    metadata: FrozenBundleFile, file_id: UUID, source_path: str, processed_path: str,
    digest: str, start: int, end: int,
) -> PreparedBenchmarkFile:
    return PreparedBenchmarkFile(
        **metadata.model_dump(exclude={"content"}), document_file_id=file_id,
        source_path=source_path, processed_json_path=processed_path, processed_json_digest=digest,
        chunk_index_start=start, chunk_index_end=end,
    )


async def _index_supplement(
    elements: list[dict[str, Any]], metadata: FrozenBundleFile, file_id: UUID, document_id: UUID,
    curator: BenchmarkCuratorContext, connection: Any, checkpoint: Callable[[str], Awaitable[None]],
) -> tuple[int, int]:
    pieces = await prepare_file_pieces(
        elements, document_id=str(document_id), strategy=ChunkingStrategy.get_research_strategy(),
        sectioning=structural_sections(file_title_is_first_heading=metadata.single_title_required,
                                       fallback_section=metadata.file_name),
        stage_checkpoint=checkpoint,
    )
    start, end = await store_file_pieces(
        pieces, document_id=str(document_id), file_id=file_id, user_id=curator.subject,
        weaviate_client=connection, added_to_finished_paper=True, stage_checkpoint=checkpoint,
    )
    await asyncio.to_thread(mark_file_ready, file_id, text_bytes=pieces.text_bytes)
    return start, end


def _insert_supplement(
    document_id: UUID, file_id: UUID, metadata: FrozenBundleFile, order: int, source: str, processed: str,
) -> None:
    with SessionLocal.begin() as session:
        session.add(PDFDocumentFile(
            id=file_id, document_id=document_id, role=metadata.role, display_name=metadata.file_name,
            status=FILE_STATUS_PENDING, tab_order=order, display_mode=DISPLAY_MODE_TEXT,
            file_path=source, file_hash=metadata.checksum.removeprefix("sha256:"),
            file_size=len(metadata.content.encode()), processed_json_path=processed, source_payload_path=source,
        ))


def _check_preparation_owner(document_id: UUID, curator: BenchmarkCuratorContext) -> None:
    with SessionLocal() as session:
        user = session.get(User, curator.db_user_id)
        if user is None or user.is_active is not True or user.auth_sub != curator.subject:
            raise PermissionError("Frozen document requires its active curator owner")
        if session.get(PDFDocument, document_id) is not None:
            raise ValueError("Prepared document identity already exists; do not replay preparation")


def _insert_document(
    document_id: UUID, curator: BenchmarkCuratorContext, filename: str,
    source_path: str, scoped_file_hash: str, content_size: int, processed_path: str, file_id: UUID | None,
) -> UUID:
    """Create the frozen paper and its one main file, which is always text."""
    with SessionLocal() as session:
        session.add(PDFDocument(
            id=document_id, user_id=curator.db_user_id, filename=filename,
            document_kind=DOCUMENT_KIND_BENCHMARK_FROZEN, next_chunk_index=0, status="pending",
        ))
        session.flush()
        main_file = PDFDocumentFile(
            id=file_id, document_id=document_id, role=FILE_ROLE_MAIN, display_name=filename,
            status=FILE_STATUS_PENDING, tab_order=0, display_mode=DISPLAY_MODE_TEXT,
            file_path=source_path, file_hash=scoped_file_hash, file_size=content_size,
            page_count=None, processed_json_path=processed_path, source_payload_path=source_path,
        )
        session.add(main_file)
        session.commit()
        return main_file.id
