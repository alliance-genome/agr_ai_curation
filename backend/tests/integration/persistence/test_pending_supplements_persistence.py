"""Persistence tests for pending-supplement metadata across all four curator surfaces."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
import asyncio

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, select, update

from src.api.chat_common import _persist_extraction_candidates, ExtractionEnvelopeCandidate
from src.api.chat_execute_flow import _prepare_execute_flow_turn
from src.api.pdf_viewer import list_document_files
from src.lib.batch import streaming as batch_streaming
from src.lib.batch.service import BatchService
from src.lib.chat_history_repository import ChatHistoryRepository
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
    filter_pending_supplements_read_in_files,
    pending_key_for_provider_file,
    pending_supplements_for_document,
)
from src.lib.document_files.readable import (
    SelectedFilesScope,
    pending_supplements_snapshot_scope,
)
from src.lib.document_sources import supplement_add
from src.schemas.viewer_files import PendingSupplementRef
from src.lib.pdf_jobs import service as job_service
from src.models.sql.chat_session import ChatSession
from src.models.sql.curation_flow import CurationFlow
from src.models.sql.batch import Batch, BatchDocument, BatchDocumentStatus, BatchStatus
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import (
    DISPLAY_MODE_TEXT,
    FILE_ROLE_SUPPLEMENT,
    FILE_STATUS_FAILED,
    FILE_STATUS_PENDING,
    FILE_STATUS_READY,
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
            db.execute(delete(ChatSession).where(ChatSession.user_auth_sub == auth_sub))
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
            PDFDocumentFile(
                id=uuid4(),
                document_id=paper.id,
                role=FILE_ROLE_SUPPLEMENT,
                display_name="Owner_Pending_Row.pdf",
                status=FILE_STATUS_PENDING,
                tab_order=1,
                display_mode=DISPLAY_MODE_TEXT,
                file_path=f"owner/{paper.id}/owner-pending-row.pdf",
                file_hash="d" * 64,
                file_size=123,
                source_provider_source_file_id="pf-secret-row",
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
        assert all(
            not (f.role == FILE_ROLE_SUPPLEMENT and f.status == FILE_STATUS_PENDING)
            for f in detail.document.files
        )
        assert all(f.display_name != "Owner_Pending_Row.pdf" for f in detail.document.files)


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

    # 4) Stale recovery during adding_supplements with a waiting sibling pauses cleanly,
    #    excludes the stale mixed job from pending metadata beforehand, marks the interrupted
    #    pending PDFDocumentFile row failed, and allows resume preparation to reclaim it
    #    instead of skipping as already_in_paper.
    interrupted_file_id = uuid4()
    with SessionLocal.begin() as db:
        db.execute(delete(PdfProcessingJob).where(PdfProcessingJob.document_id == paper.id))
        db.execute(
            delete(PDFDocumentFile).where(
                PDFDocumentFile.document_id == paper.id,
                PDFDocumentFile.role == FILE_ROLE_SUPPLEMENT,
            )
        )
        db.add(
            PDFDocumentFile(
                id=interrupted_file_id,
                document_id=paper.id,
                role=FILE_ROLE_SUPPLEMENT,
                display_name="S1.xlsx",
                status=FILE_STATUS_PENDING,
                tab_order=1,
                display_mode=DISPLAY_MODE_TEXT,
                file_path=f"{auth_sub}/{paper.id}/{interrupted_file_id}.md",
                file_hash="e" * 64,
                file_size=100,
                source_provider_source_file_id="pf-a",
            )
        )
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

        # Before stale reconciliation runs, the stale mixed job is inactive in BOTH outline and pending metadata.
        assert job_service.supplement_wait_active(db, paper.id) is False
        assert pending_supplements_for_document(db, paper.id) == []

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
        interrupted_row = db.get(PDFDocumentFile, interrupted_file_id)
        assert interrupted_row is not None
        assert interrupted_row.status == FILE_STATUS_FAILED

    # Preparing the paper for resume reclaims the failed leftover and no longer sees pf-a as already in paper.
    prepared_paper = asyncio.run(supplement_add._prepare_paper_for_add(paper.id, owner_id))
    assert "pf-a" not in prepared_paper.live_provider_file_ids
    with SessionLocal() as db:
        assert db.get(PDFDocumentFile, interrupted_file_id) is None

    # 5) Lossless pending_key deduplication keeps distinct same-named files, ignores keyless
    #    entries, and collapses state changes.
    k1 = pending_key_for_provider_file(paper.id, "pf-same-1")
    k2 = pending_key_for_provider_file(paper.id, "pf-same-2")
    k_unnamed = pending_key_for_provider_file(paper.id, "pf-unnamed")
    merged = collect_extraction_pending_supplements([
        {
            PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY: [
                {"pending_key": k1, "display_name": "S1.xlsx", "state": "waiting", "pause_reason": None},
                {"pending_key": k2, "display_name": "S1.xlsx", "state": "waiting", "pause_reason": None},
                {"display_name": "Keyless_Ignored.xlsx", "state": "waiting", "pause_reason": None},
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


def test_round2_guards_attempt_token_duplicate_names_flow_pin_and_deferred_snapshot(owner):
    owner_id, auth_sub = owner
    paper = _make_paper(owner_id)

    # 1) verify_supplement_attempt_in_session rejects stale attempt tokens and cancel_requested under lock.
    job_id = uuid4()
    with SessionLocal.begin() as db:
        db.add(
            PdfProcessingJob(
                id=job_id,
                document_id=paper.id,
                user_id=owner_id,
                filename=paper.filename,
                status=PdfJobStatus.RUNNING.value,
                current_stage=job_service.ADDING_SUPPLEMENTS_STAGE,
                progress_percentage=25,
                message="Adding",
                cancel_requested=False,
                metadata_json={
                    job_service.JOB_KIND_KEY: job_service.SUPPLEMENT_WAIT_JOB_KIND,
                    "wait_attempt": "attempt-new",
                    "supplements": [
                        {"provider_file_id": "pf-1", "display_name": "Table.xlsx", "state": "waiting", "file_id": None},
                    ],
                },
            )
        )

    with SessionLocal.begin() as db:
        tok_new = job_service.wait_attempt.set("attempt-new")
        try:
            job_service.verify_supplement_attempt_in_session(
                db, job_id=job_id, document_id=paper.id
            )
        finally:
            job_service.wait_attempt.reset(tok_new)

        tok_old = job_service.wait_attempt.set("attempt-old")
        try:
            with pytest.raises(job_service.WaitAttemptEnded):
                job_service.verify_supplement_attempt_in_session(
                    db, job_id=job_id, document_id=paper.id
                )
        finally:
            job_service.wait_attempt.reset(tok_old)

        db.execute(
            update(PdfProcessingJob)
            .where(PdfProcessingJob.id == job_id)
            .values(cancel_requested=True)
        )
        tok_cancel = job_service.wait_attempt.set("attempt-new")
        try:
            with pytest.raises(job_service.PDFCancellationError):
                job_service.verify_supplement_attempt_in_session(
                    db, job_id=job_id, document_id=paper.id
                )
        finally:
            job_service.wait_attempt.reset(tok_cancel)

    # Re-enable job for flow-turn snapshot & scope-pin checks.
    with SessionLocal.begin() as db:
        db.execute(
            update(PdfProcessingJob)
            .where(PdfProcessingJob.id == job_id)
            .values(cancel_requested=False)
        )
        flow = CurationFlow(
            user_id=owner_id,
            name="Pin Scope Test Flow",
            flow_definition={"version": "1.0", "entry_node_id": "n1", "nodes": [], "edges": []},
            execution_count=0,
        )
        db.add(flow)
        db.flush()
        flow_id = flow.id

    # 2) _prepare_execute_flow_turn carries pending_supplements on newly created turns AND
    #    pins SelectedFilesScope to currently ready files without mutating saved Reading prefs.
    with SessionLocal() as db:
        flow_row = db.get(CurationFlow, flow_id)
        assert flow_row is not None
        repo = ChatHistoryRepository(db)
        prepared = _prepare_execute_flow_turn(
            db=db,
            repository=repo,
            flow=flow_row,
            session_id=f"flow-sess-{uuid4()}",
            user_id=auth_sub,
            user_message="Run flow",
            requested_turn_id=None,
            active_document_id=paper.id,
            flow_document_id=paper.id,
        )
        assert prepared.pending_supplements is not None
        assert [p.display_name for p in prepared.pending_supplements] == ["Table.xlsx"]
        assert isinstance(prepared.reading_scope, SelectedFilesScope)
        assert prepared.reading_scope.document_id == str(paper.id)
        assert len(prepared.reading_scope.file_ids) == 1
        session_row = db.scalars(
            select(ChatSession).where(ChatSession.user_auth_sub == auth_sub)
        ).first()
        assert session_row is not None
        assert session_row.reading_customized is False

    # 3) Deferred _persist_extraction_candidates preserves passed pending_supplements outside any ContextVar.
    captured_pending = [
        PendingSupplementRef(
            pending_key=pending_key_for_provider_file(paper.id, "pf-deferred"),
            display_name="Deferred_Supp.xlsx",
            state="waiting",
            pause_reason=None,
        )
    ]
    deferred_session_id = f"deferred-sess-{uuid4()}"
    with SessionLocal.begin() as db:
        _persist_extraction_candidates(
            candidates=[
                ExtractionEnvelopeCandidate(
                    adapter_key="gene",
                    agent_key="gene_extractor",
                    candidate_count=1,
                    payload_json={"items": []},
                    metadata={},
                    files_read_unrecorded=True,
                )
            ],
            document_id=str(paper.id),
            user_id=auth_sub,
            session_id=deferred_session_id,
            trace_id=None,
            source_kind=CurationExtractionSourceKind.CHAT,
            pending_supplements=captured_pending,
            db=db,
        )
    with SessionLocal() as db:
        rec = db.scalars(
            select(CurationExtractionResultRecord).where(
                CurationExtractionResultRecord.origin_session_id == deferred_session_id
            )
        ).first()
        assert rec is not None
        assert [
            item["display_name"]
            for item in (rec.extraction_metadata or {}).get(PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY, [])
        ] == ["Deferred_Supp.xlsx"]

    # 4) Duplicate-named supplements: reading ready Table.xlsx (pf-ready) does NOT hide
    #    still-pending Table.xlsx (pf-still-pending), while reading pf-ready DOES remove pf-ready.
    ready_dup_id = uuid4()
    with SessionLocal.begin() as db:
        db.add(
            PDFDocumentFile(
                id=ready_dup_id,
                document_id=paper.id,
                role=FILE_ROLE_SUPPLEMENT,
                display_name="Table.xlsx",
                status=FILE_STATUS_READY,
                tab_order=1,
                display_mode=DISPLAY_MODE_TEXT,
                file_path=f"owner/{paper.id}/{ready_dup_id}.md",
                file_hash="f" * 64,
                file_size=50,
                source_provider_source_file_id="pf-ready",
            )
        )
    pending_dup_still = PendingSupplementRef(
        pending_key=pending_key_for_provider_file(paper.id, "pf-still-pending"),
        display_name="Table.xlsx",
        state="waiting",
        pause_reason=None,
    )
    pending_dup_read = PendingSupplementRef(
        pending_key=pending_key_for_provider_file(paper.id, "pf-ready"),
        display_name="Table.xlsx",
        state="waiting",
        pause_reason=None,
    )
    with SessionLocal() as db:
        filtered = filter_pending_supplements_read_in_files(
            db,
            paper.id,
            [pending_dup_still, pending_dup_read],
            [{"role": FILE_ROLE_SUPPLEMENT, "file_id": str(ready_dup_id), "file_name": "Table.xlsx"}],
        )
        assert [item.pending_key for item in filtered] == [pending_dup_still.pending_key]

    # 5) Removing a previously read provider file preserves read history via persisted read keys.
    from src.lib.document_files.pending_supplements import (
        READ_SUPPLEMENT_PENDING_KEYS_KEY,
        collect_read_supplement_pending_keys,
        read_supplement_pending_keys_for_files,
    )

    with SessionLocal() as db:
        persisted_keys = read_supplement_pending_keys_for_files(
            db,
            paper.id,
            [{"role": FILE_ROLE_SUPPLEMENT, "file_id": str(ready_dup_id), "file_name": "Table.xlsx"}],
        )
        assert pending_dup_read.pending_key in persisted_keys
    with SessionLocal.begin() as db:
        db.execute(delete(PDFDocumentFile).where(PDFDocumentFile.id == ready_dup_id))
    with SessionLocal() as db:
        assert db.get(PDFDocumentFile, ready_dup_id) is None
        filtered_after_delete = filter_pending_supplements_read_in_files(
            db,
            paper.id,
            [pending_dup_still, pending_dup_read],
            [{"role": FILE_ROLE_SUPPLEMENT, "file_id": str(ready_dup_id), "file_name": "Table.xlsx"}],
            extra_read_keys=collect_read_supplement_pending_keys(
                [{READ_SUPPLEMENT_PENDING_KEYS_KEY: persisted_keys}]
            ),
        )
        assert [item.pending_key for item in filtered_after_delete] == [pending_dup_still.pending_key]

    # 6) Expiry reconciliation during adding_supplements marks interrupted pending row failed
    #    before completing the expired job so capacity/re-add are never stranded.
    expired_file_id = uuid4()
    with SessionLocal.begin() as db:
        db.execute(delete(PdfProcessingJob).where(PdfProcessingJob.document_id == paper.id))
        db.add(
            PDFDocumentFile(
                id=expired_file_id,
                document_id=paper.id,
                role=FILE_ROLE_SUPPLEMENT,
                display_name="Expired_Add.xlsx",
                status=FILE_STATUS_PENDING,
                tab_order=2,
                display_mode=DISPLAY_MODE_TEXT,
                file_path=f"{auth_sub}/{paper.id}/{expired_file_id}.md",
                file_hash="9" * 64,
                file_size=80,
                source_provider_source_file_id="pf-exp-a",
            )
        )
        expired_job = PdfProcessingJob(
            document_id=paper.id,
            user_id=owner_id,
            filename=paper.filename,
            status=PdfJobStatus.RUNNING.value,
            current_stage=job_service.ADDING_SUPPLEMENTS_STAGE,
            progress_percentage=50,
            message="Adding",
            cancel_requested=False,
            created_at=datetime.now(timezone.utc) - timedelta(days=3),
            updated_at=datetime.now(timezone.utc) - timedelta(hours=2),
            metadata_json={
                job_service.JOB_KIND_KEY: job_service.SUPPLEMENT_ADD_JOB_KIND,
                "supplements": [
                    {"provider_file_id": "pf-exp-a", "display_name": "Expired_Add.xlsx", "state": "adding", "file_id": None},
                    {"provider_file_id": "pf-exp-b", "display_name": "Expired_Wait.pdf", "state": "waiting", "file_id": None},
                ],
            },
        )
        db.add(expired_job)
        db.flush()
        reconciled_expired = job_service._reconcile_stale_job(
            db,
            expired_job,
            stale_after_seconds=600,
            now=datetime.now(timezone.utc),
        )
        assert reconciled_expired is True
        assert expired_job.status == PdfJobStatus.COMPLETED.value
        expired_row = db.get(PDFDocumentFile, expired_file_id)
        assert expired_row is not None
        assert expired_row.status == FILE_STATUS_FAILED

    # 7) Flow preparation race: S1 completes ready BETWEEN reading pending and reading ready
    #    while S2 stays pending -> S1 is included in SelectedFilesScope and ONLY S2 is warned!
    #    Also retrying an interrupted flow after clearing Reading restores its saved scope,
    #    and retrying against a different paper is rejected with HTTP 400.
    from fastapi import HTTPException
    from src.lib.document_files import pending_supplements as pending_mod

    race_paper = _make_paper(owner_id)
    other_paper = _make_paper(owner_id)
    s1_file_id = uuid4()
    with SessionLocal.begin() as db:
        db.add(
            PdfProcessingJob(
                document_id=race_paper.id,
                user_id=owner_id,
                filename=race_paper.filename,
                status=PdfJobStatus.RUNNING.value,
                current_stage=job_service.WAITING_FOR_SUPPLEMENTS_STAGE,
                progress_percentage=40,
                message="Waiting",
                cancel_requested=False,
                metadata_json={
                    job_service.JOB_KIND_KEY: job_service.SUPPLEMENT_WAIT_JOB_KIND,
                    "supplements": [
                        {"provider_file_id": "pf-race-1", "display_name": "S1.xlsx", "state": "adding", "file_id": None},
                        {"provider_file_id": "pf-race-2", "display_name": "S2.pdf", "state": "waiting", "file_id": None},
                    ],
                },
            )
        )

    orig_pending_for_doc = pending_mod.pending_supplements_for_document

    def _complete_s1_between_reads(session, document_id, *, now=None):
        items = orig_pending_for_doc(session, document_id, now=now)
        if document_id == race_paper.id:
            with SessionLocal.begin() as side_db:
                side_db.add(
                    PDFDocumentFile(
                        id=s1_file_id,
                        document_id=race_paper.id,
                        role=FILE_ROLE_SUPPLEMENT,
                        display_name="S1.xlsx",
                        status=FILE_STATUS_READY,
                        tab_order=1,
                        display_mode=DISPLAY_MODE_TEXT,
                        file_path=f"{auth_sub}/{race_paper.id}/{s1_file_id}.md",
                        file_hash="7" * 64,
                        file_size=40,
                        source_provider_source_file_id="pf-race-1",
                    )
                )
        return items

    race_session_id = f"race-flow-{uuid4()}"
    race_turn_id = f"turn-{uuid4().hex[:8]}"
    pending_mod.pending_supplements_for_document = _complete_s1_between_reads
    try:
        with SessionLocal() as db:
            flow_row = db.get(CurationFlow, flow_id)
            assert flow_row is not None
            repo = ChatHistoryRepository(db)
            prepared_race = _prepare_execute_flow_turn(
                db=db,
                repository=repo,
                flow=flow_row,
                session_id=race_session_id,
                user_id=auth_sub,
                user_message="Run race flow",
                requested_turn_id=race_turn_id,
                active_document_id=race_paper.id,
                flow_document_id=race_paper.id,
            )
            assert isinstance(prepared_race.reading_scope, SelectedFilesScope)
            assert str(s1_file_id) in prepared_race.reading_scope.file_ids
            assert [p.display_name for p in (prepared_race.pending_supplements or ())] == ["S2.pdf"]
    finally:
        pending_mod.pending_supplements_for_document = orig_pending_for_doc

    # Clear the curator's mutable Reading selection to empty [], then retry the interrupted turn:
    # it must restore the original pinned scope & pending snapshot instead of failing with 400!
    with SessionLocal.begin() as db:
        db.execute(
            update(ChatSession)
            .where(ChatSession.session_id == race_session_id)
            .values(
                reading_customized=True,
                reading_document_id=race_paper.id,
                reading_file_ids=[],
            )
        )
    with SessionLocal() as db:
        flow_row = db.get(CurationFlow, flow_id)
        assert flow_row is not None
        repo = ChatHistoryRepository(db)
        retried = _prepare_execute_flow_turn(
            db=db,
            repository=repo,
            flow=flow_row,
            session_id=race_session_id,
            user_id=auth_sub,
            user_message="Run race flow",
            requested_turn_id=race_turn_id,
            active_document_id=race_paper.id,
            flow_document_id=race_paper.id,
        )
        assert isinstance(retried.reading_scope, SelectedFilesScope)
        assert str(s1_file_id) in retried.reading_scope.file_ids
        assert [p.display_name for p in (retried.pending_supplements or ())] == ["S2.pdf"]

        with pytest.raises(HTTPException) as mismatch_exc:
            _prepare_execute_flow_turn(
                db=db,
                repository=repo,
                flow=flow_row,
                session_id=race_session_id,
                user_id=auth_sub,
                user_message="Run race flow",
                requested_turn_id=race_turn_id,
                active_document_id=other_paper.id,
                flow_document_id=other_paper.id,
            )
        assert mismatch_exc.value.status_code == 400
