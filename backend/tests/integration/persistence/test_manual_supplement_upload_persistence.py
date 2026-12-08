"""Real PostgreSQL persistence tests for manual supplement uploads."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import openpyxl
import pytest
from alembic import command
from alembic.config import Config
from fastapi import BackgroundTasks, UploadFile
from pypdf import PdfWriter
from sqlalchemy import delete, select

from src.lib.document_files import supplement_upload as upload_mod
from src.lib.document_files.file_removal import remove_paper_file
from src.lib.document_files.paper_lock import paper_operation_lock
from src.lib.document_files.readable import readable_files_in_session
from src.lib.document_sources.access import DocumentSourceRequestContext
from src.lib.document_sources.file_assessment import FileCheckLimits
from src.lib.document_sources.models import ProviderBearerKind
from src.lib.pdf_viewer.display_blocks import file_display_blocks
from src.lib.pdf_viewer.files import viewer_file_refs
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import (
    DISPLAY_MODE_LOCAL_PDF,
    DISPLAY_MODE_TEXT,
    DOCUMENT_KIND_LIBRARY,
    FILE_ROLE_MAIN,
    FILE_ROLE_SUPPLEMENT,
    FILE_STATUS_FAILED,
    FILE_STATUS_READY,
    PDFDocument,
    PDFDocumentFile,
)
from src.models.sql.pdf_processing_job import PdfJobStatus, PdfProcessingJob
from tests.pdf_document_test_support import ensure_test_pdf_owner

BACKEND_ROOT = Path(__file__).resolve().parents[3]
PREFIX = "manual_supp_persist_"


def _fake_limits() -> FileCheckLimits:
    return FileCheckLimits(
        max_bytes=1_000_000,
        few_characters_below=10,
        row_token_limit=8000,
        count_tokens=lambda text: len(text.split()),
        token_encoding="test",
    )


def _xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Assays"
    ws.append(["Sample", "Measurement", "Unit"])
    ws.append(["S1", "12.5", "uM"])
    ws.append(["S2", "18.0", "uM"])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _docx_bytes() -> bytes:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        "<w:p><w:pPr><w:pStyle w:val=\"Heading1\"/></w:pPr><w:r><w:t>Supplement Methods</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Detailed protocol steps for supplemental experiments.</w:t></w:r></w:p>"
        "</w:body>"
        "</w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


def _pdf_bytes(pages: int = 2) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.fixture(scope="module", autouse=True)
def _migrate_db() -> None:
    alembic_cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    command.upgrade(alembic_cfg, "head")


@pytest.fixture
def _cleanup_docs():
    created_doc_ids: list[UUID] = []
    yield created_doc_ids
    with SessionLocal() as session, session.begin():
        for doc_id in created_doc_ids:
            session.execute(delete(PdfProcessingJob).where(PdfProcessingJob.document_id == doc_id))
            session.execute(delete(PDFDocument).where(PDFDocument.id == doc_id))


def _create_completed_paper(
    *,
    owner_user_id: int,
    owner_sub: str,
    storage_root: Path,
    source_provider: str | None = None,
    reference_curie: str | None = None,
) -> UUID:
    doc_id = uuid4()
    main_file_id = uuid4()
    rel_pdf = f"{owner_sub}/{doc_id}/paper.pdf"
    pdf_path = storage_root / rel_pdf
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_bytes = _pdf_bytes(1)
    pdf_path.write_bytes(pdf_bytes)
    now = datetime.now(timezone.utc)

    with SessionLocal() as session, session.begin():
        doc = PDFDocument(
            id=doc_id,
            filename="paper.pdf",
            status="completed",
            processing_completed_at=now,
            document_kind=DOCUMENT_KIND_LIBRARY,
            next_chunk_index=5,
            user_id=owner_user_id,
            source_provider=source_provider,
            source_provider_reference_curie=reference_curie,
        )
        doc.files.append(
            PDFDocumentFile(
                id=main_file_id,
                role=FILE_ROLE_MAIN,
                display_name="paper.pdf",
                status=FILE_STATUS_READY,
                tab_order=0,
                display_mode=DISPLAY_MODE_LOCAL_PDF,
                file_path=rel_pdf,
                file_hash=hashlib.sha256(f"{owner_user_id}:{doc_id}".encode()).hexdigest(),
                file_size=len(pdf_bytes),
                page_count=1,
                chunk_index_start=0,
                chunk_index_end=4,
                chunk_count=5,
                text_bytes=512,
            )
        )
        session.add(doc)
    return doc_id


@pytest.mark.asyncio
async def test_manual_supplement_upload_persists_canonical_files_and_deletes_cleanly(
    monkeypatch, tmp_path, _cleanup_docs
) -> None:
    owner_sub = f"{PREFIX}{uuid4().hex[:8]}"
    with SessionLocal() as session, session.begin():
        owner_id = ensure_test_pdf_owner(session, auth_sub=owner_sub)

    doc_id = _create_completed_paper(
        owner_user_id=owner_id,
        owner_sub=owner_sub,
        storage_root=tmp_path,
    )
    _cleanup_docs.append(doc_id)

    stored_chunks_by_range: list[tuple[int, int, list[Any]]] = []
    deleted_ranges: list[tuple[int, int]] = []
    piece_count_updates: list[int] = []

    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: tmp_path)
    monkeypatch.setattr(upload_mod, "get_pdf_storage_path", lambda: tmp_path)
    monkeypatch.setattr(upload_mod, "current_file_check_limits", _fake_limits)
    monkeypatch.setattr(
        "src.lib.pipeline.store.store_added_file_pieces",
        _make_fake_store_pieces(stored_chunks_by_range),
    )
    monkeypatch.setattr(
        "src.lib.pipeline.store.update_document_piece_count",
        _make_fake_update_piece_count(piece_count_updates),
    )
    monkeypatch.setattr(
        "src.lib.weaviate_client.chunks.delete_chunk_range",
        lambda _doc, _sub, *, start, end, **_kw: deleted_ranges.append((start, end)),
    )

    ctx = DocumentSourceRequestContext((), ("ORG_A",), ProviderBearerKind.CURATOR, "curator-jwt")

    # 1. Upload .xlsx synchronously -> persisted canonical PDFDocumentFile + display blocks.
    xlsx_upload = UploadFile(filename="Table_S1.xlsx", file=io.BytesIO(_xlsx_bytes()))
    xlsx_result = await upload_mod.upload_manual_supplement(
        document_id=doc_id,
        owner_user_id=owner_id,
        owner_subject=owner_sub,
        file=xlsx_upload,
        save_to_provider=False,
        group_id=None,
        context=ctx,
        background_tasks=BackgroundTasks(),
        weaviate_client_factory=lambda: object(),
    )
    assert xlsx_result.status == "ready"
    assert xlsx_result.file is not None
    xlsx_file_id = xlsx_result.file.file_id

    # Seed a stale FAILED supplement row to verify leftover cleanup clears it before the next add.
    stale_failed_id = uuid4()
    with SessionLocal() as session, session.begin():
        session.add(
            PDFDocumentFile(
                id=stale_failed_id,
                document_id=doc_id,
                role=FILE_ROLE_SUPPLEMENT,
                display_name="Crashed_S0.csv",
                status=FILE_STATUS_FAILED,
                tab_order=99,
                display_mode=DISPLAY_MODE_TEXT,
                file_path=f"{owner_sub}/source_markdown/{stale_failed_id}.md",
                file_hash=hashlib.sha256(f"{owner_id}:{stale_failed_id}".encode()).hexdigest(),
                file_size=12,
                source_file_class="local_upload",
                source_file_extension="csv",
            )
        )

    # 2. Upload .docx synchronously -> clears stale failed leftover & commits canonical file + job.
    docx_upload = UploadFile(filename="Methods_S1.docx", file=io.BytesIO(_docx_bytes()))
    docx_result = await upload_mod.upload_manual_supplement(
        document_id=doc_id,
        owner_user_id=owner_id,
        owner_subject=owner_sub,
        file=docx_upload,
        save_to_provider=False,
        group_id=None,
        context=ctx,
        background_tasks=BackgroundTasks(),
        weaviate_client_factory=lambda: object(),
    )
    assert docx_result.status == "ready"
    assert docx_result.file is not None
    docx_file_id = docx_result.file.file_id

    # Verify PostgreSQL rows, durable supplement_add jobs, viewer refs, display blocks, and readable files.
    with SessionLocal() as session:
        assert session.get(PDFDocumentFile, stale_failed_id) is None
        jobs = session.scalars(
            select(PdfProcessingJob).where(PdfProcessingJob.document_id == doc_id)
        ).all()
        assert len(jobs) == 2
        assert all(job.status == PdfJobStatus.COMPLETED.value for job in jobs)

        paper = session.get(PDFDocument, doc_id)
        assert paper is not None
        assert paper.status == "completed"
        assert len(paper.files) == 3

        by_id = {row.id: row for row in paper.files}
        xlsx_row = by_id[xlsx_file_id]
        docx_row = by_id[docx_file_id]

        assert xlsx_row.role == FILE_ROLE_SUPPLEMENT
        assert xlsx_row.status == FILE_STATUS_READY
        assert xlsx_row.display_mode == DISPLAY_MODE_TEXT
        assert xlsx_row.page_count is None
        assert xlsx_row.source_file_class == "local_upload"
        assert xlsx_row.source_file_extension == "xlsx"
        assert xlsx_row.source_import_status is None
        assert xlsx_row.chunk_index_start == 5
        assert xlsx_row.chunk_count is not None and xlsx_row.chunk_count >= 1

        assert docx_row.role == FILE_ROLE_SUPPLEMENT
        assert docx_row.status == FILE_STATUS_READY
        assert docx_row.display_mode == DISPLAY_MODE_TEXT
        assert docx_row.page_count is None
        assert docx_row.source_file_extension == "docx"
        assert docx_row.chunk_index_start == xlsx_row.chunk_index_end + 1
        assert paper.next_chunk_index == docx_row.chunk_index_end + 1

        refs = viewer_file_refs(paper)
        assert [ref.display_name for ref in refs] == ["paper.pdf", "Table_S1.xlsx", "Methods_S1.docx"]
        assert refs[1].text_url is not None and refs[1].download_url is not None

        assert xlsx_row.processed_json_path is not None
        xlsx_elements = json.loads((tmp_path / xlsx_row.processed_json_path).read_text(encoding="utf-8"))
        blocks = file_display_blocks(xlsx_elements, xlsx_row.hierarchy_metadata)
        assert any(block.kind == "table" for block in blocks)

        readable = readable_files_in_session(session, str(doc_id), owner_sub)
        readable_by_id = {UUID(f.file_id): f for f in readable.files}
        assert readable_by_id[xlsx_file_id].kind == "Excel"
        assert readable_by_id[xlsx_file_id].pages_trusted is False
        assert readable_by_id[docx_file_id].kind == "Word"
        assert readable_by_id[docx_file_id].pages_trusted is False

    # 3. Upload a local PDF -> dispatches background PDFX job -> persists with real pages!
    bg = BackgroundTasks()
    pdf_upload = UploadFile(filename="Figure_S1.pdf", file=io.BytesIO(_pdf_bytes(2)))
    pdf_result = await upload_mod.upload_manual_supplement(
        document_id=doc_id,
        owner_user_id=owner_id,
        owner_subject=owner_sub,
        file=pdf_upload,
        save_to_provider=False,
        group_id=None,
        context=ctx,
        background_tasks=bg,
        weaviate_client_factory=lambda: object(),
    )
    assert pdf_result.status == "processing"
    assert pdf_result.job is not None
    assert len(bg.tasks) == 1

    # Extract the queued LocalPdfSupplementJobRequest and execute it via the real
    # _parse_supplement_pdf -> PDFXParser.parse_pdf_document path using an exact-signature stub.
    job_request = next(
        arg for arg in bg.tasks[0].args if isinstance(arg, upload_mod.LocalPdfSupplementJobRequest)
    )
    pdfx_calls: list[dict[str, Any]] = []

    async def _exact_signature_parse_pdf_document(
        self: Any,
        file_path: Path,
        document_id: str,
        user_id: str,
        extraction_strategy: str | None = None,
        enable_table_extraction: bool | None = None,
        progress_callback: Any = None,
        process_id_callback: Any = None,
        cancel_requested_callback: Any = None,
        observability_callback: Any = None,
        *,
        save_artifacts: bool = True,
    ) -> dict[str, Any]:
        del self, extraction_strategy, enable_table_extraction
        del progress_callback, process_id_callback, cancel_requested_callback, observability_callback
        pdfx_calls.append(
            {
                "file_path": file_path,
                "document_id": document_id,
                "user_id": user_id,
                "save_artifacts": save_artifacts,
            }
        )
        return {
            "elements": [
                {
                    "type": "Title",
                    "text": "Supplemental Figure S1",
                    "metadata": {"page_number": 1, "hierarchy_level": 1, "section_path": ["Supplemental Figure S1"]},
                },
                {
                    "type": "NarrativeText",
                    "text": "Quantification of mutant wing phenotypes across temperatures.",
                    "metadata": {"page_number": 2, "section_path": ["Supplemental Figure S1"]},
                },
            ],
            "pdfx_json_path": None,
            "processed_json_path": None,
            "page_provenance": None,
        }

    monkeypatch.setenv("PDF_EXTRACTION_SERVICE_URL", "http://pdfx.test")
    monkeypatch.setattr(
        upload_mod.PDFXParser,
        "parse_pdf_document",
        _exact_signature_parse_pdf_document,
    )

    await upload_mod.run_local_pdf_supplement_job(
        job_request,
        weaviate_client_factory=lambda: object(),
    )
    assert len(pdfx_calls) == 1
    assert pdfx_calls[0]["save_artifacts"] is False

    with SessionLocal() as session:
        pdf_row = session.get(PDFDocumentFile, job_request.file_id)
        assert pdf_row is not None
        assert pdf_row.status == FILE_STATUS_READY
        assert pdf_row.display_mode == DISPLAY_MODE_LOCAL_PDF
        assert pdf_row.page_count == 2
        assert pdf_row.source_markdown_path is None
        assert (tmp_path / pdf_row.file_path).is_file()

        job_row = session.scalar(
            select(PdfProcessingJob).where(PdfProcessingJob.id == job_request.job_id)
        )
        assert job_row is not None
        assert job_row.status == PdfJobStatus.COMPLETED.value

        readable_after_pdf = readable_files_in_session(session, str(doc_id), owner_sub)
        pdf_readable = next(f for f in readable_after_pdf.files if UUID(f.file_id) == job_request.file_id)
        assert pdf_readable.kind == "PDF"
        assert pdf_readable.pages_trusted is True

    # 4. Delete the uploaded .xlsx supplement cleanly via canonical remove_paper_file.
    async with paper_operation_lock(doc_id) as lock_conn:
        removed = await remove_paper_file(
            doc_id,
            owner_id,
            xlsx_file_id,
            weaviate_client=object(),
            lock_connection=lock_conn,
        )
    assert removed.cleanup_finished is True
    assert deleted_ranges
    with SessionLocal() as session:
        assert session.get(PDFDocumentFile, xlsx_file_id) is None
        paper_after = session.get(PDFDocument, doc_id)
        assert paper_after is not None and paper_after.status == "completed"
        assert len(paper_after.files) == 3  # main + docx + pdf

    # 5. Verify _start_manual_supplement_job rechecks paper_text_limit under the paper lock.
    monkeypatch.setenv("DOCUMENT_PAPER_MAX_TEXT_BYTES", "600")
    with pytest.raises(upload_mod.ManualSupplementUploadError) as limit_exc:
        upload_mod._start_manual_supplement_job(
            document_id=doc_id,
            owner_user_id=owner_id,
            filename="TooBig.csv",
            upload_mode="provider_raw_local_markdown",
            additional_text_bytes=500,
        )
    assert limit_exc.value.status_code == 422
    assert limit_exc.value.code == "paper_text_limit"


@pytest.mark.asyncio
async def test_manual_xlsx_upload_partly_rescues_workbook_and_persists_sheet_summary(
    monkeypatch, tmp_path, _cleanup_docs,
) -> None:
    from src.lib.pdf_viewer.files import viewer_file_refs

    owner_sub = f"{PREFIX}{uuid4().hex[:8]}"
    with SessionLocal() as session, session.begin():
        owner_id = ensure_test_pdf_owner(session, auth_sub=owner_sub)

    storage_root = tmp_path / "pdf_storage"
    doc_id = _create_completed_paper(
        owner_user_id=owner_id,
        owner_sub=owner_sub,
        storage_root=storage_root,
    )
    _cleanup_docs.append(doc_id)

    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: storage_root)
    monkeypatch.setattr(upload_mod, "get_pdf_storage_path", lambda: storage_root)
    monkeypatch.setenv("DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES", "280")
    monkeypatch.setenv("DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES", "5000")
    monkeypatch.setenv("DOCUMENT_PAPER_MAX_TEXT_BYTES", "5000")

    stored_pieces: list[tuple[int, int, list[Any]]] = []
    updated_piece_counts: list[int] = []
    monkeypatch.setattr("src.lib.pipeline.store.store_added_file_pieces", _make_fake_store_pieces(stored_pieces))
    monkeypatch.setattr("src.lib.pipeline.store.update_document_piece_count", _make_fake_update_piece_count(updated_piece_counts))
    monkeypatch.setattr("src.lib.document_cache.invalidate_cache", lambda *_: None)
    monkeypatch.setattr("src.lib.weaviate_client.connection.get_connection", lambda **_kw: object())

    big_blob = "X" * 120
    wb = openpyxl.Workbook()
    ws_summary = wb.active
    ws_summary.title = "Summary"
    ws_summary.append(["Gene", "Phenotype"])
    ws_summary.append(["daf-2", "long-lived"])
    ws_dump = wb.create_sheet("Raw_Dump")
    ws_dump.append(["Gene", "Blob"])
    for idx in range(6):
        ws_dump.append([f"g{idx}", big_blob])
    ws_legend = wb.create_sheet("Legend")
    ws_legend.append(["Code", "Meaning"])
    ws_legend.append(["wt", "wild type"])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()

    ctx = DocumentSourceRequestContext((), ("ORG_A",), ProviderBearerKind.CURATOR, "curator-jwt")
    response = await upload_mod.upload_manual_supplement(
        document_id=doc_id,
        owner_user_id=owner_id,
        owner_subject=owner_sub,
        file=UploadFile(filename="Table_S2.xlsx", file=io.BytesIO(buf.getvalue())),
        save_to_provider=False,
        group_id=None,
        context=ctx,
        background_tasks=BackgroundTasks(),
        weaviate_client_factory=lambda: object(),
    )
    assert response.status == "ready"
    assert response.file is not None
    assert response.file.sheet_summary is not None
    assert response.file.sheet_summary.total_sheets == 3
    assert response.file.sheet_summary.kept_sheets == 2
    assert len(response.file.sheet_summary.omitted_sheets) == 1
    assert response.file.sheet_summary.omitted_sheets[0].index == 2
    assert response.file.sheet_summary.omitted_sheets[0].name == "Raw_Dump"
    assert response.file.sheet_summary.omitted_sheets[0].reason == "too_large"

    with SessionLocal() as session:
        paper = session.get(PDFDocument, doc_id)
        assert paper is not None
        file_row = session.get(PDFDocumentFile, response.file.file_id)
        assert file_row is not None
        assert file_row.sheet_summary is not None
        assert file_row.sheet_summary["kept_sheets"] == 2
        stored_md = (storage_root / file_row.source_markdown_path).read_text(encoding="utf-8")
        assert "## Summary" in stored_md
        assert "## Legend" in stored_md
        assert "## Raw_Dump" not in stored_md
        refs = viewer_file_refs(paper)
        uploaded_ref = next(ref for ref in refs if ref.file_id == file_row.id)
        assert uploaded_ref.sheet_summary is not None
        assert uploaded_ref.sheet_summary.omitted_sheets[0].name == "Raw_Dump"


def _make_fake_store_pieces(sink: list[tuple[int, int, list[Any]]]):
    async def _store(chunks: list[Any], _doc_id: str, _client: Any, _user: str, *, chunk_range: tuple[int, int]):
        sink.append((chunk_range[0], chunk_range[1], list(chunks)))

    return _store


def _make_fake_update_piece_count(sink: list[int]):
    async def _update(_doc_id: str, count: int, _client: Any, _user: str, **_kw: Any):
        sink.append(count)

    return _update
