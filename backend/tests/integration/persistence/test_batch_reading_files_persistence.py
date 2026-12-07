"""PostgreSQL persistence tests for batch per-paper file selection, SKIPPED status, and files_read (KANBAN-2133)."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, inspect, select, text
from sqlalchemy.exc import IntegrityError

from src.lib.batch import processor, streaming
from src.lib.batch.service import (
    BatchService,
    BatchValidationError,
    DEFAULT_SKIP_REASON,
)
from src.lib.batch.summaries import list_summaries, lookup_summaries, terminal_summaries
from src.lib.document_files.files_read import FILES_READ_KIND
from src.lib.document_files.readable import (
    SelectedFilesScope,
    current_reading_scope,
    readable_files_in_session,
)
from src.lib.openai_agents.run_history import HistoryScope, HistoryStore, exact_json
from src.models.sql.agent_run_history import AgentHistoryEvent, AgentHistoryPayload
from src.models.sql.batch import Batch, BatchDocument, BatchDocumentStatus, BatchStatus
from src.models.sql.curation_flow import CurationFlow
from src.models.sql.database import SessionLocal, engine
from src.models.sql.pdf_document import (
    DISPLAY_MODE_LOCAL_PDF,
    DISPLAY_MODE_TEXT,
    DOCUMENT_KIND_BENCHMARK_FROZEN,
    FILE_ROLE_MAIN,
    FILE_ROLE_SUPPLEMENT,
    FILE_STATUS_PENDING,
    FILE_STATUS_READY,
    FILE_STATUS_REMOVED,
    PDFDocument,
    PDFDocumentFile,
)
from src.models.sql.user import User
from src.schemas.batch import BatchDocumentInput


@pytest.fixture(scope="module")
def alembic_config() -> Config:
    config = Config(str(Path(__file__).resolve().parents[3] / "alembic.ini"))
    command.upgrade(config, "head")
    return config


@pytest.fixture
def batch_reading_fixture(alembic_config):
    """Create owned library papers (main + supplements), frozen paper, other user, and flow."""
    suffix = uuid4().hex
    owner_sub = f"batch-owner-{suffix}"
    other_sub = f"batch-other-{suffix}"
    created_batch_ids = []
    created_history_owners = [owner_sub]

    with SessionLocal() as db, db.begin():
        owner = User(auth_sub=owner_sub, email=f"{owner_sub}@example.org", display_name="Batch Owner")
        other = User(auth_sub=other_sub, email=f"{other_sub}@example.org", display_name="Batch Other")
        db.add_all([owner, other])
        db.flush()

        flow = CurationFlow(
            user_id=owner.id,
            name=f"Batch Reading Flow {suffix[:8]}",
            flow_definition={"nodes": [], "edges": []},
        )
        db.add(flow)
        db.flush()

        doc_a = PDFDocument(
            id=uuid4(),
            filename="paper-a.pdf",
            title="Paper A",
            user_id=owner.id,
            status="completed",
            next_chunk_index=30,
        )
        doc_b = PDFDocument(
            id=uuid4(),
            filename="paper-b.pdf",
            title="Paper B",
            user_id=owner.id,
            status="completed",
            next_chunk_index=10,
        )
        frozen_doc = PDFDocument(
            id=uuid4(),
            filename="frozen.pdf",
            title="Frozen Paper",
            user_id=owner.id,
            status="completed",
            document_kind=DOCUMENT_KIND_BENCHMARK_FROZEN,
            next_chunk_index=10,
        )
        other_doc = PDFDocument(
            id=uuid4(),
            filename="other.pdf",
            title="Other Paper",
            user_id=other.id,
            status="completed",
            next_chunk_index=10,
        )
        db.add_all([doc_a, doc_b, frozen_doc, other_doc])
        db.flush()

        main_a = PDFDocumentFile(
            id=uuid4(),
            document_id=doc_a.id,
            role=FILE_ROLE_MAIN,
            display_name="paper-a.pdf",
            status=FILE_STATUS_READY,
            tab_order=0,
            display_mode=DISPLAY_MODE_LOCAL_PDF,
            file_path=f"/tmp/{suffix}-paper-a.pdf",
            file_hash=f"{suffix}00"[:64].ljust(64, "a"),
            file_size=1024,
            page_count=5,
            chunk_index_start=0,
            chunk_index_end=9,
            chunk_count=10,
        )
        supp1_a = PDFDocumentFile(
            id=uuid4(),
            document_id=doc_a.id,
            role=FILE_ROLE_SUPPLEMENT,
            display_name="Table S1.xlsx",
            status=FILE_STATUS_READY,
            tab_order=1,
            display_mode=DISPLAY_MODE_TEXT,
            file_path=f"/tmp/{suffix}-table-s1.xlsx",
            file_hash=f"{suffix}01"[:64].ljust(64, "b"),
            file_size=512,
            chunk_index_start=10,
            chunk_index_end=19,
            chunk_count=10,
            source_provider_converted_artifact_id="art-s1",
            source_converted_artifact_sha256="b" * 64,
        )
        pending_a = PDFDocumentFile(
            id=uuid4(),
            document_id=doc_a.id,
            role=FILE_ROLE_SUPPLEMENT,
            display_name="Table S2.xlsx",
            status=FILE_STATUS_PENDING,
            tab_order=2,
            display_mode=DISPLAY_MODE_TEXT,
            file_path=f"/tmp/{suffix}-table-s2.xlsx",
            file_hash=f"{suffix}02"[:64].ljust(64, "c"),
            file_size=512,
        )
        main_b = PDFDocumentFile(
            id=uuid4(),
            document_id=doc_b.id,
            role=FILE_ROLE_MAIN,
            display_name="paper-b.pdf",
            status=FILE_STATUS_READY,
            tab_order=0,
            display_mode=DISPLAY_MODE_LOCAL_PDF,
            file_path=f"/tmp/{suffix}-paper-b.pdf",
            file_hash=f"{suffix}03"[:64].ljust(64, "d"),
            file_size=1024,
            page_count=4,
            chunk_index_start=0,
            chunk_index_end=9,
            chunk_count=10,
        )
        frozen_main = PDFDocumentFile(
            id=uuid4(),
            document_id=frozen_doc.id,
            role=FILE_ROLE_MAIN,
            display_name="frozen.pdf",
            status=FILE_STATUS_READY,
            tab_order=0,
            display_mode=DISPLAY_MODE_LOCAL_PDF,
            file_path=f"/tmp/{suffix}-frozen.pdf",
            file_hash=f"{suffix}04"[:64].ljust(64, "e"),
            file_size=1024,
            page_count=2,
            chunk_index_start=0,
            chunk_index_end=9,
            chunk_count=10,
        )
        other_main = PDFDocumentFile(
            id=uuid4(),
            document_id=other_doc.id,
            role=FILE_ROLE_MAIN,
            display_name="other.pdf",
            status=FILE_STATUS_READY,
            tab_order=0,
            display_mode=DISPLAY_MODE_LOCAL_PDF,
            file_path=f"/tmp/{suffix}-other.pdf",
            file_hash=f"{suffix}05"[:64].ljust(64, "f"),
            file_size=1024,
            page_count=3,
            chunk_index_start=0,
            chunk_index_end=9,
            chunk_count=10,
        )
        db.add_all([main_a, supp1_a, pending_a, main_b, frozen_main, other_main])
        db.flush()

        fixture_data = {
            "owner_sub": owner_sub,
            "other_sub": other_sub,
            "owner_id": owner.id,
            "other_id": other.id,
            "flow_id": flow.id,
            "doc_a": doc_a.id,
            "doc_b": doc_b.id,
            "frozen_doc": frozen_doc.id,
            "other_doc": other_doc.id,
            "main_a": main_a.id,
            "supp1_a": supp1_a.id,
            "pending_a": pending_a.id,
            "main_b": main_b.id,
            "frozen_main": frozen_main.id,
            "other_main": other_main.id,
            "created_batch_ids": created_batch_ids,
        }

    try:
        yield fixture_data
    finally:
        with SessionLocal() as db, db.begin():
            if created_batch_ids:
                db.execute(delete(Batch).where(Batch.id.in_(created_batch_ids)))
            hashes = list(
                db.scalars(
                    select(AgentHistoryEvent.payload_sha256).where(
                        AgentHistoryEvent.owner_id.in_(created_history_owners)
                    )
                )
            )
            db.execute(
                delete(AgentHistoryEvent).where(
                    AgentHistoryEvent.owner_id.in_(created_history_owners)
                )
            )
            if hashes:
                db.execute(
                    delete(AgentHistoryPayload).where(
                        AgentHistoryPayload.sha256.in_(hashes)
                    )
                )
            db.execute(delete(CurationFlow).where(CurationFlow.id == fixture_data["flow_id"]))
            db.execute(
                delete(PDFDocument).where(
                    PDFDocument.user_id.in_([fixture_data["owner_id"], fixture_data["other_id"]])
                )
            )
            db.execute(
                delete(User).where(
                    User.id.in_([fixture_data["owner_id"], fixture_data["other_id"]])
                )
            )


def _record_files_read_event(
    *,
    owner_sub: str,
    run_id: str,
    document_id: str,
    files: list[dict],
) -> None:
    invocation_id = f"inv-{uuid4().hex[:8]}"
    scope = HistoryScope(
        owner_id=owner_sub,
        run_id=run_id,
        invocation_id=invocation_id,
        agent_key="extractor",
        lineage=f"{invocation_id}/",
    )
    HistoryStore().append(
        scope,
        FILES_READ_KIND,
        exact_json({"document_id": document_id, "files": files}),
    )


def test_migration_f2133_schema_enum_constraints_and_forward_only_downgrade(alembic_config):
    scripts = ScriptDirectory.from_config(alembic_config)
    assert scripts.get_heads() == ["f2230a1b2c3d"]
    with pytest.raises(RuntimeError, match="forward-only"):
        scripts.get_revision("f2133a1b2c3d").module.downgrade()

    inspector = inspect(engine)
    batch_cols = {col["name"] for col in inspector.get_columns("batches")}
    assert "skipped_documents" in batch_cols

    doc_cols = {col["name"] for col in inspector.get_columns("batch_documents")}
    assert {"selected_file_ids", "selected_file_names", "files_read", "skip_reason"} <= doc_cols

    with SessionLocal() as db:
        enum_values = set(
            db.scalars(
                text(
                    "SELECT enumlabel FROM pg_enum "
                    "JOIN pg_type ON pg_type.oid = pg_enum.enumtypid "
                    "WHERE pg_type.typname = 'batchdocumentstatus'"
                )
            ).all()
        )
        assert "skipped" in enum_values

    # Check constraints reject non-array JSONB values while JSONB(none_as_null=True) writes SQL NULL.
    batch_id = uuid4()
    doc_row_id = uuid4()
    try:
        with SessionLocal() as db, db.begin():
            db.add(
                Batch(
                    id=batch_id,
                    user_id=9911,
                    flow_id=uuid4(),
                    status=BatchStatus.PENDING,
                    total_documents=1,
                    completed_documents=0,
                    failed_documents=0,
                    skipped_documents=0,
                )
            )
            db.flush()
            db.add(
                BatchDocument(
                    id=doc_row_id,
                    batch_id=batch_id,
                    document_id=uuid4(),
                    position=0,
                    status=BatchDocumentStatus.PENDING,
                    selected_file_ids=None,
                    selected_file_names=None,
                    files_read=None,
                )
            )
            db.flush()

        with SessionLocal() as db:
            sql_nulls = db.execute(
                text(
                    "SELECT selected_file_ids IS NULL, selected_file_names IS NULL, files_read IS NULL "
                    "FROM batch_documents WHERE id = :id"
                ),
                {"id": doc_row_id},
            ).one()
            assert sql_nulls == (True, True, True)

        with SessionLocal() as db:
            row = db.get(BatchDocument, doc_row_id)
            assert row is not None
            row.selected_file_ids = {"not": "an-array"}  # type: ignore[assignment]
            with pytest.raises(IntegrityError):
                db.flush()
            db.rollback()

            row = db.get(BatchDocument, doc_row_id)
            assert row is not None
            row.selected_file_names = ["not", "an", "object"]  # type: ignore[assignment]
            with pytest.raises(IntegrityError):
                db.flush()
            db.rollback()

            row = db.get(BatchDocument, doc_row_id)
            assert row is not None
            row.files_read = {"not": "an-array"}  # type: ignore[assignment]
            with pytest.raises(IntegrityError):
                db.flush()
            db.rollback()
    finally:
        with SessionLocal() as db, db.begin():
            db.execute(delete(Batch).where(Batch.id == batch_id))


def test_create_batch_validation_canonical_order_skipped_and_summaries(batch_reading_fixture):
    f = batch_reading_fixture

    with SessionLocal() as db:
        service = BatchService(db)

        # Rejects all-skipped batch (zero runnable papers).
        with pytest.raises(BatchValidationError, match="all documents have no files selected"):
            service.create_batch(
                user_id=f["owner_id"],
                flow_id=f["flow_id"],
                documents=[
                    BatchDocumentInput(document_id=f["doc_a"], selected_file_ids=[]),
                    BatchDocumentInput(document_id=f["doc_b"], selected_file_ids=[]),
                ],
                active_group_ids=[],
            )

        # Rejects pending file, other-paper file, other-user file, and frozen benchmark doc.
        for bad_docs in (
            [BatchDocumentInput(document_id=f["doc_a"], selected_file_ids=[f["pending_a"]])],
            [BatchDocumentInput(document_id=f["doc_a"], selected_file_ids=[f["main_b"]])],
            [BatchDocumentInput(document_id=f["doc_a"], selected_file_ids=[f["other_main"]])],
            [BatchDocumentInput(document_id=f["frozen_doc"], selected_file_ids=[f["frozen_main"]])],
            [BatchDocumentInput(document_id=f["other_doc"], selected_file_ids=[f["other_main"]])],
        ):
            with pytest.raises(BatchValidationError):
                service.create_batch(
                    user_id=f["owner_id"],
                    flow_id=f["flow_id"],
                    documents=bad_docs,
                    active_group_ids=[],
                )

        # Mixed batch: doc_a selects [supp1_a, main_a, supp1_a] -> canonicalized to [main_a, supp1_a];
        # doc_b selects [] -> SKIPPED with skip_reason="No files selected".
        batch = service.create_batch(
            user_id=f["owner_id"],
            flow_id=f["flow_id"],
            documents=[
                BatchDocumentInput(
                    document_id=f["doc_a"],
                    selected_file_ids=[f["supp1_a"], f["main_a"], f["supp1_a"]],
                ),
                BatchDocumentInput(document_id=f["doc_b"], selected_file_ids=[]),
            ],
            active_group_ids=[],
        )
        f["created_batch_ids"].append(batch.id)

        assert batch.total_documents == 2
        assert batch.skipped_documents == 1
        assert batch.completed_documents == 0
        assert batch.failed_documents == 0

        # Active totals exclude SKIPPED documents from pending_documents!
        assert service.active_totals(f["owner_id"]) == {
            "running_count": 1,
            "pending_documents": 1,
        }

        # Summaries expose skipped_documents.
        listed = list_summaries(db, f["owner_id"])
        summary = next(b for b in listed.batches if b.id == batch.id)
        assert summary.skipped_documents == 1

        looked_up = lookup_summaries(db, f["owner_id"], [batch.id])
        assert looked_up.batches[0].skipped_documents == 1

        response = service.batch_to_response(batch)
        assert response.skipped_documents == 1
        assert response.documents[0].status == BatchDocumentStatus.PENDING
        assert response.documents[0].selected_file_ids == [str(f["main_a"]), str(f["supp1_a"])]
        assert response.documents[0].skip_reason is None
        assert response.documents[1].status == BatchDocumentStatus.SKIPPED
        assert response.documents[1].selected_file_ids == []
        assert response.documents[1].skip_reason == DEFAULT_SKIP_REASON


def test_processor_enforces_selected_scope_persists_files_read_and_streams_sse(
    batch_reading_fixture,
    monkeypatch,
):
    f = batch_reading_fixture
    trace_id = f"trace-batch-complete-{uuid4().hex[:10]}"

    with SessionLocal() as db:
        batch = BatchService(db).create_batch(
            user_id=f["owner_id"],
            flow_id=f["flow_id"],
            documents=[
                BatchDocumentInput(document_id=f["doc_a"], selected_file_ids=[f["supp1_a"]]),
                BatchDocumentInput(document_id=f["doc_b"], selected_file_ids=[]),
            ],
            active_group_ids=[],
        )
        f["created_batch_ids"].append(batch.id)
        batch_id = batch.id

    observed = {}

    async def fake_execute_flow(**kwargs):
        observed["scope"] = current_reading_scope()
        with SessionLocal() as read_db:
            readable = readable_files_in_session(read_db, kwargs["document_id"], f["owner_sub"])
            observed["readable_ids"] = [item.file_id for item in readable.files]
        _record_files_read_event(
            owner_sub=f["owner_sub"],
            run_id=trace_id,
            document_id=kwargs["document_id"],
            files=[
                {
                    "file_id": str(f["supp1_a"]),
                    "file_name": "Table S1.xlsx",
                    "role": FILE_ROLE_SUPPLEMENT,
                    "converted_artifact_id": "art-s1",
                    "converted_artifact_sha256": "b" * 64,
                }
            ],
        )
        yield {"type": "RUN_STARTED", "data": {"trace_id": trace_id}}
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "completed",
                "output_status": "complete",
                "output_branches": [
                    {
                        "source_node_id": "extract",
                        "output_node_id": "format",
                        "status": "completed",
                        "output": {
                            "type": "CHAT_OUTPUT_READY",
                            "formatter_node_id": "format",
                            "extraction_outcome": "no_results",
                        },
                    }
                ],
            },
        }

    monkeypatch.setattr("src.lib.flows.executor.execute_flow", fake_execute_flow)
    monkeypatch.setattr("src.lib.validation_review.admission.create_scope", lambda *_a, **_kw: "scope-1")

    processor.process_batch_task(batch_id)

    assert observed["scope"] == SelectedFilesScope(str(f["doc_a"]), frozenset({str(f["supp1_a"])}))
    assert observed["readable_ids"] == [str(f["supp1_a"])]

    with SessionLocal() as db:
        service = BatchService(db)
        reloaded = service.get_batch(batch_id, f["owner_id"])
        assert reloaded is not None
        assert reloaded.status == BatchStatus.COMPLETED
        assert reloaded.total_documents == 2
        assert reloaded.completed_documents == 1
        assert reloaded.failed_documents == 0
        assert reloaded.skipped_documents == 1

        response = service.batch_to_response(reloaded)
        assert response.skipped_documents == 1
        doc_a_resp = response.documents[0]
        doc_b_resp = response.documents[1]
        assert doc_a_resp.status == BatchDocumentStatus.COMPLETED
        assert doc_a_resp.selected_file_ids == [str(f["supp1_a"])]
        assert doc_a_resp.files_read is not None
        assert [entry.file_id for entry in doc_a_resp.files_read] == [str(f["supp1_a"])]
        assert doc_a_resp.files_read[0].file_name == "Table S1.xlsx"
        assert doc_a_resp.files_read[0].role == FILE_ROLE_SUPPLEMENT
        assert doc_a_resp.files_read[0].removed is False

        assert doc_b_resp.status == BatchDocumentStatus.SKIPPED
        assert doc_b_resp.selected_file_ids == []
        assert doc_b_resp.files_read is None
        assert doc_b_resp.skip_reason == DEFAULT_SKIP_REASON

        terminals = terminal_summaries(db, f["owner_id"])
        term_summary = next(b for b in terminals.batches if b.id == batch_id)
        assert term_summary.skipped_documents == 1

    # Verify SSE snapshot payloads expose skipped_documents, selected_file_ids, files_read, skip_reason.
    snapshot = streaming.read_snapshot(batch_id, f["owner_id"], streaming.Snapshot())
    events = [json.loads(raw.removeprefix("data: ")) for raw in snapshot.events]
    batch_status_evt = next(e for e in events if e["type"] == "BATCH_STATUS")
    batch_complete_evt = next(e for e in events if e["type"] == "BATCH_COMPLETE")
    doc_events = {e["document_id"]: e for e in events if e["type"] == "DOCUMENT_STATUS"}

    assert batch_status_evt["skipped_documents"] == 1
    assert batch_complete_evt["skipped_documents"] == 1
    assert batch_status_evt["document_provenance"][str(f["doc_a"])]["selected_file_ids"] == [str(f["supp1_a"])]
    assert batch_status_evt["document_provenance"][str(f["doc_b"])]["skip_reason"] == DEFAULT_SKIP_REASON
    assert batch_complete_evt["document_provenance"][str(f["doc_a"])]["files_read"][0]["file_id"] == str(f["supp1_a"])
    assert batch_complete_evt["document_provenance"][str(f["doc_b"])]["status"] == "skipped"
    assert doc_events[str(f["doc_a"])]["selected_file_ids"] == [str(f["supp1_a"])]
    assert doc_events[str(f["doc_a"])]["files_read"][0]["file_id"] == str(f["supp1_a"])
    assert doc_events[str(f["doc_a"])]["skip_reason"] is None
    assert doc_events[str(f["doc_b"])]["status"] == "skipped"
    assert doc_events[str(f["doc_b"])]["selected_file_ids"] == []
    assert doc_events[str(f["doc_b"])]["files_read"] is None
    assert doc_events[str(f["doc_b"])]["skip_reason"] == DEFAULT_SKIP_REASON


def test_processor_review_stop_persists_files_read_and_removed_file_fails_cleanly(
    batch_reading_fixture,
    monkeypatch,
):
    f = batch_reading_fixture
    review_trace_id = f"trace-batch-review-{uuid4().hex[:10]}"

    with SessionLocal() as db:
        batch = BatchService(db).create_batch(
            user_id=f["owner_id"],
            flow_id=f["flow_id"],
            documents=[
                BatchDocumentInput(document_id=f["doc_b"], selected_file_ids=[f["main_b"]]),
                BatchDocumentInput(
                    document_id=f["doc_a"],
                    selected_file_ids=[f["main_a"], f["supp1_a"]],
                ),
            ],
            active_group_ids=[],
        )
        f["created_batch_ids"].append(batch.id)
        batch_id = batch.id

        # Remove supp1_a before execution runs so doc_a must fail naming "Table S1.xlsx"
        # rather than silently falling back to main_a only!
        supp_row = db.get(PDFDocumentFile, f["supp1_a"])
        assert supp_row is not None
        supp_row.status = FILE_STATUS_REMOVED
        db.commit()

    executed_docs: list[str] = []

    async def fake_execute_flow(**kwargs):
        executed_docs.append(kwargs["document_id"])
        _record_files_read_event(
            owner_sub=f["owner_sub"],
            run_id=review_trace_id,
            document_id=kwargs["document_id"],
            files=[
                {
                    "file_id": str(f["main_b"]),
                    "file_name": "paper-b.pdf",
                    "role": FILE_ROLE_MAIN,
                    "converted_artifact_id": None,
                    "converted_artifact_sha256": None,
                }
            ],
        )
        yield {"type": "RUN_STARTED", "data": {"trace_id": review_trace_id}}
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "review_pending",
                "review_reason": "Needs curator review",
                "review_details": {"episode_id": "ep-review"},
            },
        }

    sentry_reports = []
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", fake_execute_flow)
    monkeypatch.setattr("src.lib.validation_review.admission.create_scope", lambda *_a, **_kw: "scope-2")
    monkeypatch.setattr(
        processor,
        "report_background_task_exception",
        lambda *args, **kwargs: sentry_reports.append((args, kwargs)),
    )

    processor.process_batch_task(batch_id)

    # Flow ran ONLY on doc_b; doc_a failed before invoking the flow!
    assert executed_docs == [str(f["doc_b"])]
    assert sentry_reports == []

    with SessionLocal() as db:
        reloaded = BatchService(db).get_batch(batch_id, f["owner_id"])
        assert reloaded is not None
        assert reloaded.status == BatchStatus.COMPLETED
        assert reloaded.review_pending_documents == 1
        assert reloaded.failed_documents == 1
        assert reloaded.completed_documents == 0
        assert reloaded.skipped_documents == 0

        doc_b_row = reloaded.documents[0]
        doc_a_row = reloaded.documents[1]
        assert doc_b_row.status == BatchDocumentStatus.REVIEW_PENDING
        assert doc_b_row.files_read is not None
        assert [entry["file_id"] for entry in doc_b_row.files_read] == [str(f["main_b"])]

        assert doc_a_row.status == BatchDocumentStatus.FAILED
        assert doc_a_row.files_read is None
        assert "Table S1.xlsx" in (doc_a_row.error_message or "")
        assert "removed" in (doc_a_row.error_message or "")


def test_physically_deleted_file_still_names_removed_file_and_failed_plus_skipped_completes(
    batch_reading_fixture,
    monkeypatch,
):
    """Physical deletion of a PDFDocumentFile row names the file via selected_file_names; 1 failed + 1 skipped completes."""
    f = batch_reading_fixture

    with SessionLocal() as db:
        batch = BatchService(db).create_batch(
            user_id=f["owner_id"],
            flow_id=f["flow_id"],
            documents=[
                BatchDocumentInput(
                    document_id=f["doc_a"],
                    selected_file_ids=[f["main_a"], f["supp1_a"]],
                ),
                BatchDocumentInput(document_id=f["doc_b"], selected_file_ids=[]),
            ],
            active_group_ids=[],
        )
        f["created_batch_ids"].append(batch.id)
        batch_id = batch.id

        # Physically delete supp1_a (matching file_removal.py completed removal).
        supp_row = db.get(PDFDocumentFile, f["supp1_a"])
        assert supp_row is not None
        db.delete(supp_row)
        db.commit()

    monkeypatch.setattr(
        "src.lib.flows.executor.execute_flow",
        lambda **_kwargs: pytest.fail("Flow must not execute when a selected file was deleted"),
    )

    processor.process_batch_task(batch_id)

    with SessionLocal() as db:
        reloaded = BatchService(db).get_batch(batch_id, f["owner_id"])
        assert reloaded is not None
        assert reloaded.status == BatchStatus.COMPLETED
        assert reloaded.total_documents == 2
        assert reloaded.completed_documents == 0
        assert reloaded.failed_documents == 1
        assert reloaded.skipped_documents == 1
        assert reloaded.documents[0].status == BatchDocumentStatus.FAILED
        assert "'Table S1.xlsx' (removed)" in (reloaded.documents[0].error_message or "")
        assert reloaded.documents[1].status == BatchDocumentStatus.SKIPPED
        assert reloaded.documents[1].skip_reason == DEFAULT_SKIP_REASON


def test_cancel_batch_preserves_skipped_rows_and_counter(batch_reading_fixture):
    f = batch_reading_fixture

    with SessionLocal() as db:
        service = BatchService(db)
        batch = service.create_batch(
            user_id=f["owner_id"],
            flow_id=f["flow_id"],
            documents=[
                BatchDocumentInput(document_id=f["doc_a"], selected_file_ids=[f["main_a"]]),
                BatchDocumentInput(document_id=f["doc_b"], selected_file_ids=[]),
            ],
            active_group_ids=[],
        )
        f["created_batch_ids"].append(batch.id)

        cancelled = service.cancel_batch(batch.id, f["owner_id"])
        assert cancelled is not None
        assert cancelled.status == BatchStatus.CANCELLED
        assert cancelled.skipped_documents == 1
        assert cancelled.completed_documents == 0
        assert cancelled.failed_documents == 0
        assert cancelled.documents[0].status == BatchDocumentStatus.PENDING
        assert cancelled.documents[1].status == BatchDocumentStatus.SKIPPED
        assert cancelled.documents[1].skip_reason == DEFAULT_SKIP_REASON
        batch_id = batch.id

    with SessionLocal() as verify_db:
        persisted = BatchService(verify_db).get_batch(batch_id, f["owner_id"])
        assert persisted is not None
        assert persisted.status == BatchStatus.CANCELLED
        assert persisted.skipped_documents == 1
        assert persisted.documents[1].status == BatchDocumentStatus.SKIPPED


def test_migration_f2133_backfills_pending_rows_in_active_batches_only():
    import importlib.util
    import os
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine

    migration_path = (
        Path(__file__).resolve().parents[3]
        / "alembic"
        / "versions"
        / "f2133a1b2c3d_add_batch_reading_files_and_skipped_status.py"
    )
    spec = importlib.util.spec_from_file_location("f2133_backfill_test", migration_path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    schema_name = f"batch_f2133_backfill_{uuid4().hex}"
    test_engine = create_engine(os.environ["DATABASE_URL"])
    active_batch_id = uuid4()
    completed_batch_id = uuid4()
    doc_active_id = uuid4()
    doc_done_id = uuid4()
    main_active_file_id = uuid4()
    main_done_file_id = uuid4()
    active_pending_row = uuid4()
    active_completed_row = uuid4()
    completed_batch_row = uuid4()

    try:
        with test_engine.connect() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))
            conn.commit()
            try:
                conn.execute(text(f'SET search_path TO "{schema_name}"'))
                conn.execute(
                    text(
                        """
                        CREATE TYPE batchstatus AS ENUM ('pending', 'running', 'completed', 'cancelled');
                        CREATE TYPE batchdocumentstatus AS ENUM (
                            'pending', 'processing', 'completed', 'failed',
                            'review_pending', 'review_exhausted', 'interrupted'
                        );
                        CREATE TABLE batches (
                            id uuid PRIMARY KEY,
                            status batchstatus NOT NULL
                        );
                        CREATE TABLE batch_documents (
                            id uuid PRIMARY KEY,
                            batch_id uuid NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
                            document_id uuid NOT NULL,
                            status batchdocumentstatus NOT NULL
                        );
                        CREATE TABLE pdf_document_files (
                            id uuid PRIMARY KEY,
                            document_id uuid NOT NULL,
                            role text NOT NULL,
                            display_name text NOT NULL,
                            status text NOT NULL,
                            tab_order integer NOT NULL
                        );
                        """
                    )
                )
                conn.execute(
                    text(
                        "INSERT INTO batches (id, status) VALUES (:a, 'running'), (:c, 'completed')"
                    ),
                    {"a": active_batch_id, "c": completed_batch_id},
                )
                conn.execute(
                    text(
                        """
                        INSERT INTO pdf_document_files (id, document_id, role, display_name, status, tab_order)
                        VALUES
                            (:f1, :d1, 'main', 'active-main.pdf', 'ready', 0),
                            (:f2, :d2, 'main', 'done-main.pdf', 'ready', 0)
                        """
                    ),
                    {
                        "f1": main_active_file_id,
                        "d1": doc_active_id,
                        "f2": main_done_file_id,
                        "d2": doc_done_id,
                    },
                )
                conn.execute(
                    text(
                        """
                        INSERT INTO batch_documents (id, batch_id, document_id, status)
                        VALUES
                            (:r1, :ba, :d1, 'pending'),
                            (:r2, :ba, :d2, 'completed'),
                            (:r3, :bc, :d1, 'pending')
                        """
                    ),
                    {
                        "r1": active_pending_row,
                        "r2": active_completed_row,
                        "r3": completed_batch_row,
                        "ba": active_batch_id,
                        "bc": completed_batch_id,
                        "d1": doc_active_id,
                        "d2": doc_done_id,
                    },
                )
                conn.commit()

                with Operations.context(MigrationContext.configure(conn)):
                    migration.upgrade()
                conn.commit()

                rows = {
                    row.id: (row.selected_file_ids, row.selected_file_names)
                    for row in conn.execute(
                        text(
                            "SELECT id, selected_file_ids, selected_file_names FROM batch_documents"
                        )
                    )
                }
                assert rows[active_pending_row] == (
                    [str(main_active_file_id)],
                    {str(main_active_file_id): "active-main.pdf"},
                )
                assert rows[active_completed_row] == (None, None)
                assert rows[completed_batch_row] == (None, None)
            finally:
                conn.rollback()
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
                conn.commit()
    finally:
        test_engine.dispose()
