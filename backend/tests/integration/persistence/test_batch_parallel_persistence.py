"""Real PostgreSQL persistence tests for the parallel batch paper engine (KANBAN-2087)."""

from __future__ import annotations

import asyncio
import concurrent.futures
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, select, text

from src.lib.batch import processor
from src.lib.batch.cancellation import current_document
from src.lib.batch.service import BatchService
from src.models.sql.batch import Batch, BatchDocument, BatchDocumentStatus, BatchStatus
from src.models.sql.curation_flow import CurationFlow
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import (
    DISPLAY_MODE_LOCAL_PDF,
    FILE_ROLE_MAIN,
    FILE_STATUS_READY,
    PDFDocument,
    PDFDocumentFile,
)
from src.models.sql.user import User
from src.schemas.batch import BatchDocumentInput


BACKEND_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module", autouse=True)
def migrated_database():
    alembic_config = Config(str(BACKEND_ROOT / "alembic.ini"))
    command.upgrade(alembic_config, "head")


@pytest.fixture
def parallel_batch_fixture():
    processor.reset_batch_paper_pool()
    suffix = uuid4().hex[:10]
    owner_sub = f"parallel-batch-owner-{suffix}"
    created_batch_ids: list[UUID] = []

    with SessionLocal() as db, db.begin():
        owner = User(
            auth_sub=owner_sub,
            email=f"{owner_sub}@example.org",
            display_name="Parallel Batch Owner",
        )
        db.add(owner)
        db.flush()

        flow = CurationFlow(
            user_id=owner.id,
            name=f"Parallel Persistence Flow {suffix}",
            flow_definition={"nodes": [], "edges": []},
        )
        db.add(flow)
        db.flush()

        papers: list[tuple[UUID, UUID]] = []
        for idx in range(5):
            doc = PDFDocument(
                id=uuid4(),
                filename=f"parallel-paper-{idx}-{suffix}.pdf",
                title=f"Parallel Paper {idx}",
                user_id=owner.id,
                status="completed",
                next_chunk_index=5,
            )
            db.add(doc)
            db.flush()
            main_file = PDFDocumentFile(
                id=uuid4(),
                document_id=doc.id,
                role=FILE_ROLE_MAIN,
                display_name=doc.filename,
                status=FILE_STATUS_READY,
                tab_order=0,
                display_mode=DISPLAY_MODE_LOCAL_PDF,
                file_path=f"/tmp/{suffix}-paper-{idx}.pdf",
                file_hash=f"{suffix}{idx:02d}".ljust(64, "a")[:64],
                file_size=512,
                page_count=2,
                chunk_index_start=0,
                chunk_index_end=4,
                chunk_count=5,
            )
            db.add(main_file)
            db.flush()
            papers.append((doc.id, main_file.id))

        owner_id = owner.id
        flow_id = flow.id

    try:
        yield SimpleNamespace(
            owner_id=owner_id,
            owner_sub=owner_sub,
            flow_id=flow_id,
            papers=papers,
            created_batch_ids=created_batch_ids,
        )
    finally:
        processor.reset_batch_paper_pool()
        with SessionLocal() as db, db.begin():
            if created_batch_ids:
                db.execute(delete(Batch).where(Batch.id.in_(created_batch_ids)))
            db.execute(delete(CurationFlow).where(CurationFlow.id == flow_id))
            doc_ids = [doc_id for doc_id, _ in papers]
            db.execute(delete(PDFDocumentFile).where(PDFDocumentFile.document_id.in_(doc_ids)))
            db.execute(delete(PDFDocument).where(PDFDocument.id.in_(doc_ids)))
            db.execute(delete(User).where(User.id == owner_id))


def _create_persisted_batch(
    fixture,
    doc_inputs: list[BatchDocumentInput],
) -> UUID:
    with SessionLocal() as db:
        batch = BatchService(db).create_batch(
            user_id=fixture.owner_id,
            flow_id=fixture.flow_id,
            documents=doc_inputs,
            active_group_ids=["GROUP_A"],
        )
        fixture.created_batch_ids.append(batch.id)
        return batch.id


def test_parallel_batch_persists_concurrent_papers_and_exact_counters(
    parallel_batch_fixture,
    monkeypatch,
) -> None:
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.2")
    monkeypatch.setattr(processor, "inaccessible_flow_agent_keys", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_a, **_kw: None),
    )

    p0, p1, p2, p3 = parallel_batch_fixture.papers[:4]
    batch_id = _create_persisted_batch(
        parallel_batch_fixture,
        [
            BatchDocumentInput(document_id=p0[0], selected_file_ids=[p0[1]]),
            BatchDocumentInput(document_id=p1[0], selected_file_ids=[p1[1]]),
            BatchDocumentInput(document_id=p2[0], selected_file_ids=[]),  # SKIPPED
            BatchDocumentInput(document_id=p3[0], selected_file_ids=[p3[1]]),
        ],
    )

    first_two = threading.Barrier(2)
    lock = threading.Lock()
    active = 0
    peak_active = 0
    entered_count = 0

    async def fake_execute_flow(*, document_id, **_kwargs):
        nonlocal active, peak_active, entered_count
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            entered_count += 1
            wait_for_pair = entered_count <= 2
        try:
            if wait_for_pair:
                await asyncio.to_thread(first_two.wait, 5.0)
            file_id = str(uuid4())
            return (
                [
                    {
                        "file_id": file_id,
                        "filename": f"{document_id}.json",
                        "download_url": f"/api/files/{file_id}/download",
                    }
                ],
                [],
                "complete",
                [],
                None,
                None,
            )
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)
    processor.process_batch_task(batch_id)

    assert peak_active == 2
    with SessionLocal() as db:
        batch = db.get(Batch, batch_id)
        assert batch is not None
        assert batch.status == BatchStatus.COMPLETED
        assert batch.total_documents == 4
        assert batch.completed_documents == 3
        assert batch.skipped_documents == 1
        assert batch.failed_documents == 0
        docs = db.scalars(
            select(BatchDocument)
            .where(BatchDocument.batch_id == batch_id)
            .order_by(BatchDocument.position)
        ).all()
        assert [d.status for d in docs] == [
            BatchDocumentStatus.COMPLETED,
            BatchDocumentStatus.COMPLETED,
            BatchDocumentStatus.SKIPPED,
            BatchDocumentStatus.COMPLETED,
        ]


def test_two_concurrent_batches_respect_process_wide_cap_in_postgres(
    parallel_batch_fixture,
    monkeypatch,
) -> None:
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.5")
    monkeypatch.setattr(processor, "inaccessible_flow_agent_keys", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_a, **_kw: None),
    )

    p0, p1, p2, p3 = parallel_batch_fixture.papers[:4]
    batch_a_id = _create_persisted_batch(
        parallel_batch_fixture,
        [
            BatchDocumentInput(document_id=p0[0], selected_file_ids=[p0[1]]),
            BatchDocumentInput(document_id=p1[0], selected_file_ids=[p1[1]]),
        ],
    )
    batch_b_id = _create_persisted_batch(
        parallel_batch_fixture,
        [
            BatchDocumentInput(document_id=p2[0], selected_file_ids=[p2[1]]),
            BatchDocumentInput(document_id=p3[0], selected_file_ids=[p3[1]]),
        ],
    )

    lock = threading.Lock()
    active = 0
    peak_active = 0

    async def fake_execute_flow(*, document_id, **_kwargs):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
        try:
            await asyncio.sleep(0.05)
            file_id = str(uuid4())
            return (
                [
                    {
                        "file_id": file_id,
                        "filename": f"{document_id}.json",
                        "download_url": f"/api/files/{file_id}/download",
                    }
                ],
                [],
                "complete",
                [],
                None,
                None,
            )
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as runners:
        fa = runners.submit(processor.process_batch_task, batch_a_id)
        fb = runners.submit(processor.process_batch_task, batch_b_id)
        fa.result(timeout=15)
        fb.result(timeout=15)

    assert peak_active == 2
    with SessionLocal() as db:
        for bid in (batch_a_id, batch_b_id):
            batch = db.get(Batch, bid)
            assert batch is not None
            assert batch.status == BatchStatus.COMPLETED
            assert batch.completed_documents == 2
            assert batch.failed_documents == 0


def test_parallel_batch_cancel_interrupts_all_in_flight_papers_in_postgres(
    parallel_batch_fixture,
    monkeypatch,
) -> None:
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.05")
    monkeypatch.setattr(processor, "inaccessible_flow_agent_keys", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_a, **_kw: None),
    )

    p0, p1, p2 = parallel_batch_fixture.papers[:3]
    batch_id = _create_persisted_batch(
        parallel_batch_fixture,
        [
            BatchDocumentInput(document_id=p0[0], selected_file_ids=[p0[1]]),
            BatchDocumentInput(document_id=p1[0], selected_file_ids=[p1[1]]),
            BatchDocumentInput(document_id=p2[0], selected_file_ids=[p2[1]]),
        ],
    )

    both_running = threading.Barrier(2)
    cancelled_docs: list[str] = []
    lock = threading.Lock()

    async def fake_execute_flow(*, document_id, **_kwargs):
        doc_cancel = current_document.get()
        assert doc_cancel is not None
        with doc_cancel.track_current_task():
            await asyncio.to_thread(both_running.wait, 5.0)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                with lock:
                    cancelled_docs.append(document_id)
                raise

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)

    def cancel_once_two_processing():
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with SessionLocal() as db:
                processing_count = sum(
                    d.status == BatchDocumentStatus.PROCESSING
                    for d in db.scalars(
                        select(BatchDocument).where(BatchDocument.batch_id == batch_id)
                    ).all()
                )
            if processing_count == 2:
                break
            time.sleep(0.02)
        with SessionLocal() as db:
            cancelled = BatchService(db).cancel_batch(batch_id, parallel_batch_fixture.owner_id)
            assert cancelled is not None
            assert cancelled.status == BatchStatus.CANCELLED

    canceller = threading.Thread(target=cancel_once_two_processing, daemon=True)
    canceller.start()
    processor.process_batch_task(batch_id)
    canceller.join(timeout=5.0)

    assert len(cancelled_docs) == 2
    with SessionLocal() as db:
        batch = db.get(Batch, batch_id)
        assert batch is not None
        assert batch.status == BatchStatus.CANCELLED
        assert batch.interrupted_documents == 2
        docs = db.scalars(
            select(BatchDocument)
            .where(BatchDocument.batch_id == batch_id)
            .order_by(BatchDocument.position)
        ).all()
        assert [d.status for d in docs] == [
            BatchDocumentStatus.INTERRUPTED,
            BatchDocumentStatus.INTERRUPTED,
            BatchDocumentStatus.PENDING,
        ]


def test_graceful_shutdown_releases_lease_for_immediate_restart_recovery_in_postgres(
    parallel_batch_fixture,
    monkeypatch,
) -> None:
    """Graceful shutdown must expire the owned lease so startup recovery reclaims
    immediately on a fast container restart without waiting for lease TTL."""
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.5")
    monkeypatch.setattr(processor, "inaccessible_flow_agent_keys", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_a, **_kw: None),
    )

    p0, p1, p2 = parallel_batch_fixture.papers[:3]
    batch_id = _create_persisted_batch(
        parallel_batch_fixture,
        [
            BatchDocumentInput(document_id=p0[0], selected_file_ids=[p0[1]]),
            BatchDocumentInput(document_id=p1[0], selected_file_ids=[p1[1]]),
            BatchDocumentInput(document_id=p2[0], selected_file_ids=[p2[1]]),
        ],
    )

    both_running = threading.Barrier(2)

    async def fake_execute_flow(*, document_id, **_kwargs):
        doc_cancel = current_document.get()
        assert doc_cancel is not None
        with doc_cancel.track_current_task():
            await asyncio.to_thread(both_running.wait, 5.0)
            await asyncio.Event().wait()

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)

    worker_thread = processor.start_batch_processing_thread(batch_id)
    assert worker_thread is not None

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with SessionLocal() as db:
            processing_count = sum(
                d.status == BatchDocumentStatus.PROCESSING
                for d in db.scalars(
                    select(BatchDocument).where(BatchDocument.batch_id == batch_id)
                ).all()
            )
        if processing_count == 2:
            break
        time.sleep(0.02)

    processor.shutdown_batch_paper_pool(wait=True)
    worker_thread.join(timeout=5.0)
    assert not worker_thread.is_alive()

    # Immediate restart recovery scan must find and reclaim the batch without waiting 120s.
    with SessionLocal() as db:
        service = BatchService(db)
        recoverable = set(service.list_recoverable_batch_ids())
        assert batch_id in recoverable
        reclaimed = service.claim_recoverable_batch(batch_id, uuid4(), 120)
        assert reclaimed is not None
        docs = db.scalars(
            select(BatchDocument)
            .where(BatchDocument.batch_id == batch_id)
            .order_by(BatchDocument.position)
        ).all()
        assert [d.status for d in docs] == [
            BatchDocumentStatus.INTERRUPTED,
            BatchDocumentStatus.INTERRUPTED,
            BatchDocumentStatus.PENDING,
        ]


@pytest.mark.parametrize("transfer", [False, True], ids=["owned", "replacement-owner"])
def test_shutdown_during_handoff_replay_releases_only_owned_lease_in_postgres(
    parallel_batch_fixture, monkeypatch, transfer,
) -> None:
    batch_id = _create_persisted_batch(
        parallel_batch_fixture,
        [
            BatchDocumentInput(document_id=doc_id, selected_file_ids=[file_id])
            for doc_id, file_id in parallel_batch_fixture.papers[:2]
        ],
    )
    with SessionLocal() as db, db.begin():
        batch = db.get(Batch, batch_id)
        assert batch is not None
        batch.send_to_curation = True
        for doc in batch.documents:
            doc.status = BatchDocumentStatus.COMPLETED
            doc.review_details = {"curation_handoff": {"status": "pending"}}
        first_doc_id = batch.documents[0].id

    signal = processor._BatchStopSignal(batch_id)
    next_owner = uuid4()
    release = Mock(wraps=processor._release_batch_lease_on_shutdown)
    report = Mock()

    def stop_during_replay(**_kwargs):
        signal.trigger_shutdown()
        if transfer:
            # Let another worker reclaim before the stopping worker attempts release.
            with SessionLocal() as db, db.begin():
                batch = db.get(Batch, batch_id)
                assert batch is not None
                batch.lease_expires_at = batch.lease_heartbeat_at
            with SessionLocal() as db:
                assert BatchService(db).claim_recoverable_batch(batch_id, next_owner, 120) is not None

    replay = Mock(side_effect=stop_during_replay)
    monkeypatch.setattr(processor, "_run_opt_in_handoff_for_completed_document", replay)
    monkeypatch.setattr(processor, "_release_batch_lease_on_shutdown", release)
    monkeypatch.setattr(processor, "report_runtime_exception", report)
    processor.process_batch_task(batch_id, _stop_signal=signal)

    replay.assert_called_once()
    assert replay.call_args.kwargs["batch_doc_id"] == first_doc_id
    release.assert_called_once()
    report.assert_not_called()
    with SessionLocal() as db:
        batch = db.get(Batch, batch_id)
        assert batch is not None
        assert batch.status == BatchStatus.RUNNING
        assert batch.completed_at is None
        assert batch.lease_owner == (next_owner if transfer else None)

    with SessionLocal() as db:
        service = BatchService(db)
        if transfer:
            assert batch_id not in service.list_recoverable_batch_ids()
            assert service.claim_recoverable_batch(batch_id, uuid4(), 120) is None
        else:
            assert batch_id in service.list_recoverable_batch_ids()
            reclaimed = service.claim_recoverable_batch(batch_id, next_owner, 120)
            assert reclaimed is not None
            assert reclaimed.lease_owner == next_owner
        assert db.scalar(select(Batch.lease_owner).where(Batch.id == batch_id)) == next_owner


def test_failed_shutdown_release_delays_restart_recovery_until_expiry_in_postgres(
    parallel_batch_fixture, monkeypatch,
) -> None:
    doc_id, file_id = parallel_batch_fixture.papers[0]
    batch_id = _create_persisted_batch(
        parallel_batch_fixture,
        [BatchDocumentInput(document_id=doc_id, selected_file_ids=[file_id])],
    )
    owner, next_owner = uuid4(), uuid4()
    with SessionLocal() as db:
        batch = BatchService(db).claim_recoverable_batch(batch_id, owner, 120)
        assert batch is not None
        original_expiry = batch.lease_expires_at

    capture = Mock()
    monkeypatch.setattr(processor, "report_runtime_exception", capture)
    with SessionLocal() as release_db:
        release_db.execute(text("SET TRANSACTION READ ONLY"))
        monkeypatch.setattr(processor, "SessionLocal", lambda: release_db)
        processor._release_batch_lease_on_shutdown(batch_id, owner)
    capture.assert_called_once()

    with SessionLocal() as db:
        service = BatchService(db)
        batch = db.get(Batch, batch_id)
        assert batch is not None
        assert batch.lease_owner == owner
        assert batch.lease_expires_at == original_expiry
        assert batch_id not in service.list_recoverable_batch_ids()
        assert service.claim_recoverable_batch(batch_id, next_owner, 120) is None

        # Move the persisted deadline into the past without sleeping for the TTL.
        batch.lease_expires_at = batch.lease_heartbeat_at
        db.commit()
        assert batch_id in service.list_recoverable_batch_ids()
        assert service.claim_recoverable_batch(batch_id, next_owner, 120) is not None
