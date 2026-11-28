"""Unit tests for the one-time paper-files fill step and its legacy-pending guard."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PostgresUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from src.lib.document_files import fill_existing, piece_numbers
from src.models.sql.pdf_document import PDFDocument, PDFDocumentFile
from src.models.sql.pdf_processing_job import PdfJobStatus, PdfProcessingJob
from src.models.sql.user import User


@compiles(PostgresUUID, "sqlite")
def _compile_pg_uuid_for_sqlite(_type, _compiler, **_kwargs):
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


TEST_TABLES = [
    User.__table__,
    PDFDocument.__table__,
    PDFDocumentFile.__table__,
    PdfProcessingJob.__table__,
]

ELEMENTS = [
    {"text": "Made-up title", "metadata": {"doc_item_label": "section_header"}},
    {"text": "Sample paragraph.", "metadata": {}},
    {"text": "Page 1 of 1", "metadata": {"doc_item_label": "page_footer"}},
]
EXPECTED_TEXT_BYTES = len("Made-up title".encode()) + len("Sample paragraph.".encode())


class _FakeCollection:
    def __init__(self, stored: dict[str, list[tuple[str, int]]]):
        self.stored = stored
        self.tenants = SimpleNamespace(get=lambda: {tenant: object() for tenant in stored})
        self.tenant: str | None = None

    def with_tenant(self, tenant: str) -> "_FakeCollection":
        scoped = _FakeCollection(self.stored)
        scoped.tenant = tenant
        return scoped

    def iterator(self, *, return_properties: list[str]):
        assert return_properties == ["documentId", "chunkIndex"]
        assert self.tenant is not None
        for document_id, chunk_index in self.stored[self.tenant]:
            yield SimpleNamespace(properties={"documentId": document_id, "chunkIndex": chunk_index})


class _FakeConnection:
    def __init__(self, stored: dict[str, list[tuple[str, int]]]):
        self._stored = stored

    @contextmanager
    def session(self):
        collection = _FakeCollection(self._stored)
        yield SimpleNamespace(collections=SimpleNamespace(get=lambda _name: collection))


@pytest.fixture
def fill_env(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    # Emit table DDL directly without creating PostgreSQL-only standalone indexes
    # and without mutating or cloning shared SQLAlchemy table metadata.
    with engine.begin() as connection:
        for table in TEST_TABLES:
            connection.execute(CreateTable(table))
    SessionFactory = sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )

    now = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    with SessionFactory.begin() as db:
        owner = User(auth_sub="owner-sub-1", is_active=True, created_at=now)
        db.add(owner)
        db.flush()
        owner_id = owner.id

    tenant_key = "tenant_owner_1"
    stored_pieces: dict[str, list[tuple[str, int]]] = {tenant_key: []}

    monkeypatch.setattr(piece_numbers, "tenant_name", lambda _sub: tenant_key)
    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: tmp_path)
    monkeypatch.setattr(
        "src.lib.weaviate_client.connection.get_connection",
        lambda: _FakeConnection(stored_pieces),
    )
    monkeypatch.setattr("src.models.sql.database.SessionLocal", SessionFactory)

    def add_paper(
        *,
        status: str,
        file_status: str,
        pieces: list[int],
        filename: str | None = None,
        title: str | None = None,
        processed: bool = True,
        error_message: str | None = None,
        processing_started_at: datetime | None = None,
        processing_completed_at: datetime | None = None,
        with_job: bool = False,
        job_status: str = PdfJobStatus.FAILED.value,
    ) -> str:
        document_id = uuid4()
        paper_filename = filename or f"made-up-{document_id}.pdf"
        processed_path = None
        if processed:
            processed_path = f"owner/processed_json/{document_id}.json"
            path = tmp_path / processed_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(ELEMENTS), encoding="utf-8")

        with SessionFactory.begin() as db:
            paper = PDFDocument(
                id=document_id,
                user_id=owner_id,
                filename=paper_filename,
                title=title,
                upload_timestamp=now,
                last_accessed=now,
                status=status,
                error_message=error_message,
                processing_started_at=processing_started_at,
                processing_completed_at=processing_completed_at,
                next_chunk_index=None,
            )
            paper.files.append(
                PDFDocumentFile(
                    role="main",
                    display_name=paper_filename,
                    status=file_status,
                    tab_order=0,
                    added_at=now,
                    display_mode="local_pdf",
                    file_path=f"owner/{document_id}/made-up.pdf",
                    file_hash=uuid4().hex + uuid4().hex,
                    file_size=128,
                    page_count=2,
                    processed_json_path=processed_path,
                )
            )
            db.add(paper)
            if with_job:
                db.add(
                    PdfProcessingJob(
                        id=uuid4(),
                        document_id=document_id,
                        user_id=owner_id,
                        filename=paper_filename,
                        status=job_status,
                        progress_percentage=0,
                        cancel_requested=False,
                        created_at=now,
                        updated_at=now,
                    )
                )

        for chunk_index in pieces:
            stored_pieces[tenant_key].append((str(document_id), chunk_index))
        return str(document_id)

    def read_state(document_id: str) -> tuple[PDFDocumentFile, int | None]:
        with SessionFactory() as db:
            paper = db.get(PDFDocument, UUID(document_id))
            assert paper is not None
            main_file = paper.main_file
            db.expunge(main_file)
            return main_file, paper.next_chunk_index

    try:
        yield SimpleNamespace(add_paper=add_paper, read_state=read_state)
    finally:
        engine.dispose()


def test_stop_when_unrepaired_legacy_pending_papers_remain_writes_nothing(fill_env, capsys):
    ready_id = fill_env.add_paper(
        status="completed",
        file_status="ready",
        pieces=[0, 1],
        filename="ready-secret-paper.pdf",
        title="Ready Secret Title",
    )
    legacy_one = fill_env.add_paper(
        status="pending",
        file_status="failed",
        pieces=[0, 1],
        filename="legacy-alpha-secret.pdf",
        title="Legacy Alpha Secret Title",
    )
    legacy_two = fill_env.add_paper(
        status="pending",
        file_status="failed",
        pieces=[0],
        filename="legacy-beta-secret.pdf",
        title="Legacy Beta Secret Title",
    )

    with pytest.raises(fill_existing.FillStepError) as raised:
        fill_existing.run(verify_only=False)

    expected_ids = sorted([legacy_one, legacy_two])
    assert raised.value.document_ids == expected_ids
    assert "2 unrepaired legacy pending papers with stored pieces remain" in raised.value.reason
    assert "ALL-1643" in raised.value.reason
    assert "KANBAN-2160" in raised.value.reason
    assert "v0.11.13" in raised.value.reason
    assert "2026-11-22_v0.11.13_PROD_DEPLOYMENT_NOTES.md, section F" in raised.value.reason
    assert "legacy_completion_repair" not in raised.value.reason
    assert "legacy-alpha-secret" not in str(raised.value)
    assert "Legacy Alpha Secret Title" not in str(raised.value)

    for doc_id in (ready_id, legacy_one, legacy_two):
        main_file, next_chunk_index = fill_env.read_state(doc_id)
        assert main_file.chunk_index_start is None
        assert main_file.chunk_index_end is None
        assert main_file.chunk_count is None
        assert main_file.text_bytes is None
        assert next_chunk_index is None

    assert fill_existing.main([]) == 1
    raw_stdout = capsys.readouterr().out
    assert "legacy-alpha-secret" not in raw_stdout
    assert "Legacy Alpha Secret Title" not in raw_stdout
    assert "legacy-beta-secret" not in raw_stdout
    assert "ready-secret-paper" not in raw_stdout
    printed = json.loads(raw_stdout)
    assert printed["document_ids"] == expected_ids
    assert "2 unrepaired legacy pending papers" in printed["error"]
    assert "v0.11.13" in printed["error"]


def test_stop_uses_singular_count_message_for_one_legacy_pending_paper(fill_env):
    legacy_id = fill_env.add_paper(
        status="pending",
        file_status="failed",
        pieces=[0],
    )

    with pytest.raises(fill_existing.FillStepError) as raised:
        fill_existing.run(verify_only=False)

    assert raised.value.document_ids == [legacy_id]
    assert "1 unrepaired legacy pending paper with stored pieces remains" in raised.value.reason


def test_pass_when_no_unrepaired_legacy_pending_paper_remains_and_edge_cases_pass(fill_env):
    ts = datetime(2026, 2, 1, 8, 30, tzinfo=timezone.utc)
    ready_id = fill_env.add_paper(
        status="completed",
        file_status="ready",
        pieces=[0, 1],
    )
    # Real orphan: pending, no error/timestamps, no job row, 0 stored pieces.
    orphan_id = fill_env.add_paper(
        status="pending",
        file_status="failed",
        pieces=[],
        processed=False,
    )
    # Genuine pending paper that has a pdf_processing_jobs row.
    pending_with_job_id = fill_env.add_paper(
        status="pending",
        file_status="failed",
        pieces=[0, 1],
        processed=False,
        with_job=True,
        job_status=PdfJobStatus.PENDING.value,
    )
    # Pending papers with non-NULL error or processing timestamps do not match the legacy shape.
    fill_env.add_paper(
        status="pending",
        file_status="failed",
        pieces=[0],
        processed=False,
        error_message="failed mid-run",
    )
    fill_env.add_paper(
        status="pending",
        file_status="failed",
        pieces=[0],
        processed=False,
        processing_started_at=ts,
    )
    fill_env.add_paper(
        status="pending",
        file_status="failed",
        pieces=[0],
        processed=False,
        processing_completed_at=ts,
    )
    # Failed paper with leftover pieces is not pending.
    fill_env.add_paper(
        status="failed",
        file_status="failed",
        pieces=[0],
        processed=False,
    )

    report = fill_existing.run(verify_only=False)

    assert report["papers_written"] == 7
    assert report["papers_already_filled"] == 0
    assert fill_existing._verify_ok(report["verify"])

    ready_file, ready_next = fill_env.read_state(ready_id)
    assert (ready_file.chunk_index_start, ready_file.chunk_index_end, ready_file.chunk_count) == (0, 1, 2)
    assert ready_file.text_bytes == EXPECTED_TEXT_BYTES
    assert ready_next == 2

    orphan_file, orphan_next = fill_env.read_state(orphan_id)
    assert orphan_file.chunk_index_start is None
    assert orphan_file.chunk_count == 0
    assert orphan_next == 0

    job_file, job_next = fill_env.read_state(pending_with_job_id)
    assert (job_file.chunk_index_start, job_file.chunk_index_end, job_file.chunk_count) == (0, 1, 2)
    assert job_next == 2


def test_stop_guard_triggers_even_when_legacy_pending_paper_has_gapped_pieces(fill_env):
    ready_id = fill_env.add_paper(status="completed", file_status="ready", pieces=[0, 1])
    legacy_gapped = fill_env.add_paper(status="pending", file_status="failed", pieces=[1, 3])

    with pytest.raises(fill_existing.FillStepError) as raised:
        fill_existing.run(verify_only=False)

    assert raised.value.document_ids == [legacy_gapped]
    assert "1 unrepaired legacy pending paper with stored pieces remains" in raised.value.reason
    ready_file, ready_next = fill_env.read_state(ready_id)
    assert ready_file.chunk_count is None and ready_next is None
