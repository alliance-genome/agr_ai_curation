"""Persistence tests for pending-supplement metadata across all four curator surfaces."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, select, update

from src.api.pdf_viewer import list_document_files
from src.lib.batch import streaming as batch_streaming
from src.lib.batch.service import BatchService
from src.lib.curation_workspace.curation_prep_invocation import build_chat_curation_prep_preview
from src.lib.curation_workspace.extraction_results import persist_extraction_result
from src.lib.curation_workspace.models import (
    CurationExtractionResultRecord,
    CurationReviewSession as ReviewSessionModel,
)
from src.lib.curation_workspace.session_serializers import _load_documents, _load_users, _session_detail
from src.lib.document_files.pending_supplements import (
    PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY,
    collect_extraction_pending_supplements,
    pending_key_for_provider_file,
    pending_supplements_for_document,
)
from src.lib.document_files.readable import pending_supplements_snapshot_scope
from src.schemas.viewer_files import PendingSupplementRef
from src.lib.pdf_jobs import service as job_service
from src.models.sql.curation_flow import CurationFlow
from src.models.sql.batch import Batch, BatchDocument, BatchDocumentStatus, BatchStatus
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import (
    DISPLAY_MODE_TEXT,
    FILE_ROLE_SUPPLEMENT,
    FILE_STATUS_PENDING,
    PDFDocument,
    PDFDocumentFile,
)
from src.models.sql.pdf_processing_job import PdfJobStatus, PdfProcessingJob
from src.schemas.curation_workspace import (
    CurationExtractionPersistenceRequest,
    CurationExtractionSourceKind,
    CurationSessionStatus,
)
from tests.pdf_document_test_support import ensure_test_pdf_owner, new_paper

BACKEND_ROOT = Path(__file__).resolve().parents[3]
PREFIX = "pending_supplements_persist_test_"


@pytest.fixture
def owner(monkeypatch):
    monkeypatch.delenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", raising=False)
    monkeypatch.delenv("DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("DOCUMENT_SOURCE_DEAD_WAIT_POLLS", raising=False)
    command.upgrade(Config(str(BACKEND_ROOT / "alembic.ini")), "head")
    auth_sub = f"pending-supp-owner-{uuid4()}"
    with SessionLocal.begin() as db:
        owner_id = ensure_test_pdf_owner(db, auth_sub=auth_sub)
    yield owner_id, auth_sub
    with SessionLocal.begin() as db:
        doc_ids = list(
            db.scalars(select(PDFDocument.id).where(PDFDocument.filename.like(f"{PREFIX}%"))).all()
        )
        if doc_ids:
            db.execute(delete(ReviewSessionModel).where(ReviewSessionModel.document_id.in_(doc_ids)))
            db.execute(
                delete(CurationExtractionResultRecord).where(
                    CurationExtractionResultRecord.document_id.in_(doc_ids)
                )
            )
            db.execute(delete(BatchDocument).where(BatchDocument.document_id.in_(doc_ids)))
            db.execute(delete(Batch).where(Batch.user_id == owner_id))
            db.execute(delete(CurationFlow).where(CurationFlow.user_id == owner_id))
            db.execute(delete(PDFDocument).where(PDFDocument.id.in_(doc_ids)))


def _make_paper(owner_id: int) -> PDFDocument:
    document_id = uuid4()
    paper = new_paper(
        id=document_id,
        user_id=owner_id,
        filename=f"{PREFIX}{document_id}.pdf",
        status="completed",
        processing_completed_at=datetime.now(timezone.utc),
        file_path=f"owner/{document_id}/paper.pdf",
        file_hash=document_id.hex * 2,
        file_size=100,
        page_count=2,
        next_chunk_index=3,
        chunk_index_start=0,
        chunk_index_end=2,
        chunk_count=3,
        text_bytes=300,
    )
    with SessionLocal.begin() as db:
        db.add(paper)
    return paper


def test_pending_supplements_resolves_waiting_adding_paused_and_deduplicates(owner):
    owner_id, auth_sub = owner
    paper = _make_paper(owner_id)
    pending_file_id = uuid4()

    with SessionLocal.begin() as db:
        db.add(
            PDFDocumentFile(
                id=pending_file_id,
                document_id=paper.id,
                role=FILE_ROLE_SUPPLEMENT,
                display_name="Table_S1.xlsx",
                status=FILE_STATUS_PENDING,
                tab_order=1,
                display_mode=DISPLAY_MODE_TEXT,
                file_path=f"{auth_sub}/source_markdown/{pending_file_id}.md",
                file_hash=pending_file_id.hex * 2,
                file_size=50,
                source_provider_source_file_id="pf-1",
            )
        )
        db.add(
            PdfProcessingJob(
                document_id=paper.id,
                user_id=owner_id,
                filename=paper.filename,
                status=PdfJobStatus.RUNNING.value,
                current_stage=job_service.ADDING_SUPPLEMENTS_STAGE,
                progress_percentage=50,
                message="Adding supplements",
                cancel_requested=False,
                metadata_json={
                    job_service.JOB_KIND_KEY: job_service.SUPPLEMENT_WAIT_JOB_KIND,
                    "supplements": [
                        {"provider_file_id": "pf-0", "display_name": "Table_S0.pdf", "state": "added", "file_id": str(uuid4())},
                        {"provider_file_id": "pf-1", "display_name": "Table_S1.xlsx", "state": "adding", "file_id": None},
                        {"provider_file_id": "pf-2", "display_name": "Table_S2.pdf", "state": "waiting", "file_id": None},
                    ],
                },
            )
        )

    with SessionLocal() as db:
        # pf-1 pending row is deduplicated against the job entry; pf-0 (added) is excluded.
        items = pending_supplements_for_document(db, paper.id)
        assert [(i.display_name, i.state, i.pause_reason) for i in items] == [
            ("Table_S1.xlsx", "adding", None),
            ("Table_S2.pdf", "waiting", None),
        ]
        # While pf-1 is adding and pf-2 is still waiting, supplement_wait_active stays True.
        assert job_service.supplement_wait_active(db, paper.id) is True

        # Viewer files route returns pending_supplements alongside paper files.
        viewer_response = list_document_files(
            document_id=paper.id,
            db=db,
            user={"sub": auth_sub},
        )
        assert [(i.display_name, i.state) for i in viewer_response.pending_supplements] == [
            ("Table_S1.xlsx", "adding"),
            ("Table_S2.pdf", "waiting"),
        ]

    # Pausing the wait surfaces paused state and pause_reason cleanly.
    with SessionLocal.begin() as db:
        db.execute(
            update(PdfProcessingJob)
            .where(PdfProcessingJob.document_id == paper.id)
            .values(
                status=PdfJobStatus.PAUSED.value,
                current_stage=job_service.WAITING_FOR_SUPPLEMENTS_STAGE,
                metadata_json={
                    job_service.JOB_KIND_KEY: job_service.SUPPLEMENT_WAIT_JOB_KIND,
                    "pause_reason": "auth_expired",
                    "supplements": [
                        {"provider_file_id": "pf-0", "display_name": "Table_S0.pdf", "state": "added", "file_id": str(uuid4())},
                        {"provider_file_id": "pf-2", "display_name": "Table_S2.pdf", "state": "waiting", "file_id": None},
                    ],
                },
            )
        )
        db.execute(delete(PDFDocumentFile).where(PDFDocumentFile.id == pending_file_id))

    with SessionLocal() as db:
        paused_items = pending_supplements_for_document(db, paper.id)
        assert [(i.display_name, i.state, i.pause_reason) for i in paused_items] == [
            ("Table_S2.pdf", "paused", "auth_expired"),
        ]

    # Dead polling wait or cancel_requested stops surfacing pending supplements.
    with SessionLocal.begin() as db:
        db.execute(
            update(PdfProcessingJob)
            .where(PdfProcessingJob.document_id == paper.id)
            .values(
                status=PdfJobStatus.RUNNING.value,
                updated_at=datetime.now(timezone.utc) - timedelta(hours=3),
            )
        )
    with SessionLocal() as db:
        assert pending_supplements_for_document(db, paper.id) == []


def test_extraction_captures_pending_supplements_for_prep_review_and_batch(owner):
    owner_id, auth_sub = owner
    paper = _make_paper(owner_id)
    session_id = f"chat-{uuid4()}"
    batch_id = uuid4()

    with SessionLocal.begin() as db:
        db.add(
            PdfProcessingJob(
                document_id=paper.id,
                user_id=owner_id,
                filename=paper.filename,
                status=PdfJobStatus.RUNNING.value,
                current_stage=job_service.WAITING_FOR_SUPPLEMENTS_STAGE,
                progress_percentage=30,
                message="Waiting for ABC",
                cancel_requested=False,
                metadata_json={
                    job_service.JOB_KIND_KEY: job_service.SUPPLEMENT_WAIT_JOB_KIND,
                    "supplements": [
                        {"provider_file_id": "pf-1", "display_name": "Supp_Table_1.xlsx", "state": "waiting", "file_id": None},
                    ],
                },
            )
        )

    # Persist an extraction result while Supp_Table_1.xlsx is still waiting.
    with SessionLocal.begin() as db:
        extraction = persist_extraction_result(
            CurationExtractionPersistenceRequest(
                document_id=str(paper.id),
                adapter_key="gene",
                agent_key="gene_extractor",
                source_kind=CurationExtractionSourceKind.CHAT,
                origin_session_id=session_id,
                flow_run_id=str(batch_id),
                user_id=auth_sub,
                candidate_count=1,
                payload_json={"items": []},
                metadata={},
                files_read_unrecorded=True,
            ),
            db=db,
        )
        expected_key = pending_key_for_provider_file(paper.id, "pf-1")
        assert extraction.extraction_result.metadata[PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY] == [
            {
                "pending_key": expected_key,
                "display_name": "Supp_Table_1.xlsx",
                "state": "waiting",
                "pause_reason": None,
            },
        ]

    # Finish the supplement job so live pending is now empty, while extraction-time snapshot remains.
    with SessionLocal.begin() as db:
        db.execute(
            update(PdfProcessingJob)
            .where(PdfProcessingJob.document_id == paper.id)
            .values(
                status=PdfJobStatus.COMPLETED.value,
                current_stage="completed",
                completed_at=datetime.now(timezone.utc),
            )
        )

    # 1) Prepare for Curation preview surfaces extraction_pending_supplements cleanly.
    with SessionLocal() as db:
        preview = build_chat_curation_prep_preview(
            session_id=session_id,
            user_id=auth_sub,
            db=db,
        )
        assert preview.pending_supplements == []
        assert [(i.display_name, i.state) for i in preview.extraction_pending_supplements] == [
            ("Supp_Table_1.xlsx", "waiting"),
        ]

    # 2) Curation review session header + batch detail surface live and extraction-time pending.
    flow_id = uuid4()
    review_session_id = uuid4()
    with SessionLocal.begin() as db:
        db.add(
            CurationFlow(
                id=flow_id,
                user_id=owner_id,
                name=f"{PREFIX}flow-{flow_id}",
                flow_definition={"version": "1.0", "entry_node_id": "n1", "nodes": [], "edges": []},
            )
        )
        db.add(
            ReviewSessionModel(
                id=review_session_id,
                status=CurationSessionStatus.NEW,
                adapter_key="gene",
                document_id=paper.id,
                flow_run_id=str(batch_id),
                created_by_id=auth_sub,
                prepared_at=datetime.now(timezone.utc),
            )
        )
        batch = Batch(
            id=batch_id,
            user_id=owner_id,
            flow_id=flow_id,
            status=BatchStatus.COMPLETED,
            total_documents=1,
            completed_documents=1,
            failed_documents=0,
        )
        db.add(batch)
        db.flush()
        db.add(
            BatchDocument(
                batch_id=batch_id,
                document_id=paper.id,
                position=0,
                status=BatchDocumentStatus.COMPLETED,
                review_session_ids=[str(review_session_id)],
                result_files=[],
            )
        )

    try:
        with SessionLocal() as db:
            persisted_batch = db.get(Batch, batch_id)
            assert persisted_batch is not None
            response = BatchService(db).batch_to_response(persisted_batch, flow_name="Test Flow")
            assert len(response.documents) == 1
            assert response.documents[0].pending_supplements == []
            assert [(i.display_name, i.state) for i in response.documents[0].extraction_pending_supplements] == [
                ("Supp_Table_1.xlsx", "waiting"),
            ]

            review_row = db.get(ReviewSessionModel, review_session_id)
            assert review_row is not None
            doc_map = _load_documents(db, [paper.id])
            user_map = _load_users(db, [auth_sub])
            detail = _session_detail(db, review_row, doc_map, user_map)
            assert detail.document.pending_supplements == []

        # 3) Batch SSE snapshot encodes nonempty extraction_pending_supplements without TypeError.
        snapshot = batch_streaming.read_snapshot(batch_id, owner_id, batch_streaming.Snapshot())
        assert any("Supp_Table_1.xlsx" in event for event in snapshot.events)
        assert any('"type": "BATCH_COMPLETE"' in event for event in snapshot.events)
    finally:
        with SessionLocal.begin() as db:
            db.execute(delete(BatchDocument).where(BatchDocument.batch_id == batch_id))
            db.execute(delete(Batch).where(Batch.id == batch_id))
            db.execute(delete(ReviewSessionModel).where(ReviewSessionModel.id == review_session_id))
            db.execute(delete(CurationFlow).where(CurationFlow.id == flow_id))


def test_review_session_hides_pending_supplements_of_foreign_owned_paper(owner):
    owner_id, auth_sub = owner
    other_auth_sub = f"foreign-reviewer-{uuid4()}"
    with SessionLocal.begin() as db:
        ensure_test_pdf_owner(db, auth_sub=other_auth_sub)
    paper = _make_paper(owner_id)
    foreign_session_id = uuid4()

    with SessionLocal.begin() as db:
        db.add(
            PdfProcessingJob(
                document_id=paper.id,
                user_id=owner_id,
                filename=paper.filename,
                status=PdfJobStatus.RUNNING.value,
                current_stage=job_service.WAITING_FOR_SUPPLEMENTS_STAGE,
                progress_percentage=20,
                message="Waiting for ABC",
                cancel_requested=False,
                metadata_json={
                    job_service.JOB_KIND_KEY: job_service.SUPPLEMENT_WAIT_JOB_KIND,
                    "supplements": [
                        {
                            "provider_file_id": "pf-secret",
                            "display_name": "Owner_Private_Supplement.xlsx",
                            "state": "waiting",
                            "file_id": None,
                        },
                    ],
                },
            )
        )
        db.add(
            ReviewSessionModel(
                id=foreign_session_id,
                status=CurationSessionStatus.NEW,
                adapter_key="gene",
                document_id=paper.id,
                created_by_id=other_auth_sub,
                prepared_at=datetime.now(timezone.utc),
            )
        )

    with SessionLocal() as db:
        review_row = db.get(ReviewSessionModel, foreign_session_id)
        assert review_row is not None
        doc_map = _load_documents(db, [paper.id])
        user_map = _load_users(db, [auth_sub, other_auth_sub])
        detail = _session_detail(db, review_row, doc_map, user_map)
        assert detail.document.pending_supplements == []


def test_scope_lock_snapshot_cancelled_row_exclusion_local_pdfx_and_mixed_restart_recovery(owner):
    owner_id, auth_sub = owner
    paper = _make_paper(owner_id)
    local_file_id = uuid4()

    # 1) local_pdfx job surfaces immediately before PDFDocumentFile row exists, and deduplicates once inserted.
    with SessionLocal.begin() as db:
        db.add(
            PdfProcessingJob(
                document_id=paper.id,
                user_id=owner_id,
                filename=paper.filename,
                status=PdfJobStatus.RUNNING.value,
                current_stage="pdf_extraction",
                progress_percentage=10,
                message="Parsing uploaded supplement",
                cancel_requested=False,
                metadata_json={
                    job_service.JOB_KIND_KEY: job_service.SUPPLEMENT_ADD_JOB_KIND,
                    "upload_mode": "local_pdfx",
                    "supplements": [
                        {
                            "provider_file_id": None,
                            "display_name": "Manual_Supp.pdf",
                            "state": "adding",
                            "file_id": str(local_file_id),
                        },
                    ],
                },
            )
        )
    with SessionLocal() as db:
        items = pending_supplements_for_document(db, paper.id)
        assert [(i.display_name, i.state) for i in items] == [("Manual_Supp.pdf", "adding")]
        assert items[0].pending_key is not None

    with SessionLocal.begin() as db:
        db.add(
            PDFDocumentFile(
                id=local_file_id,
                document_id=paper.id,
                role=FILE_ROLE_SUPPLEMENT,
                display_name="Manual_Supp.pdf",
                status=FILE_STATUS_PENDING,
                tab_order=1,
                display_mode=DISPLAY_MODE_TEXT,
                file_path=f"owner/{paper.id}/{local_file_id}.pdf",
                file_hash="c" * 64,
                file_size=123,
            )
        )
    with SessionLocal() as db:
        items = pending_supplements_for_document(db, paper.id)
        assert [(i.display_name, i.state) for i in items] == [("Manual_Supp.pdf", "adding")]

    # 2) Cancelling the job excludes both the job and its pending PDFDocumentFile row.
    with SessionLocal.begin() as db:
        db.execute(
            update(PdfProcessingJob)
            .where(PdfProcessingJob.document_id == paper.id)
            .values(cancel_requested=True)
        )
    with SessionLocal() as db:
        assert pending_supplements_for_document(db, paper.id) == []

    # 3) Scope-lock snapshot preserves supplements that finish mid-run AND preserves explicit empty.
    captured_pending = [
        PendingSupplementRef(
            pending_key=pending_key_for_provider_file(paper.id, "pf-midrun"),
            display_name="Finished_Midrun.xlsx",
            state="waiting",
            pause_reason=None,
        )
    ]
    with pending_supplements_snapshot_scope(paper.id, captured_pending):
        with SessionLocal.begin() as db:
            saved_with_pending = persist_extraction_result(
                CurationExtractionPersistenceRequest(
                    document_id=str(paper.id),
                    adapter_key="gene",
                    agent_key="gene_extractor",
                    source_kind=CurationExtractionSourceKind.FLOW,
                    origin_session_id=f"batch-s-{uuid4()}",
                    user_id=auth_sub,
                    candidate_count=1,
                    payload_json={"items": []},
                    metadata={},
                    files_read_unrecorded=True,
                ),
                db=db,
            )
            assert [
                i["display_name"]
                for i in saved_with_pending.extraction_result.metadata[PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY]
            ] == ["Finished_Midrun.xlsx"]

    # Explicit empty scope ignores any supplement that became pending later during execution.
    with SessionLocal.begin() as db:
        db.execute(
            update(PdfProcessingJob)
            .where(PdfProcessingJob.document_id == paper.id)
            .values(cancel_requested=False)
        )
    with pending_supplements_snapshot_scope(paper.id, []):
        with SessionLocal.begin() as db:
            saved_empty = persist_extraction_result(
                CurationExtractionPersistenceRequest(
                    document_id=str(paper.id),
                    adapter_key="gene",
                    agent_key="gene_extractor",
                    source_kind=CurationExtractionSourceKind.FLOW,
                    origin_session_id=f"batch-e-{uuid4()}",
                    user_id=auth_sub,
                    candidate_count=1,
                    payload_json={"items": []},
                    metadata={},
                    files_read_unrecorded=True,
                ),
                db=db,
            )
            assert PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY not in saved_empty.extraction_result.metadata

    # 4) Stale recovery during adding_supplements with a waiting sibling pauses cleanly instead of failing.
    with SessionLocal.begin() as db:
        db.execute(delete(PdfProcessingJob).where(PdfProcessingJob.document_id == paper.id))
        mixed_job = PdfProcessingJob(
            document_id=paper.id,
            user_id=owner_id,
            filename=paper.filename,
            status=PdfJobStatus.RUNNING.value,
            current_stage=job_service.ADDING_SUPPLEMENTS_STAGE,
            progress_percentage=50,
            message="Adding supplements",
            cancel_requested=False,
            updated_at=datetime.now(timezone.utc) - timedelta(hours=2),
            metadata_json={
                job_service.JOB_KIND_KEY: job_service.SUPPLEMENT_ADD_JOB_KIND,
                "selection_checksums": {
                    "pf-a": {"md5": "a", "converted_md5": "ca"},
                    "pf-b": {"md5": "b", "converted_md5": None},
                },
                "supplements": [
                    {"provider_file_id": "pf-a", "display_name": "S1.xlsx", "state": "adding", "file_id": None},
                    {"provider_file_id": "pf-b", "display_name": "S2.pdf", "state": "waiting", "file_id": None},
                ],
            },
        )
        db.add(mixed_job)
        db.flush()
        reconciled = job_service._reconcile_stale_job(
            db,
            mixed_job,
            stale_after_seconds=600,
            now=datetime.now(timezone.utc),
        )
        assert reconciled is True
        assert mixed_job.status == PdfJobStatus.PAUSED.value
        assert mixed_job.current_stage == job_service.WAITING_FOR_SUPPLEMENTS_STAGE
        assert mixed_job.metadata_json["pause_reason"] == "backend_restart"
        states = {e["provider_file_id"]: e["state"] for e in mixed_job.metadata_json["supplements"]}
        assert states == {"pf-a": "queued", "pf-b": "waiting"}

    # 5) Lossless pending_key deduplication keeps distinct same-named files and collapses state changes.
    k1 = pending_key_for_provider_file(paper.id, "pf-same-1")
    k2 = pending_key_for_provider_file(paper.id, "pf-same-2")
    k_unnamed = pending_key_for_provider_file(paper.id, "pf-unnamed")
    merged = collect_extraction_pending_supplements([
        {
            PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY: [
                {"pending_key": k1, "display_name": "S1.xlsx", "state": "waiting", "pause_reason": None},
                {"pending_key": k2, "display_name": "S1.xlsx", "state": "waiting", "pause_reason": None},
                {"pending_key": k_unnamed, "display_name": None, "state": "waiting", "pause_reason": None},
            ]
        },
        {
            PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY: [
                {"pending_key": k_unnamed, "display_name": None, "state": "adding", "pause_reason": None},
            ]
        },
    ])
    assert len(merged) == 3
    assert [m.pending_key for m in merged] == [k1, k2, k_unnamed]
