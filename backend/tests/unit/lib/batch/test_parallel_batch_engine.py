"""Unit tests for the parallel batch paper engine (KANBAN-2087)."""

from __future__ import annotations

import asyncio
import concurrent.futures
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import logging
import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from src.lib.batch import processor
from src.lib.batch.cancellation import current_document
from src.lib.batch.service import BatchService
from src.lib.document_files.readable import SelectedFilesScope
from src.models.sql.batch import BatchDocumentStatus, BatchStatus


class _InMemoryBatchStore:
    """Thread-safe in-memory store for exercising isolated short-lived DB sessions."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.batches: dict[UUID, Any] = {}
        self.docs: dict[UUID, Any] = {}
        self.flows: dict[UUID, Any] = {}
        self.users: dict[int, Any] = {}
        self.active_sessions_by_thread: Counter[int] = Counter()

    def add_batch(
        self,
        *,
        doc_count: int = 3,
        skipped_positions: set[int] | None = None,
        user_id: int = 10,
    ) -> Any:
        skipped_positions = skipped_positions or set()
        batch_id = uuid4()
        flow_id = uuid4()
        flow = SimpleNamespace(
            id=flow_id,
            user_id=user_id,
            name=f"Parallel Flow {batch_id.hex[:6]}",
            flow_definition={"nodes": [], "edges": []},
        )
        user = SimpleNamespace(id=user_id, auth_sub=f"auth-sub-{user_id}")
        docs = []
        for position in range(doc_count):
            is_skipped = position in skipped_positions
            doc = SimpleNamespace(
                id=uuid4(),
                batch_id=batch_id,
                document_id=uuid4(),
                position=position,
                status=(
                    BatchDocumentStatus.SKIPPED
                    if is_skipped
                    else BatchDocumentStatus.PENDING
                ),
                selected_file_ids=[] if is_skipped else [str(uuid4())],
                selected_file_names={},
                files_read=None,
                skip_reason="No files selected" if is_skipped else None,
                result_files=None,
                output_status=None,
                output_branches=None,
                review_session_ids=None,
                review_details=None,
                processing_time_ms=None,
                processed_at=None,
                error_message=None,
            )
            docs.append(doc)
            self.docs[doc.id] = doc

        batch = SimpleNamespace(
            id=batch_id,
            user_id=user_id,
            flow_id=flow_id,
            status=BatchStatus.PENDING,
            total_documents=doc_count,
            completed_documents=0,
            failed_documents=0,
            skipped_documents=len(skipped_positions),
            review_pending_documents=0,
            review_exhausted_documents=0,
            interrupted_documents=0,
            active_group_ids=["GROUP_A"],
            lease_owner=None,
            lease_expires_at=None,
            started_at=None,
            completed_at=None,
            documents=docs,
        )
        self.batches[batch_id] = batch
        self.flows[flow_id] = flow
        self.users[user_id] = user
        return batch

    def open_session(self):
        store = self

        class _Query:
            def __init__(self, model: Any):
                self._model = model
                self._criteria: tuple[Any, ...] = ()

            def filter(self, *criteria: Any):
                self._criteria = criteria
                return self

            def first(self):
                with store.lock:
                    if self._model is processor.CurationFlow:
                        for criterion in self._criteria:
                            right = getattr(criterion, "right", None)
                            val = getattr(right, "value", None)
                            if val in store.flows:
                                return store.flows[val]
                        return next(iter(store.flows.values()), None)
                    if self._model is processor.User:
                        for criterion in self._criteria:
                            right = getattr(criterion, "right", None)
                            val = getattr(right, "value", None)
                            if val in store.users:
                                return store.users[val]
                        return next(iter(store.users.values()), None)
                    return None

        class _Session:
            def __init__(self):
                self.closed = False
                self.owner_thread = threading.get_ident()
                with store.lock:
                    store.active_sessions_by_thread[self.owner_thread] += 1

            def query(self, model: Any):
                return _Query(model)

            def get(self, model: Any, identifier: Any):
                with store.lock:
                    if model is processor.Batch:
                        return store.batches.get(identifier)
                    if model is processor.BatchDocument:
                        return store.docs.get(identifier)
                    return None

            def refresh(self, _obj: Any, **_kwargs: Any):
                return None

            def commit(self):
                return None

            def rollback(self):
                return None

            def close(self):
                if not self.closed:
                    self.closed = True
                    with store.lock:
                        store.active_sessions_by_thread[self.owner_thread] -= 1

        @contextmanager
        def _cm():
            session = _Session()
            try:
                yield session
            finally:
                session.close()

        return _cm()


@pytest.fixture
def runtime_capture(monkeypatch):
    capture = Mock()
    monkeypatch.setattr(processor, "report_runtime_exception", capture)
    return capture


@pytest.fixture
def in_memory_batch_env(monkeypatch):
    processor.reset_batch_paper_pool()
    store = _InMemoryBatchStore()
    completed_batches: list[UUID] = []
    released_leases: list[UUID] = []
    heartbeat_calls: list[UUID] = []
    heartbeat_result = {"allow": True}

    def claim(_service, batch_id, owner, _seconds):
        with store.lock:
            batch = store.batches.get(batch_id)
            if not batch or batch.status != BatchStatus.PENDING:
                return None
            batch.status = BatchStatus.RUNNING
            batch.lease_owner = owner
            batch.lease_expires_at = datetime.max.replace(tzinfo=timezone.utc)
            return batch

    def complete(_service, batch_id, owner):
        with store.lock:
            batch = store.batches.get(batch_id)
            if not batch or batch.status != BatchStatus.RUNNING or batch.lease_owner != owner:
                return False
            recompute(_service, batch)
            batch.status = BatchStatus.COMPLETED
            completed_batches.append(batch_id)
            return True

    def is_cancelled(_service, batch_id):
        with store.lock:
            batch = store.batches.get(batch_id)
            return batch is not None and batch.status == BatchStatus.CANCELLED

    def heartbeat(_service, batch_id, owner, _seconds):
        with store.lock:
            heartbeat_calls.append(batch_id)
            batch = store.batches.get(batch_id)
            if not heartbeat_result["allow"]:
                if batch is not None:
                    batch.lease_owner = uuid4()
                return False
            return (
                batch is not None
                and batch.status == BatchStatus.RUNNING
                and batch.lease_owner == owner
                and batch.lease_expires_at is not None
                and batch.lease_expires_at > datetime.now(timezone.utc)
            )

    def release_lease(_service, batch_id, owner):
        with store.lock:
            batch = store.batches.get(batch_id)
            if (
                batch is None
                or batch.status != BatchStatus.RUNNING
                or batch.lease_owner != owner
            ):
                return False
            batch.lease_owner = None
            batch.lease_expires_at = datetime.now(timezone.utc)
            released_leases.append(batch_id)
            return True

    def recompute(_service, batch):
        with store.lock:
            batch.completed_documents = sum(
                d.status == BatchDocumentStatus.COMPLETED for d in batch.documents
            )
            batch.failed_documents = sum(
                d.status == BatchDocumentStatus.FAILED for d in batch.documents
            )
            batch.skipped_documents = sum(
                d.status == BatchDocumentStatus.SKIPPED for d in batch.documents
            )
            batch.review_pending_documents = sum(
                d.status == BatchDocumentStatus.REVIEW_PENDING for d in batch.documents
            )
            batch.review_exhausted_documents = sum(
                d.status == BatchDocumentStatus.REVIEW_EXHAUSTED for d in batch.documents
            )
            batch.interrupted_documents = sum(
                d.status == BatchDocumentStatus.INTERRUPTED for d in batch.documents
            )

    def fake_resolve_scope(_db, _batch, batch_doc):
        return (
            "paper.pdf",
            SelectedFilesScope(
                str(batch_doc.document_id),
                frozenset(batch_doc.selected_file_ids),
            ),
        )

    monkeypatch.setattr(processor, "get_db_session", store.open_session)
    monkeypatch.setattr(BatchService, "claim_recoverable_batch", claim)
    monkeypatch.setattr(BatchService, "complete_running_batch", complete)
    monkeypatch.setattr(BatchService, "is_batch_cancelled", is_cancelled)
    monkeypatch.setattr(BatchService, "heartbeat_batch_lease", heartbeat)
    monkeypatch.setattr(BatchService, "release_batch_lease_for_recovery", release_lease)
    monkeypatch.setattr(BatchService, "recompute_batch_counters", recompute)
    monkeypatch.setattr(processor, "_resolve_batch_document_reading_scope", fake_resolve_scope)
    monkeypatch.setattr(processor, "_capture_document_pending_supplements", lambda *_a, **_kw: ())
    monkeypatch.setattr(processor, "inaccessible_flow_agent_keys", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_a, **_kw: None),
    )
    monkeypatch.setattr(
        "src.lib.validation_review.admission.create_scope",
        lambda *_a, **_kw: "scope-id",
    )

    yield SimpleNamespace(
        store=store,
        completed_batches=completed_batches,
        released_leases=released_leases,
        heartbeat_calls=heartbeat_calls,
        heartbeat_result=heartbeat_result,
    )
    processor.reset_batch_paper_pool()


def _ok_result(document_id: str):
    return (
        [
            {
                "file_id": "00000000-0000-0000-0000-000000000123",
                "filename": f"{document_id}.json",
                "download_url": f"/api/files/{document_id}/download",
            }
        ],
        [],
        "complete",
        [],
        None,
        None,
    )


def test_single_batch_runs_papers_in_parallel_and_logs_peak_threads(
    in_memory_batch_env,
    monkeypatch,
    caplog,
) -> None:
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "3")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.05")
    store = in_memory_batch_env.store
    batch = store.add_batch(doc_count=3)

    barrier = threading.Barrier(3)
    lock = threading.Lock()
    active = 0
    peak_active = 0
    worker_threads: set[str] = set()
    active_db_sessions_during_flow: list[int] = []

    async def fake_execute_flow(*, document_id, **_kwargs):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            worker_threads.add(threading.current_thread().name)
        with store.lock:
            active_db_sessions_during_flow.append(
                store.active_sessions_by_thread[threading.get_ident()]
            )
        try:
            await asyncio.to_thread(barrier.wait, 5.0)
            return _ok_result(document_id)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)
    caplog.set_level(logging.INFO, logger=processor.logger.name)

    processor.process_batch_task(batch.id)

    assert peak_active == 3
    assert len(worker_threads) == 3
    assert all(name.startswith("batch-paper") for name in worker_threads)
    # Each paper must release its own checkpoint sessions before running its flow.
    assert active_db_sessions_during_flow == [0, 0, 0]
    assert not any(store.active_sessions_by_thread.values())
    assert batch.status == BatchStatus.COMPLETED
    assert batch.completed_documents == 3
    assert batch.failed_documents == 0
    assert in_memory_batch_env.completed_batches == [batch.id]

    completion_logs = [
        record for record in caplog.records if "Batch completed:" in record.getMessage()
    ]
    assert len(completion_logs) == 1
    assert completion_logs[0].peak_threads >= 1
    assert completion_logs[0].max_parallel_papers == 3
    assert completion_logs[0].thread_count_source in {
        "proc_self_status",
        "python_threading_fallback",
    }

    doc_logs = [
        record for record in caplog.records if "Document completed:" in record.getMessage()
    ]
    assert len(doc_logs) == 3
    assert all(record.peak_threads >= 1 for record in doc_logs)
    assert all(
        record.thread_count_source in {"proc_self_status", "python_threading_fallback"}
        for record in doc_logs
    )


def test_single_code_path_with_max_parallel_one(in_memory_batch_env, monkeypatch) -> None:
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "1")
    batch = in_memory_batch_env.store.add_batch(doc_count=3)

    lock = threading.Lock()
    active = 0
    peak_active = 0
    worker_threads: set[str] = set()

    async def fake_execute_flow(*, document_id, **_kwargs):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            worker_threads.add(threading.current_thread().name)
        try:
            await asyncio.sleep(0.01)
            return _ok_result(document_id)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)
    processor.process_batch_task(batch.id)

    assert peak_active == 1
    assert len(worker_threads) == 1
    assert next(iter(worker_threads)).startswith("batch-paper")
    assert batch.status == BatchStatus.COMPLETED
    assert batch.completed_documents == 3


def test_process_wide_cap_enforced_across_two_concurrent_batches(
    in_memory_batch_env,
    monkeypatch,
) -> None:
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.5")
    batch_a = in_memory_batch_env.store.add_batch(doc_count=3, user_id=1)
    batch_b = in_memory_batch_env.store.add_batch(doc_count=3, user_id=2)

    lock = threading.Lock()
    active = 0
    peak_active = 0
    started_batches: list[str] = []

    async def fake_execute_flow(*, batch_id, document_id, **_kwargs):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            started_batches.append(batch_id)
        try:
            await asyncio.sleep(0.03)
            return _ok_result(document_id)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(processor.process_batch_task, batch_a.id)
        f_b = pool.submit(processor.process_batch_task, batch_b.id)
        f_a.result(timeout=10)
        f_b.result(timeout=10)

    # Combined active papers across BOTH batches never exceeded 2.
    assert peak_active == 2
    assert len(started_batches) == 6
    assert batch_a.status == BatchStatus.COMPLETED
    assert batch_b.status == BatchStatus.COMPLETED
    assert batch_a.completed_documents == 3
    assert batch_b.completed_documents == 3


def test_batch_cancellation_fans_out_stop_to_all_in_flight_papers(
    in_memory_batch_env,
    monkeypatch,
    runtime_capture,
) -> None:
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.02")
    batch = in_memory_batch_env.store.add_batch(doc_count=3)

    two_running = threading.Barrier(2)
    cancelled_docs: list[str] = []
    interrupted_calls: list[tuple[str, str, str]] = []
    lock = threading.Lock()

    def fake_interrupt_batch_document(*, run_id, document_id, owner_id):
        with lock:
            interrupted_calls.append((run_id, document_id, owner_id))

    async def fake_execute_flow(*, document_id, **_kwargs):
        doc_cancel = current_document.get()
        assert doc_cancel is not None
        with doc_cancel.track_current_task():
            await asyncio.to_thread(two_running.wait, 5.0)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                with lock:
                    cancelled_docs.append(document_id)
                raise

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)
    monkeypatch.setattr(
        "src.lib.validation_review.flow_steps.interrupt_batch_document",
        fake_interrupt_batch_document,
    )

    def cancel_after_both_started():
        # Wait until 2 papers are actively in PROCESSING state, then cancel.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with in_memory_batch_env.store.lock:
                in_flight = sum(
                    d.status == BatchDocumentStatus.PROCESSING for d in batch.documents
                )
            if in_flight == 2:
                break
            time.sleep(0.01)
        with in_memory_batch_env.store.lock:
            batch.status = BatchStatus.CANCELLED

    canceller = threading.Thread(target=cancel_after_both_started, daemon=True)
    canceller.start()
    processor.process_batch_task(batch.id)
    canceller.join(timeout=5.0)

    # Both in-flight papers received cancellation and interrupt cleanup; the 3rd never started.
    assert len(cancelled_docs) == 2
    assert len(interrupted_calls) == 2
    assert {doc_id for _run_id, doc_id, _owner in interrupted_calls} == set(cancelled_docs)
    assert in_memory_batch_env.completed_batches == []
    assert batch.status == BatchStatus.CANCELLED
    runtime_capture.assert_not_called()
    assert sum(d.status == BatchDocumentStatus.PENDING for d in batch.documents) == 1


def test_lease_loss_stops_all_in_flight_papers_without_cancelling_review_steps(
    in_memory_batch_env,
    monkeypatch,
    runtime_capture,
) -> None:
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.02")
    monkeypatch.setattr(processor, "get_batch_worker_heartbeat_seconds", lambda: 0.03)
    batch = in_memory_batch_env.store.add_batch(doc_count=3)

    two_running = threading.Barrier(2)
    cancelled_docs: list[str] = []
    interrupted_calls: list[Any] = []
    lock = threading.Lock()

    monkeypatch.setattr(
        "src.lib.validation_review.flow_steps.interrupt_batch_document",
        lambda **kwargs: interrupted_calls.append(kwargs),
    )

    async def fake_execute_flow(*, document_id, **_kwargs):
        doc_cancel = current_document.get()
        assert doc_cancel is not None
        with doc_cancel.track_current_task():
            await asyncio.to_thread(two_running.wait, 5.0)
            # Trigger lease loss on the next heartbeat tick.
            in_memory_batch_env.heartbeat_result["allow"] = False
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                with lock:
                    cancelled_docs.append(document_id)
                raise

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)
    processor.process_batch_task(batch.id)

    assert len(cancelled_docs) == 2
    # Lease loss does NOT mark review steps as batch_cancelled; takeover/recovery owns them.
    assert interrupted_calls == []
    assert in_memory_batch_env.completed_batches == []
    runtime_capture.assert_not_called()


def test_cancel_racing_between_cancel_check_and_heartbeat_still_interrupts_documents(
    in_memory_batch_env,
    monkeypatch,
    runtime_capture,
) -> None:
    """A cancellation committed during renewal must still interrupt the documents."""
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.02")
    monkeypatch.setattr(processor, "get_batch_worker_heartbeat_seconds", lambda: 0.02)
    batch = in_memory_batch_env.store.add_batch(doc_count=2)

    both_running = threading.Barrier(2)
    interrupted_docs: list[str] = []
    lock = threading.Lock()
    race_armed = threading.Event()

    def heartbeat_with_cancel_race(_service, batch_id, _owner, _seconds):
        if race_armed.is_set():
            with in_memory_batch_env.store.lock:
                in_memory_batch_env.store.batches[batch_id].status = BatchStatus.CANCELLED
            return False
        return True

    monkeypatch.setattr(BatchService, "heartbeat_batch_lease", heartbeat_with_cancel_race)
    monkeypatch.setattr(
        "src.lib.validation_review.flow_steps.interrupt_batch_document",
        lambda *, run_id, document_id, owner_id: interrupted_docs.append(document_id),
    )

    async def fake_execute_flow(*, document_id, **_kwargs):
        doc_cancel = current_document.get()
        assert doc_cancel is not None
        with doc_cancel.track_current_task():
            await asyncio.to_thread(both_running.wait, 5.0)
            race_armed.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)
    processor.process_batch_task(batch.id)

    with lock:
        assert len(interrupted_docs) == 2
    assert in_memory_batch_env.completed_batches == []
    runtime_capture.assert_not_called()


def test_skipped_papers_at_creation_and_runtime_do_not_leak_slots(
    in_memory_batch_env,
    monkeypatch,
) -> None:
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    batch = in_memory_batch_env.store.add_batch(doc_count=4, skipped_positions={0})
    runtime_skipped_doc = batch.documents[2]
    executed_docs: list[str] = []

    async def fake_execute_flow(*, document_id, **_kwargs):
        executed_docs.append(document_id)
        return _ok_result(document_id)

    # Mark doc[2] as SKIPPED just as the worker prepares to run it.
    original_get_db_session = processor.get_db_session

    @contextmanager
    def session_marking_runtime_skip():
        with original_get_db_session() as db:
            if (
                batch.status == BatchStatus.RUNNING
                and runtime_skipped_doc.status == BatchDocumentStatus.PENDING
            ):
                runtime_skipped_doc.status = BatchDocumentStatus.SKIPPED
                runtime_skipped_doc.skip_reason = "Skipped at runtime"
            yield db

    monkeypatch.setattr(processor, "get_db_session", session_marking_runtime_skip)
    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)

    processor.process_batch_task(batch.id)

    assert batch.status == BatchStatus.COMPLETED
    assert batch.completed_documents == 2
    assert batch.skipped_documents == 2
    assert batch.failed_documents == 0
    assert len(executed_docs) == 2
    assert str(batch.documents[0].document_id) not in executed_docs
    assert str(runtime_skipped_doc.document_id) not in executed_docs


def test_shutdown_stops_and_joins_active_batch_and_blocks_pool_respawn(
    in_memory_batch_env,
    monkeypatch,
) -> None:
    """App shutdown must stop in-flight papers, cancel queued work, join coordinators,
    preserve lease-recovery state (no interrupt_batch_document or complete_running_batch),
    and prevent pool respawn during shutdown."""
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.5")
    batch = in_memory_batch_env.store.add_batch(doc_count=4)

    two_running = threading.Barrier(2)
    cancelled_docs: list[str] = []
    interrupted_calls: list[Any] = []
    lock = threading.Lock()

    monkeypatch.setattr(
        "src.lib.validation_review.flow_steps.interrupt_batch_document",
        lambda **kwargs: interrupted_calls.append(kwargs),
    )

    async def fake_execute_flow(*, document_id, **_kwargs):
        doc_cancel = current_document.get()
        assert doc_cancel is not None
        with doc_cancel.track_current_task():
            await asyncio.to_thread(two_running.wait, 5.0)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                with lock:
                    cancelled_docs.append(document_id)
                raise

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)

    batch_thread = processor.start_batch_processing_thread(batch.id)
    assert batch_thread is not None

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with in_memory_batch_env.store.lock:
            processing = sum(
                d.status == BatchDocumentStatus.PROCESSING for d in batch.documents
            )
        if processing == 2:
            break
        time.sleep(0.01)

    processor.shutdown_batch_paper_pool(wait=True)
    batch_thread.join(timeout=5.0)
    assert not batch_thread.is_alive()

    assert len(cancelled_docs) == 2
    assert interrupted_calls == []
    assert in_memory_batch_env.completed_batches == []
    assert in_memory_batch_env.released_leases == [batch.id]
    assert batch.lease_owner is None
    assert processor._BATCH_PAPER_POOL is None
    assert sum(d.status == BatchDocumentStatus.PENDING for d in batch.documents) == 2

    # Launches and submissions during shutdown must be rejected without respawning a pool.
    assert processor.start_batch_processing_thread(batch.id) is None
    with pytest.raises(processor.BatchProcessingStopped, match="shutting down"):
        processor._submit_batch_paper(lambda: None)
    assert processor._BATCH_PAPER_POOL is None


@pytest.mark.parametrize("capture_raises", [False, True], ids=["reported", "reporting-failed"])
def test_shutdown_lease_release_failure(
    in_memory_batch_env, monkeypatch, runtime_capture, caplog, capture_raises,
):
    from sqlalchemy.exc import OperationalError

    secret = "private-shutdown-sql-parameter"
    db_error = OperationalError("UPDATE private_table", {"value": secret}, RuntimeError(secret))
    monkeypatch.setattr(BatchService, "release_batch_lease_for_recovery", Mock(side_effect=db_error))
    if capture_raises:
        runtime_capture.side_effect = RuntimeError("private-reporter-error")

    processor._release_batch_lease_on_shutdown(uuid4(), uuid4())

    runtime_capture.assert_called_once()
    (error,) = runtime_capture.call_args.args
    assert str(error) == "Failed to release batch lease on shutdown"
    assert error.__traceback__ is not None
    assert error.__cause__ is error.__context__ is None
    assert runtime_capture.call_args.kwargs == {
        "component": "batch",
        "operation": "release_batch_lease_on_shutdown",
        "include_request": False,
    }
    warnings = [
        r for r in caplog.records if r.name == processor.__name__ and r.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1 + int(capture_raises)
    assert "lease retained until expiry" in warnings[0].getMessage()
    assert all(getattr(r, "sentry_skip_event", False) and not r.exc_info for r in warnings)
    for sensitive in (secret, "private_table", "private-reporter-error"):
        assert sensitive not in caplog.text


def test_shutdown_lease_release_after_ownership_transfer_is_quiet(
    in_memory_batch_env, runtime_capture, caplog,
):
    batch = in_memory_batch_env.store.add_batch()
    batch.status = BatchStatus.RUNNING
    batch.lease_owner = uuid4()
    caplog.set_level(logging.INFO, logger=processor.__name__)

    processor._release_batch_lease_on_shutdown(batch.id, uuid4())

    runtime_capture.assert_not_called()
    assert not [r for r in caplog.records if r.name == processor.__name__]
    assert in_memory_batch_env.released_leases == []


def test_independent_lease_deadline_timer_fences_papers_while_heartbeat_blocks(
    in_memory_batch_env,
    monkeypatch,
    runtime_capture,
) -> None:
    """Even when a synchronous DB heartbeat blocks indefinitely, the independent
    lease-deadline Timer must fence all active papers once the lease expires."""
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.02")
    monkeypatch.setattr(processor, "get_batch_worker_heartbeat_seconds", lambda: 0.02)
    monkeypatch.setattr(processor, "get_batch_worker_lease_seconds", lambda: 0.12)

    batch = in_memory_batch_env.store.add_batch(doc_count=2)
    both_running = threading.Barrier(2)
    heartbeat_entered = threading.Event()
    unblock_heartbeat = threading.Event()
    fenced_docs: list[str] = []
    all_fenced = threading.Event()
    lock = threading.Lock()

    def stalled_heartbeat(_service, _batch_id, _owner, _seconds):
        heartbeat_entered.set()
        # Stay blocked until papers are confirmed fenced by the independent Timer!
        unblock_heartbeat.wait(timeout=5.0)
        return False

    monkeypatch.setattr(BatchService, "heartbeat_batch_lease", stalled_heartbeat)

    async def fake_execute_flow(*, document_id, **_kwargs):
        doc_cancel = current_document.get()
        assert doc_cancel is not None
        with doc_cancel.track_current_task():
            await asyncio.to_thread(both_running.wait, 5.0)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                with lock:
                    fenced_docs.append(document_id)
                    if len(fenced_docs) == 2:
                        all_fenced.set()
                raise

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)

    worker = threading.Thread(
        target=processor.process_batch_task,
        args=(batch.id,),
        daemon=True,
    )
    worker.start()
    try:
        assert heartbeat_entered.wait(timeout=5.0)
        # Papers MUST be fenced while stalled_heartbeat is STILL blocked!
        assert all_fenced.wait(timeout=3.0), "Independent lease-deadline timer did not fence active papers"
    finally:
        unblock_heartbeat.set()
        worker.join(timeout=5.0)

    assert not worker.is_alive()
    assert len(fenced_docs) == 2
    assert in_memory_batch_env.completed_batches == []
    runtime_capture.assert_called_once()


def test_transient_lease_renewal_failure_recovers_without_alerting(
    in_memory_batch_env, monkeypatch, runtime_capture, caplog,
) -> None:
    monkeypatch.setattr(processor, "get_batch_worker_heartbeat_seconds", lambda: 0.02)
    batch = in_memory_batch_env.store.add_batch(doc_count=1)
    renewed = threading.Event()
    heartbeat = BatchService.heartbeat_batch_lease
    attempts = 0

    def retry_heartbeat(service, batch_id, owner, seconds):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("private-monitor-payload")
        result = heartbeat(service, batch_id, owner, seconds)
        if result:
            renewed.set()
        return result

    async def finish_after_renewal(*, document_id, **_kwargs):
        assert await asyncio.to_thread(renewed.wait, 5.0)
        return _ok_result(document_id)

    monkeypatch.setattr(BatchService, "heartbeat_batch_lease", retry_heartbeat)
    monkeypatch.setattr(processor, "_execute_flow_for_document", finish_after_renewal)
    processor.process_batch_task(batch.id)

    assert renewed.is_set()
    assert batch.completed_documents == 1
    runtime_capture.assert_not_called()
    assert "private-monitor-payload" not in caplog.text
    retry_logs = [r for r in caplog.records if "renewal will retry" in r.getMessage()]
    assert len(retry_logs) == 1
    assert getattr(retry_logs[0], "sentry_skip_event", False)


@pytest.mark.parametrize("observer", ["heartbeat", "document_checkpoint"])
def test_expired_owned_lease_reports_before_deadline_timer(
    in_memory_batch_env, monkeypatch, runtime_capture, observer,
) -> None:
    # Put the database deadline in the past while the local timer is still pending.
    heartbeat_interval = 0.02 if observer == "heartbeat" else 1800
    monkeypatch.setattr(processor, "get_batch_worker_heartbeat_seconds", lambda: heartbeat_interval)
    monkeypatch.setattr(processor, "get_batch_worker_lease_seconds", lambda: 3600)
    batch = in_memory_batch_env.store.add_batch(doc_count=1)

    async def run_paper(*, document_id, **_kwargs):
        with in_memory_batch_env.store.lock:
            batch.lease_expires_at = datetime.now(timezone.utc)
        if observer == "heartbeat":
            await asyncio.wait_for(asyncio.Event().wait(), timeout=5.0)
        return _ok_result(document_id)

    monkeypatch.setattr(processor, "_execute_flow_for_document", run_paper)
    processor.process_batch_task(batch.id)

    assert batch.status == BatchStatus.RUNNING
    assert batch.documents[0].status == BatchDocumentStatus.PROCESSING
    assert in_memory_batch_env.released_leases == []
    runtime_capture.assert_called_once()
    assert runtime_capture.call_args.kwargs["tags"] == {"failure_category": "local_lease_expired"}


@pytest.mark.parametrize("capture_raises", [False, True], ids=["reported", "reporting-failed"])
def test_monitor_fences_active_papers_on_local_lease_expiry_and_sanitizes_db_errors(
    in_memory_batch_env,
    monkeypatch,
    caplog,
    runtime_capture,
    capture_raises,
) -> None:
    """During a sustained DB outage, the monitor must fence active papers once the
    local confirmed lease deadline passes, and must never log raw SQLAlchemy params."""
    from sqlalchemy.exc import OperationalError

    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "2")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.02")
    monkeypatch.setattr(processor, "get_batch_worker_heartbeat_seconds", lambda: 0.02)
    monkeypatch.setattr(processor, "get_batch_worker_lease_seconds", lambda: 0.08)

    batch = in_memory_batch_env.store.add_batch(doc_count=2)
    secret_param = "secret-monitor-sql-param-value"
    private_url = "postgresql://private-host.invalid/test"
    fake_password = "private-monitor-credential"
    if capture_raises:
        runtime_capture.side_effect = RuntimeError(private_url)
    db_outage = OperationalError(
        "SELECT status FROM batches WHERE secret = %(secret)s",
        {"secret": secret_param},
        RuntimeError(f"connection lost for {private_url} with password {fake_password}"),
    )

    outage_armed = threading.Event()
    both_running = threading.Barrier(2)
    fenced_docs: list[str] = []
    lock = threading.Lock()

    def failing_cancel_check(_service, _batch_id):
        if outage_armed.is_set():
            raise db_outage
        return False

    monkeypatch.setattr(BatchService, "is_batch_cancelled", failing_cancel_check)

    async def fake_execute_flow(*, document_id, **_kwargs):
        doc_cancel = current_document.get()
        assert doc_cancel is not None
        with doc_cancel.track_current_task():
            await asyncio.to_thread(both_running.wait, 5.0)
            outage_armed.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                with lock:
                    fenced_docs.append(document_id)
                raise

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)
    caplog.set_level(logging.WARNING, logger=processor.logger.name)

    processor.process_batch_task(batch.id)

    assert len(fenced_docs) == 2
    assert in_memory_batch_env.completed_batches == []
    assert in_memory_batch_env.released_leases == []
    runtime_capture.assert_called_once()
    (error,) = runtime_capture.call_args.args
    assert isinstance(error, RuntimeError)
    assert str(error) == "Batch lease renewal deadline expired"
    assert error.__traceback__ is not None
    assert error.__cause__ is error.__context__ is None
    assert runtime_capture.call_args.kwargs == {
        "component": "batch",
        "operation": "renew_batch_lease",
        "tags": {"failure_category": "local_lease_expired"},
        "include_request": False,
    }
    assert secret_param not in caplog.text
    assert private_url not in caplog.text
    assert fake_password not in caplog.text
    assert "OperationalError" in caplog.text
    assert "local lease deadline expired" in caplog.text
    warnings = [
        r for r in caplog.records if r.name == processor.__name__ and r.levelno >= logging.WARNING
    ]
    assert all(getattr(r, "sentry_skip_event", False) for r in warnings)
    assert ("Failed to report batch lease expiry to Sentry" in caplog.text) == capture_raises


def test_periodic_monitor_ticks_update_active_per_paper_peak_threads(
    in_memory_batch_env,
    monkeypatch,
    caplog,
) -> None:
    """A transient thread spike inside asyncio.run() must be captured on the active
    paper's peak_threads via periodic monitor sampling."""
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "1")
    monkeypatch.setenv("BATCH_CANCEL_POLL_INTERVAL_SECONDS", "0.01")
    batch = in_memory_batch_env.store.add_batch(doc_count=1)

    in_flow = threading.Event()
    saw_spike = threading.Event()

    def fake_thread_count_with_source():
        if in_flow.is_set():
            saw_spike.set()
            return 99, "proc_self_status"
        return 11, "proc_self_status"

    monkeypatch.setattr(
        processor,
        "get_thread_count_with_source",
        fake_thread_count_with_source,
    )
    monkeypatch.setattr(
        "src.lib.observability.loop_monitor.get_thread_count_with_source",
        lambda *_a, **_kw: (11, "proc_self_status"),
    )

    async def fake_execute_flow(*, document_id, **_kwargs):
        in_flow.set()
        try:
            await asyncio.to_thread(saw_spike.wait, 5.0)
            return _ok_result(document_id)
        finally:
            in_flow.clear()

    monkeypatch.setattr(processor, "_execute_flow_for_document", fake_execute_flow)
    caplog.set_level(logging.INFO, logger=processor.logger.name)

    processor.process_batch_task(batch.id)

    assert saw_spike.is_set()
    doc_logs = [
        record for record in caplog.records if "Document completed:" in record.getMessage()
    ]
    assert len(doc_logs) == 1
    assert doc_logs[0].peak_threads == 99
    assert doc_logs[0].thread_count_source == "proc_self_status"
