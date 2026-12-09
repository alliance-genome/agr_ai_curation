"""Unit coverage for startup batch recovery dispatch."""

import asyncio
from contextlib import contextmanager
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from src.lib.batch import recovery


@pytest.mark.asyncio
async def test_startup_scan_dispatches_each_persisted_recoverable_batch(monkeypatch):
    batch_ids = [uuid4(), uuid4()]
    processed = []
    report = Mock()

    @contextmanager
    def session():
        yield object()

    class FakeBatchService:
        def __init__(self, _db):
            pass

        def list_recoverable_batch_ids(self):
            return batch_ids

    monkeypatch.setattr(recovery, "SessionLocal", session)
    monkeypatch.setattr(recovery, "BatchService", FakeBatchService)
    monkeypatch.setattr(recovery, "process_batch_task", processed.append)
    monkeypatch.setattr(recovery, "report_runtime_exception", report)

    assert recovery.schedule_startup_batch_recovery() == 2
    tasks = list(recovery._recovery_tasks)
    await asyncio.gather(*tasks)

    assert set(processed) == set(batch_ids)
    assert recovery._recovery_tasks.isdisjoint(tasks)
    report.assert_not_called()


@pytest.mark.asyncio
async def test_startup_recovery_bounds_concurrent_batch_processing(monkeypatch):
    batch_ids = [uuid4(), uuid4(), uuid4()]
    active = 0
    max_active = 0
    processed = []

    @contextmanager
    def session():
        yield object()

    class FakeBatchService:
        def __init__(self, _db):
            pass

        def list_recoverable_batch_ids(self):
            return batch_ids

    async def fake_to_thread(function, batch_id):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0)
        function(batch_id)
        active -= 1

    monkeypatch.setattr(recovery, "SessionLocal", session)
    monkeypatch.setattr(recovery, "BatchService", FakeBatchService)
    monkeypatch.setattr(recovery, "process_batch_task", processed.append)
    monkeypatch.setattr(recovery, "get_batch_recovery_max_concurrency", lambda: 1)
    monkeypatch.setattr(recovery.asyncio, "to_thread", fake_to_thread)

    assert recovery.schedule_startup_batch_recovery() == 3
    await asyncio.gather(*list(recovery._recovery_tasks))

    assert max_active == 1
    assert processed == batch_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("reporter_fails", [False, True], ids=["reported", "reporter_failure"])
async def test_recovery_worker_claim_failure(monkeypatch, caplog, reporter_fails):
    statement = "UPDATE private_batch SET lease_owner = :owner"
    owner = "private-lease-owner"
    driver_message = "private driver detail"
    reporter_message = "private Sentry detail"

    def fail_claim(_batch_id):
        raise OperationalError(statement, {"owner": owner}, RuntimeError(driver_message))

    report = Mock(side_effect=RuntimeError(reporter_message) if reporter_fails else None)
    monkeypatch.setattr(recovery, "process_batch_task", fail_claim)
    monkeypatch.setattr(recovery, "report_runtime_exception", report)

    batch_id = uuid4()
    task = asyncio.create_task(
        recovery._recover_batch(batch_id, asyncio.Semaphore(1)), name=f"recover-batch-{batch_id}"
    )
    recovery._recovery_tasks.add(task)
    with pytest.raises(OperationalError):
        await task
    recovery._finish_recovery_task(task)

    assert task not in recovery._recovery_tasks
    report.assert_called_once()
    (error,) = report.call_args.args
    assert str(error) == "Startup batch recovery worker failed"
    assert error.__traceback__ is not None
    assert error.__cause__ is None
    assert error.__context__ is None
    assert report.call_args.kwargs == {
        "component": "batch",
        "operation": "startup_batch_recovery_worker",
        "context": {"type": "OperationalError"},
        "include_request": False,
    }
    records = [record for record in caplog.records if record.name == recovery.__name__]
    assert len(records) == (2 if reporter_fails else 1)
    assert all(record.sentry_skip_event and record.exc_info is None for record in records)
    for sensitive in (statement, owner, driver_message, reporter_message, str(batch_id)):
        assert sensitive not in caplog.text


@pytest.mark.asyncio
async def test_cancelled_recovery_task_is_discarded_quietly(monkeypatch, caplog):
    report = Mock()
    monkeypatch.setattr(recovery, "report_runtime_exception", report)
    task = asyncio.create_task(asyncio.sleep(0))
    recovery._recovery_tasks.add(task)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    recovery._finish_recovery_task(task)

    assert task not in recovery._recovery_tasks
    report.assert_not_called()
    assert not caplog.records
