"""Unit tests for batch processor document result handling."""

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import logging
from types import SimpleNamespace
from typing import Any
from uuid import uuid4
from unittest.mock import AsyncMock, Mock

import pytest

from src.lib.batch import processor
from src.lib.document_files.readable import SelectedFilesScope, current_reading_scope
from src.lib.batch.service import BatchService
from src.lib.observability.sentry import before_send
from src.models.sql.batch import BatchDocumentStatus, BatchStatus

_maintain_batch_lease = processor._maintain_batch_lease
_real_resolve_batch_document_reading_scope = processor._resolve_batch_document_reading_scope


def _build_batch_context() -> tuple[Any, Any, Any]:
    batch = SimpleNamespace(
        id=uuid4(),
        user_id=7,
        status=BatchStatus.RUNNING,
        total_documents=1,
        completed_documents=0,
        failed_documents=0,
        skipped_documents=0,
        active_group_ids=["group-a"],
        lease_owner=None,
        lease_expires_at=None,
    )
    batch_doc = SimpleNamespace(
        id=uuid4(),
        document_id=uuid4(),
        position=0,
        status=BatchDocumentStatus.PENDING,
        selected_file_ids=[str(uuid4())],
        files_read=None,
        skip_reason=None,
        result_files=None,
        output_status=None,
        review_session_ids=None,
        processing_time_ms=None,
        processed_at=None,
        error_message=None,
    )
    flow = SimpleNamespace(name="Gene Expression Batch Flow", flow_definition={})
    batch.documents = [batch_doc]
    return batch, batch_doc, flow


def _checkpoint_factory(batch: Any, batch_doc: Any, *, execute_side_effect=None):
    """Return a short-lived checkpoint session factory for unit tests."""

    class _CheckpointDB:
        state = {"commits": 0, "opened": 0, "active": 0}

        def __init__(self):
            self.closed = False
            self.state["opened"] += 1
            self.state["active"] += 1

        def get(self, model, _identifier):
            if model is processor.Batch:
                return batch
            if model is processor.BatchDocument:
                return batch_doc
            return None

        def refresh(self, _obj, **_kwargs):
            return None

        def commit(self):
            self.state["commits"] += 1

        def rollback(self):
            return None

        def execute(self, *args, **kwargs):
            if execute_side_effect is not None:
                return execute_side_effect(*args, **kwargs)
            return Mock()

        def close(self):
            if not self.closed:
                self.closed = True
                self.state["active"] -= 1

    return _CheckpointDB


@pytest.fixture(autouse=True)
def mocked_batch_persistence(monkeypatch):
    """Keep processor unit doubles focused on orchestration, not SQL shapes."""
    monkeypatch.setattr("src.lib.validation_review.admission.create_scope", lambda *args, **kwargs: "shared-batch-review")

    def recompute(_service, batch):
        batch.completed_documents = sum(
            document.status == BatchDocumentStatus.COMPLETED for document in batch.documents
        )
        batch.failed_documents = sum(
            document.status == BatchDocumentStatus.FAILED for document in batch.documents
        )

        for status, name in (
            (BatchDocumentStatus.SKIPPED, "skipped_documents"),
            (BatchDocumentStatus.REVIEW_PENDING, "review_pending_documents"),
            (BatchDocumentStatus.REVIEW_EXHAUSTED, "review_exhausted_documents"),
            (BatchDocumentStatus.INTERRUPTED, "interrupted_documents"),
        ):
            setattr(batch, name, sum(document.status == status for document in batch.documents))

    def fake_resolve_scope(_db, _batch, batch_doc):
        return (
            "paper.pdf",
            SelectedFilesScope(
                str(batch_doc.document_id),
                frozenset(batch_doc.selected_file_ids),
            ),
        )

    def claim(service, _batch_id, owner, _seconds):
        batch = service.db.batch
        recoverable_running = (
            batch.status == BatchStatus.RUNNING
            and batch.lease_expires_at is not None
            and batch.lease_expires_at <= datetime.now(timezone.utc)
        )
        if batch.status != BatchStatus.PENDING and not recoverable_running:
            return None
        batch.status = BatchStatus.RUNNING
        batch.lease_owner = owner
        batch.lease_expires_at = datetime.max.replace(tzinfo=timezone.utc)
        return batch

    def complete(service, _batch_id, owner):
        batch = service.db.batch
        if batch.status != BatchStatus.RUNNING or batch.lease_owner != owner:
            return False
        batch.status = BatchStatus.COMPLETED
        return True

    @contextmanager
    def no_heartbeat(*_args, **_kwargs):
        yield

    monkeypatch.setattr(BatchService, "is_batch_cancelled", lambda *_: False)
    monkeypatch.setattr(BatchService, "recompute_batch_counters", recompute)
    monkeypatch.setattr(BatchService, "claim_recoverable_batch", claim)
    monkeypatch.setattr(BatchService, "complete_running_batch", complete)
    monkeypatch.setattr(processor, "_maintain_batch_lease", no_heartbeat)
    monkeypatch.setattr(processor, "_resolve_batch_document_reading_scope", fake_resolve_scope)
    monkeypatch.setattr(processor, "_capture_document_pending_supplements", lambda *_a, **_kw: ())
    monkeypatch.setattr(
        processor,
        "inaccessible_flow_agent_keys",
        lambda *_args, **_kwargs: [],
    )

    with processor.document_cancellation_scope():
        yield


def test_batch_processor_marks_failed_when_no_file_ready(monkeypatch):
    batch, batch_doc, flow = _build_batch_context()
    published_events = []

    async def _fake_execute_flow_for_document(**_kwargs):
        return ([], [], "none", [], None, None)

    monkeypatch.setattr(processor, "_execute_flow_for_document", _fake_execute_flow_for_document)
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(
            publish_sync=lambda _batch_id, event: published_events.append(event)
        ),
    )

    with pytest.raises(RuntimeError, match="flow finished without a saved file"):
        processor._process_single_document(
            batch_id=batch.id,
            batch_doc_id=batch_doc.id,
            flow=flow,
            cognito_sub="auth-sub",
            stop_signal=processor._BatchStopSignal(batch.id),
            session_factory=_checkpoint_factory(batch, batch_doc),
        )

    assert batch_doc.status == BatchDocumentStatus.FAILED
    assert batch.failed_documents == 1
    assert batch.completed_documents == 0
    assert batch_doc.output_status == "failed"
    assert batch_doc.review_session_ids is None
    assert published_events == [
        {
            "type": "DOCUMENT_STATUS",
            "batch_id": str(batch.id),
            "document_id": str(batch_doc.document_id),
            "batch_document_id": str(batch_doc.id),
            "position": batch_doc.position,
            "status": BatchDocumentStatus.FAILED.value,
            "selected_file_ids": batch_doc.selected_file_ids,
            "files_read": None,
            "skip_reason": None,
            "result_files": [],
            "output_status": "failed",
            "output_branches": [],
            "review_session_ids": None,
            "error_message": "The flow finished without a saved file or curation output. Review the flow configuration before trying again.",
            "processing_time_ms": batch_doc.processing_time_ms,
            "timestamp": batch_doc.processed_at.isoformat(),
        }
    ]


@pytest.mark.parametrize("case", [
    "empty", "missing_branch", "partial", "ordinary_text", "wrong_formatter",
    "missing_output", "late_failure", "not_completed", "no_terminal_event",
])
def test_batch_finalized_empty_outcome_requires_successful_terminal_contract(monkeypatch, case):
    """Drive the real batch event consumer and persistence path, not just a predicate."""
    batch, batch_doc, flow = _build_batch_context()
    sessions = _checkpoint_factory(batch, batch_doc)
    published = []
    branch = {
        "source_node_id": "extract",
        "output_node_id": "format",
        "status": "completed",
        "output": {
            "type": "CHAT_OUTPUT_READY",
            "formatter_node_id": "format",
            "extraction_outcome": "no_results",
            "output": "Extraction finalized with zero objects; the empty outcome was saved.",
        },
    }
    branches = [branch]
    if case == "ordinary_text":
        branch["output"].pop("extraction_outcome")
    elif case == "wrong_formatter":
        branch["output"]["formatter_node_id"] = "other"
    elif case == "missing_output":
        branch["output"] = None
    elif case == "missing_branch":
        branches.append({"source_node_id": "other", "output_node_id": "other-format",
                         "status": "missing", "output": None})

    async def fake_flow(**_kwargs):
        yield {"type": "CHAT_OUTPUT_READY", "details": branch["output"] or {}}
        if case != "no_terminal_event":
            yield {"type": "FLOW_FINISHED", "data": {
                "status": "cancelled" if case == "not_completed" else "completed",
                "output_status": "partial" if case == "partial" else "complete",
                "output_branches": branches,
            }}
        if case == "late_failure":
            yield {"type": "FLOW_ERROR", "details": {"message": "Late persistence failure"}}

    monkeypatch.setattr("src.lib.flows.executor.execute_flow", fake_flow)
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _: None)
    monkeypatch.setattr(processor, "get_batch_broadcaster", lambda: SimpleNamespace(
        publish_sync=lambda _batch_id, event: published.append(event)))

    if case == "empty":
        processor._process_single_document(
            batch.id,
            batch_doc.id,
            flow,
            "auth-sub",
            stop_signal=processor._BatchStopSignal(batch.id),
            session_factory=sessions,
        )
        assert batch_doc.status == BatchDocumentStatus.COMPLETED
        assert batch.completed_documents == 1
        assert batch.failed_documents == 0
        assert batch_doc.result_files is None
        assert batch_doc.review_session_ids is None
        assert batch_doc.output_status == "complete"
        assert batch_doc.output_branches == branches
        assert batch_doc.error_message is None
        # Successful status events are built by the API from committed rows.
        from src.lib.batch.streaming import _batch_document_status_event

        status = _batch_document_status_event(batch, batch_doc)
        assert status["status"] == "completed"
        assert status["result_files"] == []
        assert status["output_branches"] == branches
        assert sessions.state["commits"] >= 2
        assert sessions.state["active"] == 0
    else:
        with pytest.raises(processor.BatchFlowExecutionError):
            processor._process_single_document(
                batch.id,
                batch_doc.id,
                flow,
                "auth-sub",
                stop_signal=processor._BatchStopSignal(batch.id),
                session_factory=sessions,
            )
        assert batch_doc.status == BatchDocumentStatus.FAILED
        assert batch.failed_documents == 1
        assert batch.completed_documents == 0
        assert sessions.state["active"] == 0


def test_batch_processor_rechecks_agents_against_trusted_group_snapshot(monkeypatch):
    batch, batch_doc, flow = _build_batch_context()
    flow.flow_definition = {"nodes": [{"data": {"agent_id": "rgd-only"}}]}
    observed = {}

    def _inaccessible(_db, flow_definition, *, user_id, active_group_ids):
        observed.update(
            flow_definition=flow_definition,
            user_id=user_id,
            active_group_ids=active_group_ids,
        )
        return ["rgd-only"]

    monkeypatch.setattr(processor, "inaccessible_flow_agent_keys", _inaccessible)

    with pytest.raises(RuntimeError, match="authenticated group snapshot"):
        processor._process_single_document(
            batch_id=batch.id,
            batch_doc_id=batch_doc.id,
            flow=flow,
            cognito_sub="auth-sub",
            stop_signal=processor._BatchStopSignal(batch.id),
            session_factory=_checkpoint_factory(batch, batch_doc),
        )

    assert observed["user_id"] == batch.user_id
    assert observed["active_group_ids"] == ["group-a"]
    assert batch_doc.status == BatchDocumentStatus.FAILED


def test_batch_lease_heartbeat_retries_after_session_error(monkeypatch, caplog):
    from src.lib.observability.loop_monitor import PeakThreadTracker

    batch_id = uuid4()
    lease_owner = uuid4()
    heartbeat_calls = 0
    renewed_calls = 0

    class FakeEvent:
        def __init__(self):
            self.wait_calls = 0
            self._set = False

        def is_set(self):
            return self._set

        def wait(self, _seconds):
            self.wait_calls += 1
            return self.wait_calls > 2

        def set(self):
            self._set = True

    class InlineThread:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self):
            self.target()

        def join(self):
            pass

    class FakeTimer:
        def __init__(self, _interval, _function):
            self.daemon = False
            self.name = ""

        def start(self):
            pass

        def cancel(self):
            pass

    @contextmanager
    def heartbeat_session():
        nonlocal heartbeat_calls
        heartbeat_calls += 1
        if heartbeat_calls == 1:
            raise RuntimeError("temporary database outage")
        yield object()

    def _fake_heartbeat(*_args, **_kwargs):
        nonlocal renewed_calls
        renewed_calls += 1
        return True

    monkeypatch.setattr(processor.threading, "Event", FakeEvent)
    monkeypatch.setattr(processor.threading, "Thread", InlineThread)
    monkeypatch.setattr(processor.threading, "Timer", FakeTimer)
    monkeypatch.setattr(processor, "get_db_session", heartbeat_session)
    monkeypatch.setattr(processor, "get_batch_worker_heartbeat_seconds", lambda: 0)
    monkeypatch.setattr(processor, "get_batch_cancel_poll_interval_seconds", lambda: 0.01)
    monkeypatch.setattr(BatchService, "is_batch_cancelled", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(BatchService, "heartbeat_batch_lease", _fake_heartbeat)

    stop_signal = processor._BatchStopSignal(batch_id)
    thread_observer = processor._BatchThreadObserver(PeakThreadTracker())
    with caplog.at_level(logging.WARNING):
        with _maintain_batch_lease(
            batch_id,
            lease_owner,
            stop_signal=stop_signal,
            thread_observer=thread_observer,
        ):
            pass

    assert heartbeat_calls == 2
    assert renewed_calls == 1
    assert not stop_signal.is_stopped
    assert "renewal will retry on the next interval" in caplog.text


def test_batch_processor_marks_completed_when_file_ready(monkeypatch):
    batch, batch_doc, flow = _build_batch_context()
    captured = {}
    expected_files_read = [
        {
            "file_id": batch_doc.selected_file_ids[0],
            "file_name": "paper.pdf",
            "role": "main",
            "converted_artifact_id": None,
            "converted_artifact_sha256": None,
            "removed": False,
        }
    ]

    async def _fake_execute_flow_for_document(**kwargs):
        captured.update(kwargs)
        captured["reading_scope"] = current_reading_scope()
        return (
            [
                {
                    "file_id": "00000000-0000-0000-0000-000000000123",
                    "filename": "result.json",
                    "download_url": (
                        "/api/files/00000000-0000-0000-0000-000000000123/download"
                    ),
                }
            ],
            [],
            "partial",
            [],
            None,
            "trace-batch-1",
        )

    files_read_calls = []

    def _fake_files_read(_db, **kwargs):
        files_read_calls.append(kwargs)
        return expected_files_read

    monkeypatch.setattr(processor, "_execute_flow_for_document", _fake_execute_flow_for_document)
    monkeypatch.setattr(processor, "files_read_for_result", _fake_files_read)

    processor._process_single_document(
        batch_id=batch.id,
        batch_doc_id=batch_doc.id,
        flow=flow,
        cognito_sub="auth-sub",
        stop_signal=processor._BatchStopSignal(batch.id),
        session_factory=_checkpoint_factory(batch, batch_doc),
    )

    assert batch_doc.status == BatchDocumentStatus.COMPLETED
    assert batch.completed_documents == 1
    assert batch.failed_documents == 0
    assert batch_doc.result_files == [
        {
            "file_id": "00000000-0000-0000-0000-000000000123",
            "filename": "result.json",
            "download_url": "/api/files/00000000-0000-0000-0000-000000000123/download",
        }
    ]
    assert batch_doc.files_read == expected_files_read
    assert files_read_calls == [
        {
            "owner_id": "auth-sub",
            "run_id": "trace-batch-1",
            "document_id": str(batch_doc.document_id),
            "invocation_ids": None,
        }
    ]
    assert batch_doc.output_status == "partial"
    assert batch_doc.review_session_ids is None
    assert captured["active_groups"] == ["group-a"]
    assert captured["reading_scope"] == SelectedFilesScope(
        str(batch_doc.document_id),
        frozenset(batch_doc.selected_file_ids),
    )


def test_batch_processor_succeeds_on_curation_handoff(monkeypatch):
    batch, batch_doc, flow = _build_batch_context()

    async def _fake_execute_flow_for_document(**_kwargs):
        return ([], ["session-gene", "session-gene_expression"], "complete", [], None, None)

    monkeypatch.setattr(processor, "_execute_flow_for_document", _fake_execute_flow_for_document)

    processor._process_single_document(
        batch_id=batch.id,
        batch_doc_id=batch_doc.id,
        flow=flow,
        cognito_sub="auth-sub",
        stop_signal=processor._BatchStopSignal(batch.id),
        session_factory=_checkpoint_factory(batch, batch_doc),
    )

    assert batch_doc.status == BatchDocumentStatus.COMPLETED
    assert batch.completed_documents == 1
    assert batch.failed_documents == 0
    assert batch_doc.result_files is None
    assert batch_doc.review_session_ids == ["session-gene", "session-gene_expression"]


def test_batch_processor_does_not_persist_success_when_cancelled_during_flow(monkeypatch):
    batch, batch_doc, flow = _build_batch_context()

    async def _cancel_during_flow(**_kwargs):
        batch.status = BatchStatus.CANCELLED
        return ("/api/weaviate/documents/download/cancelled", ["cancelled-session"])

    monkeypatch.setattr(processor, "_execute_flow_for_document", _cancel_during_flow)

    with pytest.raises(processor.BatchCancelled):
        processor._process_single_document(
            batch_id=batch.id,
            batch_doc_id=batch_doc.id,
            flow=flow,
            cognito_sub="auth-sub",
            stop_signal=processor._BatchStopSignal(batch.id),
            session_factory=_checkpoint_factory(batch, batch_doc),
        )

    assert batch.status == BatchStatus.CANCELLED
    assert batch.completed_documents == 0
    assert batch.failed_documents == 0
    assert batch_doc.status == BatchDocumentStatus.PROCESSING
    assert batch_doc.result_files is None
    assert batch_doc.review_session_ids is None


class _DummyScalarResult:
    def __init__(self, batch):
        self._batch = batch

    def first(self):
        return self._batch


class _DummyQuery:
    def __init__(self, db, model):
        self._db = db
        self._model = model

    def filter(self, *_args, **_kwargs):
        return self

    def first(self):
        if self._model is processor.CurationFlow:
            return self._db.flow
        if self._model is processor.User:
            return self._db.user
        if self._model is processor.Batch:
            return self._db.batch
        if self._model is processor.BatchDocument:
            return self._db.batch_doc
        return None


class _DummyDB:
    def __init__(self, batch, batch_doc, flow, user):
        self.batch = batch
        self.batch_doc = batch_doc
        self.flow = flow
        self.user = user
        self.commit_calls = 0
        self.rollback_calls = 0
        self.execute_calls = 0

    def execute(self, _stmt):
        self.execute_calls += 1
        claimed_id = None
        if self.batch.status == BatchStatus.PENDING:
            self.batch.status = BatchStatus.RUNNING
            self.batch.started_at = datetime.now(timezone.utc)
            claimed_id = self.batch.id
        elif self.batch.status == BatchStatus.RUNNING:
            self.batch.status = BatchStatus.COMPLETED
            self.batch.completed_at = datetime.now(timezone.utc)
            claimed_id = self.batch.id
        return SimpleNamespace(scalar_one_or_none=lambda: claimed_id)

    def scalars(self, _stmt):
        return _DummyScalarResult(self.batch)

    def query(self, model):
        return _DummyQuery(self, model)

    def get(self, model, _identifier):
        if model is processor.Batch:
            return self.batch
        if model is processor.BatchDocument:
            return self.batch_doc
        return None

    def refresh(self, _obj, **_kwargs):
        return None

    def commit(self):
        self.commit_calls += 1

    def rollback(self):
        self.rollback_calls += 1


def test_process_batch_task_does_not_double_count_failed_documents(monkeypatch):
    batch, batch_doc, _flow = _build_batch_context()
    batch.flow_id = uuid4()
    batch.documents = [batch_doc]
    batch.status = BatchStatus.PENDING
    batch.started_at = None
    batch.completed_at = None

    flow = SimpleNamespace(id=batch.flow_id, name="Batch Flow")
    user = SimpleNamespace(id=batch.user_id, auth_sub="auth-sub")
    db = _DummyDB(batch=batch, batch_doc=batch_doc, flow=flow, user=user)

    @contextmanager
    def _fake_get_db_session():
        yield db

    def _fake_process_single_document(*_args, **_kwargs):
        batch_doc.status = BatchDocumentStatus.FAILED
        batch_doc.error_message = "Flow completed without FILE_READY output"
        batch_doc.processed_at = datetime.now(timezone.utc)
        batch.failed_documents += 1
        raise RuntimeError("Flow completed without FILE_READY output")

    monkeypatch.setattr(processor, "get_db_session", _fake_get_db_session)
    monkeypatch.setattr(processor, "_process_single_document", _fake_process_single_document)

    processor.process_batch_task(batch.id)

    assert batch.failed_documents == 1
    assert batch_doc.status == BatchDocumentStatus.FAILED


def test_process_batch_task_skips_all_processing_when_claim_fails(monkeypatch):
    batch, batch_doc, flow = _build_batch_context()
    batch.status = BatchStatus.CANCELLED
    batch.documents = [batch_doc]
    db = _DummyDB(
        batch=batch,
        batch_doc=batch_doc,
        flow=flow,
        user=SimpleNamespace(id=batch.user_id, auth_sub="auth-sub"),
    )

    @contextmanager
    def _fake_get_db_session():
        yield db

    process_document = Mock()
    execute_flow = Mock()
    validate_file = Mock()
    broadcaster = Mock()
    monkeypatch.setattr(processor, "get_db_session", _fake_get_db_session)
    monkeypatch.setattr(processor, "_process_single_document", process_document)
    monkeypatch.setattr(processor, "_execute_flow_for_document", execute_flow)
    monkeypatch.setattr(processor, "_validate_file_ownership", validate_file)
    monkeypatch.setattr(processor, "get_batch_broadcaster", broadcaster)

    processor.process_batch_task(batch.id)

    assert batch.status == BatchStatus.CANCELLED
    assert batch.completed_documents == 0
    assert batch.failed_documents == 0
    assert batch_doc.status == BatchDocumentStatus.PENDING
    process_document.assert_not_called()
    execute_flow.assert_not_called()
    validate_file.assert_not_called()
    broadcaster.assert_not_called()


def test_recovered_batch_processes_only_pending_document(monkeypatch):
    batch, pending_document, flow = _build_batch_context()
    completed_document = SimpleNamespace(
        id=uuid4(),
        document_id=uuid4(),
        position=0,
        status=BatchDocumentStatus.COMPLETED,
        result_files=[
            {
                "file_id": "00000000-0000-0000-0000-000000000123",
                "filename": "completed.json",
                "download_url": "/api/files/00000000-0000-0000-0000-000000000123/download",
            }
        ],
        review_session_ids=["existing-review"],
        processing_time_ms=10,
        processed_at=datetime.now(timezone.utc),
        error_message=None,
    )
    pending_document.position = 1
    batch.documents = [completed_document, pending_document]
    batch.flow_id = uuid4()
    batch.total_documents = 2
    batch.completed_documents = 1
    batch.status = BatchStatus.RUNNING
    lease_owner = uuid4()
    batch.lease_owner = lease_owner
    batch.lease_expires_at = datetime.min.replace(tzinfo=timezone.utc)
    db = _DummyDB(
        batch=batch,
        batch_doc=pending_document,
        flow=flow,
        user=SimpleNamespace(id=batch.user_id, auth_sub="auth-sub"),
    )
    @contextmanager
    def _fake_get_db_session():
        yield db

    processed: list[Any] = []

    def process_pending(*_args, **kwargs):
        assert kwargs["batch_doc_id"] == pending_document.id
        processed.append(pending_document)
        pending_document.status = BatchDocumentStatus.COMPLETED

    monkeypatch.setattr(processor, "get_db_session", _fake_get_db_session)
    monkeypatch.setattr(processor, "_process_single_document", process_pending)

    processor.process_batch_task(batch.id)

    assert processed == [pending_document]
    assert completed_document.result_files[0]["filename"] == "completed.json"
    assert completed_document.review_session_ids == ["existing-review"]


def test_process_batch_task_does_not_report_already_reported_flow_failure(monkeypatch, caplog):
    batch, batch_doc, _flow = _build_batch_context()
    batch.flow_id = uuid4()
    batch.documents = [batch_doc]
    batch.status = BatchStatus.PENDING
    batch.started_at = None
    batch.completed_at = None

    flow = SimpleNamespace(id=batch.flow_id, name="Batch Flow")
    user = SimpleNamespace(id=batch.user_id, auth_sub="auth-sub")
    db = _DummyDB(batch=batch, batch_doc=batch_doc, flow=flow, user=user)
    report_calls = []

    @contextmanager
    def _fake_get_db_session():
        yield db

    def _fake_process_single_document(*_args, **_kwargs):
        batch_doc.status = BatchDocumentStatus.FAILED
        batch_doc.error_message = "Flow extraction persistence failed"
        batch_doc.processed_at = datetime.now(timezone.utc)
        batch.failed_documents += 1
        raise processor.BatchFlowExecutionError(
            "Flow extraction persistence failed",
            sentry_already_reported=True,
        )

    monkeypatch.setattr(processor, "get_db_session", _fake_get_db_session)
    monkeypatch.setattr(processor, "_process_single_document", _fake_process_single_document)
    monkeypatch.setattr(
        processor,
        "report_background_task_exception",
        lambda *args, **kwargs: report_calls.append((args, kwargs)),
    )
    caplog.set_level(logging.WARNING, logger=processor.logger.name)

    processor.process_batch_task(batch.id)

    assert batch.failed_documents == 1
    assert batch_doc.status == BatchDocumentStatus.FAILED
    assert report_calls == []
    matching_records = [
        record
        for record in caplog.records
        if "upstream Sentry reporting" in record.getMessage()
    ]
    assert len(matching_records) == 1
    assert matching_records[0].exc_info is None
    assert matching_records[0].sentry_skip_event is True


def test_process_batch_task_reports_swallowed_document_exception(monkeypatch, caplog):
    batch, batch_doc, _flow = _build_batch_context()
    batch.flow_id = uuid4()
    batch.documents = [batch_doc]
    batch.status = BatchStatus.PENDING
    batch.started_at = None
    batch.completed_at = None

    flow = SimpleNamespace(id=batch.flow_id, name="Batch Flow")
    user = SimpleNamespace(id=batch.user_id, auth_sub="auth-sub")
    db = _DummyDB(batch=batch, batch_doc=batch_doc, flow=flow, user=user)
    report_calls = []

    @contextmanager
    def _fake_get_db_session():
        yield db

    def _raise_process_single_document(*_args, **_kwargs):
        raise RuntimeError("batch document failed")

    monkeypatch.setattr(processor, "get_db_session", _fake_get_db_session)
    monkeypatch.setattr(processor, "_process_single_document", _raise_process_single_document)
    monkeypatch.setattr(
        processor,
        "report_background_task_exception",
        lambda exc, *, task_name, tags=None, context=None: report_calls.append(
            {
                "exc_type": type(exc).__name__,
                "task_name": task_name,
                "tags": dict(tags or {}),
                "context": dict(context or {}),
            }
        ),
    )
    caplog.set_level(logging.ERROR, logger=processor.logger.name)

    processor.process_batch_task(batch.id)

    assert batch_doc.status == BatchDocumentStatus.FAILED
    assert report_calls == [
        {
            "exc_type": "RuntimeError",
            "task_name": "batch.process_document",
            "tags": {
                "component": "batch",
                "batch_id": batch.id,
                "document_id": batch_doc.document_id,
                "batch_document_id": batch_doc.id,
            },
            "context": {},
        }
    ]
    matching_records = [
        record
        for record in caplog.records
        if "Error processing document" in record.getMessage()
    ]
    assert len(matching_records) == 1
    assert matching_records[0].sentry_skip_event is True


@pytest.mark.parametrize("event", [
    {
        "type": "FLOW_ERROR",
        "details": {"reason": "extraction_persistence_failed", "message": "Failed to persist extraction results"},
    },
    {"type": "RUN_ERROR", "data": {"error_type": "NoEligibleActiveGroup", "message": "No eligible group."}},
])
def test_execute_flow_for_document_marks_upstream_reported_failure(monkeypatch, event):
    async def _fake_execute_flow(**_kwargs):
        yield event

    published_events = []
    monkeypatch.setattr(
        "src.lib.flows.executor.execute_flow",
        _fake_execute_flow,
    )
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(
            publish_sync=lambda _batch_uuid, event: published_events.append(event)
        ),
    )

    flow = SimpleNamespace(name="Batch Flow")
    batch_id = str(uuid4())

    with pytest.raises(processor.BatchFlowExecutionError) as exc_info:
        asyncio.run(
            processor._execute_flow_for_document(
                flow=flow,
                document_id=str(uuid4()),
                cognito_sub="auth-sub",
                batch_id=batch_id,
                active_groups=[],
            )
        )

    assert exc_info.value.sentry_already_reported is True
    assert published_events
    assert published_events[0]["type"] == event["type"]


def test_execute_flow_for_document_keeps_first_failure_capture_owner(monkeypatch):
    async def _fake_execute_flow(**_kwargs):
        yield {
            "type": "RUN_ERROR",
            "details": {
                "reason": "specialist_step_failed",
                "message": "Specialist execution failed",
            },
        }
        yield {
            "type": "FLOW_ERROR",
            "details": {
                "reason": "extraction_persistence_partial_result",
                "message": "Extraction persistence was incomplete",
            },
        }

    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _fake_execute_flow)
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_args, **_kwargs: None),
    )

    with pytest.raises(processor.BatchFlowExecutionError) as exc_info:
        asyncio.run(
            processor._execute_flow_for_document(
                flow=SimpleNamespace(name="Batch Flow"),
                document_id=str(uuid4()),
                cognito_sub="auth-sub",
                batch_id=str(uuid4()),
                active_groups=[],
            )
        )

    assert str(exc_info.value) == "Extraction persistence was incomplete"
    assert exc_info.value.sentry_already_reported is False


def test_execute_flow_for_document_preserves_formatter_failure_reason(monkeypatch):
    formatter_reason = (
        "Formatter could not create an output: the bound extraction result does "
        "not contain the requested source fields."
    )

    async def _fake_execute_flow(**_kwargs):
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "failed",
                "output_status": "none",
                "failure_reason": formatter_reason,
            },
        }

    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _fake_execute_flow)
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_args, **_kwargs: None),
    )
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _user_id: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _session_id: None)

    with pytest.raises(processor.BatchFlowExecutionError) as exc_info:
        asyncio.run(
            processor._execute_flow_for_document(
                flow=SimpleNamespace(name="Batch Flow"),
                document_id=str(uuid4()),
                cognito_sub="auth-sub",
                batch_id=str(uuid4()),
                active_groups=[],
            )
        )

    assert str(exc_info.value) == formatter_reason


@pytest.mark.parametrize(
    "details",
    [
        {"download_url": "/api/files/missing-id/download", "filename": "result.json"},
        {
            "download_url": "/api/files/missing-filename/download",
            "file_id": "c0ffee00-cafe-cafe-cafe-c0ffeec0ffee",
        },
    ],
)
def test_execute_flow_for_document_fails_file_ready_without_canonical_identity(
    monkeypatch,
    details,
    caplog,
):
    async def _fake_execute_flow(**_kwargs):
        yield {
            "type": "FILE_READY",
            "details": details,
        }

    published_events = []
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(
            publish_sync=lambda _batch_uuid, event: published_events.append(event)
        ),
    )
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _fake_execute_flow)
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _user_id: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _session_id: None)
    caplog.set_level(logging.ERROR, logger=processor.logger.name)

    with pytest.raises(
        processor.BatchFlowExecutionError,
        match="missing required canonical fields",
    ):
        asyncio.run(
            processor._execute_flow_for_document(
                flow=SimpleNamespace(name="Batch Flow"),
                document_id=str(uuid4()),
                cognito_sub="auth-sub",
                batch_id=str(uuid4()),
                active_groups=[],
                db_user_id=7,
            )
        )

    assert published_events[-1]["type"] == "BATCH_DOCUMENT_ERROR"
    matching_records = [
        record
        for record in caplog.records
        if "Flow execution failed for document" in record.getMessage()
    ]
    assert len(matching_records) == 1
    assert matching_records[0].sentry_skip_event is True


def test_execute_flow_for_document_passes_batch_id_as_flow_run_id(monkeypatch):
    captured = {}

    async def _fake_execute_flow(**kwargs):
        captured.update(kwargs)
        yield {
            "type": "FILE_READY",
            "details": {
                "download_url": "/api/files/c0ffee00-cafe-cafe-cafe-c0ffeec0ffee/download",
                "file_id": "c0ffee00-cafe-cafe-cafe-c0ffeec0ffee",
                "filename": "genes.csv",
            },
        }
        yield {
            "type": "FILE_READY",
            "details": {
                "download_url": "/api/weaviate/documents/download/file-2",
                "file_id": "c0ffee00-cafe-cafe-cafe-c0ffeec0fff2",
                "filename": "genes.json",
                "format": "json",
                "formatter_node_id": "json-output",
                "source_node_id": "gene-extraction",
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {"status": "completed", "output_status": "partial"},
        }

    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_args, **_kwargs: None),
    )
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _fake_execute_flow)
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _user_id: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _session_id: None)
    monkeypatch.setattr(processor, "_validate_file_ownership", lambda _file_id, _owner: True)

    batch_id = str(uuid4())
    result = asyncio.run(
        processor._execute_flow_for_document(
            flow=SimpleNamespace(name="Batch Flow"),
            document_id=str(uuid4()),
            cognito_sub="auth-sub",
            batch_id=batch_id,
            active_groups=["group-a"],
            db_user_id=7,
            document_name="paper.pdf",
        )
    )

    assert result == (
        [
            {
                "file_id": "c0ffee00-cafe-cafe-cafe-c0ffeec0ffee",
                "filename": "genes.csv",
                "download_url": "/api/files/c0ffee00-cafe-cafe-cafe-c0ffeec0ffee/download",
            },
            {
                "file_id": "c0ffee00-cafe-cafe-cafe-c0ffeec0fff2",
                "filename": "genes.json",
                "download_url": "/api/weaviate/documents/download/file-2",
                "format": "json",
                "formatter_node_id": "json-output",
                "source_node_id": "gene-extraction",
            },
        ],
        [],
        "partial",
        [],
        None,
        None,
    )
    assert captured["flow_run_id"] == batch_id
    assert captured["active_groups"] == ["group-a"]
    assert captured["document_name"] == "paper.pdf"


def test_execute_flow_for_document_captures_curation_handoff_ready(monkeypatch):
    async def _fake_execute_flow(**_kwargs):
        yield {
            "type": "CURATION_HANDOFF_READY",
            "details": {
                "review_session_ids": ["session-gene", "session-gene_expression"],
                "adapter_keys": ["gene", "gene_expression"],
                "document_id": "doc-1",
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {"status": "completed", "output_status": "complete"},
        }

    published_events = []
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(
            publish_sync=lambda _batch_uuid, event: published_events.append(event)
        ),
    )
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _fake_execute_flow)
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _user_id: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _session_id: None)

    batch_id = str(uuid4())
    document_id = str(uuid4())
    result = asyncio.run(
        processor._execute_flow_for_document(
            flow=SimpleNamespace(name="Batch Flow"),
            document_id=document_id,
            cognito_sub="auth-sub",
            batch_id=batch_id,
            active_groups=[],
            db_user_id=7,
        )
    )

    assert result == ([], ["session-gene", "session-gene_expression"], "complete", [], None, None)
    assert [event["type"] for event in published_events] == [
        "CURATION_HANDOFF_READY",
        "FLOW_FINISHED",
    ]
    assert published_events[0]["batch_id"] == batch_id
    assert published_events[0]["document_id"] == document_id


def test_execute_flow_for_document_fails_if_flow_error_follows_handoff(monkeypatch):
    async def _fake_execute_flow(**_kwargs):
        yield {
            "type": "CURATION_HANDOFF_READY",
            "details": {"review_session_ids": ["session-gene"]},
        }
        yield {
            "type": "FLOW_ERROR",
            "details": {"message": "terminal step failed"},
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "failed",
                "output_status": "none",
                "failure_reason": "terminal step failed",
                "output_branches": [
                    {
                        "source_node_id": "extract",
                        "output_node_id": "csv",
                        "status": "missing",
                        "failure_reason": "source rows cannot be joined",
                    }
                ],
            },
        }

    published_events = []
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(
            publish_sync=lambda _batch_uuid, event: published_events.append(event)
        ),
    )
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _fake_execute_flow)
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _user_id: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _session_id: None)

    with pytest.raises(
        processor.BatchFlowExecutionError,
        match="terminal step failed",
    ) as exc_info:
        asyncio.run(
            processor._execute_flow_for_document(
                flow=SimpleNamespace(name="Batch Flow"),
                document_id=str(uuid4()),
                cognito_sub="auth-sub",
                batch_id=str(uuid4()),
                active_groups=[],
                db_user_id=7,
            )
        )

    assert exc_info.value.output_branches == [
        {
            "source_node_id": "extract",
            "output_node_id": "csv",
            "status": "missing",
            "failure_reason": "source rows cannot be joined",
        }
    ]

    assert [event["type"] for event in published_events] == [
        "FLOW_ERROR",
        "FLOW_FINISHED",
    ]


def test_execute_flow_for_document_does_not_publish_unowned_file_ready(monkeypatch, caplog):
    async def _fake_execute_flow(**_kwargs):
        yield {
            "type": "FILE_READY",
            "details": {
                "download_url": "/api/files/c0ffee00-cafe-cafe-cafe-c0ffeec0ffee/download",
                "file_id": "c0ffee00-cafe-cafe-cafe-c0ffeec0ffee",
                "filename": "unowned.json",
            },
        }

    published_events = []
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(
            publish_sync=lambda _batch_uuid, event: published_events.append(event)
        ),
    )
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _fake_execute_flow)
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _user_id: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _session_id: None)
    monkeypatch.setattr(processor, "_validate_file_ownership", lambda _file_id, _owner: False)

    result = asyncio.run(
        processor._execute_flow_for_document(
            flow=SimpleNamespace(name="Batch Flow"),
            document_id=str(uuid4()),
            cognito_sub="auth-sub",
            batch_id=str(uuid4()),
            active_groups=[],
            db_user_id=7,
        )
    )

    assert result == ([], [], "none", [], None, None)
    assert published_events == []
    [denial_warning] = [
        record for record in caplog.records if record.getMessage().startswith("FILE_READY event ignored")
    ]
    assert denial_warning.levelno == logging.WARNING
    assert before_send({"message": denial_warning.getMessage()}, {"log_record": denial_warning}) is None


def test_execute_flow_for_document_fails_malformed_file_ready_details(monkeypatch):
    async def _fake_execute_flow(**_kwargs):
        yield {"type": "FILE_READY", "details": None}
        yield {"type": "SUPERVISOR_COMPLETE", "details": {"ok": True}}

    published_events = []
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(
            publish_sync=lambda _batch_uuid, event: published_events.append(event)
        ),
    )
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _fake_execute_flow)
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _user_id: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _session_id: None)

    with pytest.raises(
        processor.BatchFlowExecutionError,
        match="canonical result-file payload",
    ):
        asyncio.run(
            processor._execute_flow_for_document(
                flow=SimpleNamespace(name="Batch Flow"),
                document_id=str(uuid4()),
                cognito_sub="auth-sub",
                batch_id=str(uuid4()),
                active_groups=[],
                db_user_id=7,
            )
        )

    assert len(published_events) == 1
    assert published_events[0]["type"] == "BATCH_DOCUMENT_ERROR"


def test_execute_flow_for_document_strips_internal_payload_before_publish(monkeypatch):
    async def _fake_execute_flow(**_kwargs):
        yield {
            "type": "TOOL_COMPLETE",
            "data": {"step_id": "s-1"},
            "details": {"toolName": "ask_gene_specialist", "friendlyName": "Gene specialist complete"},
            "internal": {"tool_output": "{\"selected_gene\":\"TP53\"}"},
        }

    published_events = []
    batch_id = str(uuid4())
    document_id = str(uuid4())

    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(
            publish_sync=lambda _batch_uuid, event: published_events.append(event)
        ),
    )
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _fake_execute_flow)
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _user_id: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _session_id: None)

    result = asyncio.run(
        processor._execute_flow_for_document(
            flow=SimpleNamespace(name="Batch Flow"),
            document_id=document_id,
            cognito_sub="auth-sub",
            batch_id=batch_id,
            active_groups=[],
            db_user_id=7,
        )
    )

    assert result == ([], [], "none", [], None, None)
    assert len(published_events) == 1
    assert published_events[0]["type"] == "TOOL_COMPLETE"
    assert published_events[0]["batch_id"] == batch_id
    assert published_events[0]["document_id"] == document_id
    assert published_events[0]["step_id"] == "s-1"
    assert "internal" not in published_events[0]


@pytest.mark.parametrize(
    ("failure_at", "reporter_raises"),
    [("session", False), ("query", False), ("query", True)],
)
def test_validate_file_ownership_reports_database_failure(monkeypatch, caplog, failure_at, reporter_raises):
    from sqlalchemy.exc import OperationalError

    file_id = "private-file-id"
    curator = "private-curator-sub"
    path = "/private/output.tsv"
    sql = "SELECT * FROM private_outputs"
    error = OperationalError(sql, {"file_id": file_id, "curator": curator}, OSError(path))
    session_factory = Mock()
    if failure_at == "session":
        session_factory.side_effect = error
    else:
        session_factory.return_value.query.return_value.filter.return_value.first.side_effect = error
    monkeypatch.setattr(processor, "SessionLocal", session_factory)
    capture = Mock(side_effect=RuntimeError("private-reporter-error") if reporter_raises else None)
    monkeypatch.setattr(processor, "report_runtime_exception", capture)

    assert processor._validate_file_ownership(file_id, curator) is False

    capture.assert_called_once()
    (safe_error,), details = capture.call_args
    assert str(safe_error) == "Failed to verify batch file ownership"
    assert safe_error.__cause__ is safe_error.__context__ is None
    assert details == {
        "component": "batch",
        "operation": "validate_file_ownership",
        "tags": {"failure_type": "OperationalError"},
        "include_request": False,
    }
    records = [r for r in caplog.records if r.name == processor.__name__]
    assert any(r.levelno == logging.ERROR for r in records)
    assert all(r.sentry_skip_event and r.exc_info is None for r in records)
    for sensitive in (sql, file_id, curator, path, "private-reporter-error"):
        assert sensitive not in caplog.text


@pytest.mark.parametrize("record", [None, SimpleNamespace(curator_id="other-curator")])
def test_validate_file_ownership_denies_unowned_file_quietly(monkeypatch, caplog, record):
    session_factory = Mock()
    session_factory.return_value.query.return_value.filter.return_value.first.return_value = record
    monkeypatch.setattr(processor, "SessionLocal", session_factory)
    capture = Mock()
    monkeypatch.setattr(processor, "report_runtime_exception", capture)

    assert processor._validate_file_ownership("file-id", "expected-curator") is False

    capture.assert_not_called()
    assert all(r.sentry_skip_event for r in caplog.records if r.name == processor.__name__)


def test_unexpected_batch_failure_is_safe_and_has_batch_recovery_guidance():
    message = processor._batch_failure_message(RuntimeError("private provider exception payload"))
    assert "private provider" not in message
    assert "batch results" in message
    assert "restore" not in message.lower()


def test_batch_required_pdf_read_failure_has_safe_message():
    from agr_ai_curation_runtime.document_errors import DocumentReadError
    error = RuntimeError("PRIVATE SDK PAYLOAD")
    error.__cause__ = DocumentReadError("read_chunk")
    assert processor._batch_failure_message(error) == "There was an error reading the PDF. We couldn't continue the extraction."



def test_batch_pdf_read_failure_marks_document_failed_and_publishes_safe_error(monkeypatch):
    from agr_ai_curation_runtime.document_errors import DocumentReadError
    batch, batch_doc, flow = _build_batch_context()
    sessions = _checkpoint_factory(batch, batch_doc)
    published = []
    error = RuntimeError("PRIVATE PDF SOURCE")
    error.__cause__ = DocumentReadError("read_chunk")
    async def failed(**kwargs):
        if False:
            yield {}
        raise error
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", failed)
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _: None)
    monkeypatch.setattr(processor, "get_batch_broadcaster", lambda: SimpleNamespace(
        publish_sync=lambda _batch, event: published.append(event)))
    with pytest.raises(RuntimeError) as caught:
        processor._process_single_document(
            batch.id,
            batch_doc.id,
            flow,
            "auth-sub",
            stop_signal=processor._BatchStopSignal(batch.id),
            session_factory=sessions,
        )
    assert caught.value is error
    assert batch_doc.status == BatchDocumentStatus.FAILED
    assert batch.failed_documents == 1
    assert batch.completed_documents == 0
    errors = [event for event in published if event["type"] == "BATCH_DOCUMENT_ERROR"]
    assert errors
    assert errors[0]["details"]["error"] == processor._batch_failure_message(error)
    assert "PRIVATE" not in str(errors)


@pytest.mark.parametrize('status', ['review_pending', 'review_exhausted', 'interrupted'])
def test_review_stop_retains_source_without_success_or_error_alert(monkeypatch, status):
    batch, document, flow = _build_batch_context()
    published = []
    async def execute(**kwargs):
        assert kwargs['review_parent_scope_id'] == 'shared-batch-review'
        yield {'type': 'FLOW_FINISHED', 'data': {'status': status, 'review_reason': 'saved_review_stop',
            'review_details': {'episode_id': 'episode', 'result_ref': 'saved-source'}}}
    monkeypatch.setattr('src.lib.flows.executor.execute_flow', execute)
    monkeypatch.setattr(processor, 'get_batch_broadcaster', lambda: SimpleNamespace(
        publish_sync=lambda _, event: published.append(event)))
    processor._process_single_document(
        batch.id,
        document.id,
        flow,
        'auth-sub',
        stop_signal=processor._BatchStopSignal(batch.id),
        session_factory=_checkpoint_factory(batch, document),
    )
    assert document.status.value == status
    assert document.review_details['episode_id'] == 'episode'
    assert document.review_details['result_ref'] == 'saved-source'
    assert batch.completed_documents == 0 and batch.failed_documents == 0
    assert getattr(batch, status + '_documents') == 1
    assert document.output_status == 'none' and not document.result_files
    assert not any(event['type'] in {'BATCH_DOCUMENT_ERROR', 'FLOW_ERROR', 'RUN_ERROR', 'FILE_READY'} for event in published)


SET_ASIDE_SUMMARY = {
    "count": 1,
    "results": [{"extraction_result_id": "result-1", "node_id": "extract", "episode_id": "episode-1", "count": 1}],
    "outputs": [{"type": "FILE_READY", "formatter_node_id": "tsv-output", "file_id": "file-1",
                 "filename": "genes.tsv", "included": 0, "left_out": 1}],
    "left_out_of_outputs": 1,
    "included_in_outputs": 0,
}


def test_execute_flow_for_document_keeps_the_set_aside_summary_of_a_completed_run(monkeypatch):
    """ALL-1561: a paper whose review set a record aside finishes; the summary rides along."""

    async def _fake_execute_flow(**_kwargs):
        yield {"type": "FILE_READY", "details": {
            "file_id": "c0ffee00-cafe-cafe-cafe-c0ffeec0ffee", "filename": "genes.tsv",
            "download_url": "/api/files/c0ffee00-cafe-cafe-cafe-c0ffeec0ffee/download", "format": "tsv",
            "set_aside": {"included": 0, "left_out": 1}}}
        yield {"type": "FLOW_FINISHED",
               "data": {"status": "completed", "output_status": "complete", "set_aside": SET_ASIDE_SUMMARY}}

    monkeypatch.setattr(processor, "get_batch_broadcaster",
                        lambda: SimpleNamespace(publish_sync=lambda _batch_uuid, _event: None))
    monkeypatch.setattr(processor, "_validate_file_ownership", lambda *_args: True)
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _fake_execute_flow)
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _user_id: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _session_id: None)

    files, sessions, output_status, branches, set_aside, trace_id = asyncio.run(
        processor._execute_flow_for_document(
            flow=SimpleNamespace(name="Batch Flow"), document_id=str(uuid4()), cognito_sub="auth-sub",
            batch_id=str(uuid4()), active_groups=[], db_user_id=7,
        )
    )

    assert set_aside == SET_ASIDE_SUMMARY
    assert trace_id is None
    assert output_status == "complete" and sessions == [] and branches == []
    # Each file says whether the set-aside records are in it.
    assert files[0]["set_aside"] == {"included": 0, "left_out": 1}


@pytest.mark.parametrize("send_to_curation", [False, True])
def test_process_single_document_opt_in_send_to_curation_runs_after_completed_checkpoint(
    monkeypatch, send_to_curation
):
    from src.schemas.batch import BatchCurationSessionsResponse, BatchDocumentCurationSessionResult

    batch, batch_doc, flow = _build_batch_context()
    batch.send_to_curation = send_to_curation
    result_file = {
        "file_id": "00000000-0000-0000-0000-000000000123",
        "filename": "genes.tsv",
        "download_url": "/api/files/00000000-0000-0000-0000-000000000123/download",
    }
    published_events = []
    seen_doc_statuses: list[BatchDocumentStatus] = []

    async def _fake_execute_flow_for_document(**_kwargs):
        return ([result_file], [], "complete", [], None, None)

    def _fake_prepare_sync(**kwargs):
        seen_doc_statuses.append(batch_doc.status)
        batch_doc.review_session_ids = ["session-opt-in"]
        return BatchCurationSessionsResponse(
            batch_id=batch.id,
            flow_run_id=str(batch.id),
            prepared_session_ids=["session-opt-in"],
            created_count=1,
            documents=[
                BatchDocumentCurationSessionResult(
                    batch_document_id=batch_doc.id,
                    document_id=batch_doc.document_id,
                    status="created",
                    review_session_ids=["session-opt-in"],
                    adapter_keys=["gene"],
                )
            ],
        )

    prepare_spy = Mock(side_effect=_fake_prepare_sync)
    monkeypatch.setattr(processor, "_execute_flow_for_document", _fake_execute_flow_for_document)
    monkeypatch.setattr(processor, "prepare_batch_curation_sessions_sync", prepare_spy)
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda _bid, event: published_events.append(event)),
    )

    processor._process_single_document(
        batch_id=batch.id,
        batch_doc_id=batch_doc.id,
        flow=flow,
        cognito_sub="auth-sub",
        stop_signal=processor._BatchStopSignal(batch.id),
        session_factory=_checkpoint_factory(batch, batch_doc),
    )

    assert batch_doc.status == BatchDocumentStatus.COMPLETED
    assert batch_doc.result_files == [result_file]
    if send_to_curation:
        prepare_spy.assert_called_once()
        # Handoff MUST run strictly after Checkpoint 2 commits COMPLETED.
        assert seen_doc_statuses == [BatchDocumentStatus.COMPLETED]
        assert batch_doc.review_session_ids == ["session-opt-in"]
        handoff_events = [e for e in published_events if e.get("type") == "CURATION_HANDOFF_READY"]
        assert len(handoff_events) == 1
        assert handoff_events[0]["details"]["review_session_ids"] == ["session-opt-in"]
    else:
        prepare_spy.assert_not_called()
        assert batch_doc.review_session_ids is None


@pytest.fixture
def flow_with_handoff():
    return {
        "version": "1.1",
        "entry_node_id": "1",
        "nodes": [
            {"id": "1", "type": "agent", "data": {"agent_id": "pdf_extraction"}},
            {"id": "2", "type": "agent", "data": {"agent_id": "curation_handoff"}},
        ],
        "edges": [{"id": "e1", "source": "1", "target": "2", "role": "control_flow"}],
    }


def test_process_single_document_opt_in_does_not_mask_broken_zero_output_flow_and_emits_notice_on_skip(
    monkeypatch, flow_with_handoff
):
    from src.schemas.batch import BatchCurationSessionsResponse, BatchDocumentCurationSessionResult

    # 1. Broken files-only flow producing no output fails Checkpoint 2 even when send_to_curation=True.
    batch_broken, doc_broken, flow_broken = _build_batch_context()
    batch_broken.send_to_curation = True

    async def _fake_broken_execute(**_kwargs):
        return ([], [], "none", [], None, None)

    prepare_spy = Mock()
    monkeypatch.setattr(processor, "_execute_flow_for_document", _fake_broken_execute)
    monkeypatch.setattr(processor, "prepare_batch_curation_sessions_sync", prepare_spy)
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda _bid, _event: None),
    )

    with pytest.raises(processor.BatchFlowExecutionError, match="without a saved file or curation output"):
        processor._process_single_document(
            batch_id=batch_broken.id,
            batch_doc_id=doc_broken.id,
            flow=flow_broken,
            cognito_sub="auth-sub",
            stop_signal=processor._BatchStopSignal(batch_broken.id),
            session_factory=_checkpoint_factory(batch_broken, doc_broken),
        )
    prepare_spy.assert_not_called()
    assert doc_broken.status == BatchDocumentStatus.FAILED

    # 2. Completed files-only paper whose opt-in handoff skips (zero verified candidates)
    # preserves COMPLETED status and emits CURATION_HANDOFF_NOTICE.
    batch_ok, doc_ok, flow_ok = _build_batch_context()
    batch_ok.send_to_curation = True
    published_events = []
    result_file = {
        "file_id": "00000000-0000-0000-0000-000000000456",
        "filename": "genes.tsv",
        "download_url": "/api/files/00000000-0000-0000-0000-000000000456/download",
    }

    async def _fake_ok_execute(**_kwargs):
        return ([result_file], [], "complete", [], None, None)

    skip_spy = Mock(
        return_value=BatchCurationSessionsResponse(
            batch_id=batch_ok.id,
            flow_run_id=str(batch_ok.id),
            prepared_session_ids=[],
            skipped_count=1,
            documents=[
                BatchDocumentCurationSessionResult(
                    batch_document_id=doc_ok.id,
                    document_id=doc_ok.document_id,
                    status="skipped",
                    reason="No extracted records available for Review & Curate",
                )
            ],
        )
    )
    monkeypatch.setattr(processor, "_execute_flow_for_document", _fake_ok_execute)
    monkeypatch.setattr(processor, "prepare_batch_curation_sessions_sync", skip_spy)
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda _bid, event: published_events.append(event)),
    )

    processor._process_single_document(
        batch_id=batch_ok.id,
        batch_doc_id=doc_ok.id,
        flow=flow_ok,
        cognito_sub="auth-sub",
        stop_signal=processor._BatchStopSignal(batch_ok.id),
        session_factory=_checkpoint_factory(batch_ok, doc_ok),
    )

    skip_spy.assert_called_once()
    assert doc_ok.status == BatchDocumentStatus.COMPLETED
    assert doc_ok.result_files == [result_file]
    notice_events = [e for e in published_events if e.get("type") == "CURATION_HANDOFF_NOTICE"]
    assert len(notice_events) == 1
    assert notice_events[0]["details"]["status"] == "skipped"
    assert notice_events[0]["details"]["reason"] == "No extracted records available for Review & Curate"

    # 3. Flow that already has curation_handoff skips opt-in handoff.
    batch_handoff, doc_handoff, flow_handoff = _build_batch_context()
    batch_handoff.send_to_curation = True
    flow_handoff.flow_definition = flow_with_handoff
    skip_spy.reset_mock()
    processor._process_single_document(
        batch_id=batch_handoff.id,
        batch_doc_id=doc_handoff.id,
        flow=flow_handoff,
        cognito_sub="auth-sub",
        stop_signal=processor._BatchStopSignal(batch_handoff.id),
        session_factory=_checkpoint_factory(batch_handoff, doc_handoff),
    )
    skip_spy.assert_not_called()
    assert doc_handoff.review_details is None


@pytest.mark.parametrize("edit_flow", [False, True], ids=["unchanged", "handoff-added"])
def test_recovery_replays_pending_opt_in_handoff_before_completing_batch(
    monkeypatch, flow_with_handoff, edit_flow
):
    batch, batch_doc, flow = _build_batch_context()
    batch.flow_id = uuid4()
    batch.send_to_curation = True
    for marker, sessions in [
        ("pending", ["already-published"]),
        (None, None),
        ("skipped", None),
        ("failed", None),
    ]:
        batch.documents.append(
            SimpleNamespace(
                id=uuid4(),
                document_id=uuid4(),
                position=len(batch.documents),
                status=BatchDocumentStatus.COMPLETED,
                review_session_ids=sessions,
                review_details={"curation_handoff": {"status": marker}} if marker else None,
            )
        )
    batch.total_documents = len(batch.documents)

    checkpoints = _checkpoint_factory(batch, batch_doc)
    monkeypatch.setattr(
        processor,
        "_execute_flow_for_document",
        AsyncMock(return_value=([{"file_id": str(uuid4())}], [], "complete", [], None, None)),
    )
    monkeypatch.setattr(
        processor,
        "_run_opt_in_handoff_for_completed_document",
        Mock(side_effect=SystemExit("worker crashed")),
    )
    with pytest.raises(SystemExit, match="worker crashed"):
        processor._process_single_document(
            batch_id=batch.id,
            batch_doc_id=batch_doc.id,
            flow=flow,
            cognito_sub="auth-sub",
            stop_signal=processor._BatchStopSignal(batch.id),
            session_factory=checkpoints,
        )
    assert checkpoints.state["commits"] == 2
    assert batch_doc.status == BatchDocumentStatus.COMPLETED
    assert batch_doc.review_details == {"curation_handoff": {"status": "pending"}}
    assert batch_doc.review_session_ids is None

    if edit_flow:
        flow.flow_definition = flow_with_handoff

    fake_user = SimpleNamespace(id=batch.user_id, auth_sub="auth-sub")
    claim_db = Mock()
    claim_db.query.side_effect = [
        Mock(filter=Mock(return_value=Mock(first=Mock(return_value=flow)))),
        Mock(filter=Mock(return_value=Mock(first=Mock(return_value=fake_user)))),
    ]
    lease_owner = uuid4()
    plan = processor._prepare_claimed_batch_plan(
        claim_db,
        Mock(),
        batch,
        lease_owner,
    )
    assert plan is not None
    assert plan.pending_documents == ()
    assert len(plan.pending_handoff_documents) == 1
    assert plan.pending_handoff_documents[0].batch_doc_id == batch_doc.id

    call_order: list[str] = []

    def _fake_opt_in_replay(**kwargs):
        call_order.append(f"handoff:{kwargs['batch_doc_id']}")

    class _FakeBatchService:
        def __init__(self, _db):
            pass

        def complete_running_batch(self, batch_id, owner):
            call_order.append(f"complete:{batch_id}:{owner}")
            return True

    @contextmanager
    def _fake_db_session():
        fake_db = Mock()
        fake_db.get.return_value = batch
        yield fake_db

    monkeypatch.setattr(processor, "_run_opt_in_handoff_for_completed_document", _fake_opt_in_replay)
    monkeypatch.setattr(processor, "BatchService", _FakeBatchService)
    monkeypatch.setattr(processor, "get_db_session", _fake_db_session)

    processor._run_claimed_batch_plan(
        plan,
        stop_signal=processor._BatchStopSignal(batch.id),
        thread_observer=processor._BatchThreadObserver(processor.PeakThreadTracker()),
    )

    assert call_order == [
        f"handoff:{batch_doc.id}",
        f"complete:{batch.id}:{lease_owner}",
    ]


@pytest.fixture
def replay_context(monkeypatch):
    plan = processor._ClaimedBatchPlan(
        batch_id=uuid4(),
        lease_owner=uuid4(),
        user_id=7,
        cognito_sub="auth-sub",
        active_group_ids=(),
        flow_id=uuid4(),
        flow_user_id=7,
        flow_name="Replay",
        flow_definition={},
        total_documents=2,
        pending_documents=(),
        send_to_curation=True,
        pending_handoff_documents=tuple(
            processor._PendingBatchDocument(uuid4(), uuid4(), position) for position in range(2)
        ),
    )
    service = Mock(spec=BatchService)
    service.complete_running_batch.return_value = False
    report = Mock()
    monkeypatch.setattr(processor, "SessionLocal", Mock())
    monkeypatch.setattr(processor, "BatchService", Mock(return_value=service))
    monkeypatch.setattr(processor, "report_runtime_exception", report)
    return plan, service, report


@pytest.mark.parametrize(
    "trigger, stop_after, should_release",
    [
        (processor._BatchStopSignal.trigger_shutdown, 1, True),
        (processor._BatchStopSignal.trigger_shutdown, 2, True),
        (processor._BatchStopSignal.trigger_cancelled, 1, False),
        (processor._BatchStopSignal.trigger_lease_lost, 1, False),
    ],
)
def test_stop_during_handoff_replay(monkeypatch, replay_context, trigger, stop_after, should_release):
    replay_plan, service, report = replay_context
    signal = processor._BatchStopSignal(replay_plan.batch_id)
    replayed = []

    def replay(*, batch_doc_id, **_kwargs):
        replayed.append(batch_doc_id)
        if len(replayed) == stop_after:
            trigger(signal)

    monkeypatch.setattr(processor, "_run_opt_in_handoff_for_completed_document", replay)

    processor._run_claimed_batch_plan(
        replay_plan,
        stop_signal=signal,
        thread_observer=processor._BatchThreadObserver(processor.PeakThreadTracker()),
    )

    assert replayed == [doc.batch_doc_id for doc in replay_plan.pending_handoff_documents[:stop_after]]
    service.complete_running_batch.assert_not_called()
    report.assert_not_called()
    release = service.release_batch_lease_for_recovery
    if should_release:
        release.assert_called_once_with(replay_plan.batch_id, replay_plan.lease_owner)
    else:
        release.assert_not_called()


def test_shutdown_during_handoff_replay_survives_release_and_reporting_failures(
    monkeypatch, replay_context, caplog,
):
    replay_plan, service, report = replay_context
    signal = processor._BatchStopSignal(replay_plan.batch_id)
    replay = Mock(side_effect=lambda **_kwargs: signal.trigger_shutdown())
    release = service.release_batch_lease_for_recovery
    release.side_effect = RuntimeError("private-sql-value")
    report.side_effect = RuntimeError("private-reporter-detail")
    monkeypatch.setattr(processor, "_run_opt_in_handoff_for_completed_document", replay)

    processor._run_claimed_batch_plan(
        replay_plan,
        stop_signal=signal,
        thread_observer=processor._BatchThreadObserver(processor.PeakThreadTracker()),
    )

    replay.assert_called_once()
    service.complete_running_batch.assert_not_called()
    release.assert_called_once_with(replay_plan.batch_id, replay_plan.lease_owner)
    report.assert_called_once()
    (error,) = report.call_args.args
    assert str(error) == "Failed to release batch lease on shutdown"
    assert error.__context__ is error.__cause__ is None
    assert report.call_args.kwargs == {
        "component": "batch",
        "operation": "release_batch_lease_on_shutdown",
        "include_request": False,
    }
    assert "private-sql-value" not in caplog.text
    assert "private-reporter-detail" not in caplog.text


def test_a_completed_paper_with_set_aside_records_stores_its_summary(monkeypatch):
    batch, batch_doc, flow = _build_batch_context()
    result_file = {"file_id": "00000000-0000-0000-0000-000000000123", "filename": "genes.tsv",
                   "download_url": "/api/files/00000000-0000-0000-0000-000000000123/download",
                   "set_aside": {"included": 0, "left_out": 1}}

    async def _fake_execute_flow_for_document(**_kwargs):
        return ([result_file], [], "complete", [], SET_ASIDE_SUMMARY, None)

    monkeypatch.setattr(processor, "_execute_flow_for_document", _fake_execute_flow_for_document)
    processor._process_single_document(
        batch_id=batch.id,
        batch_doc_id=batch_doc.id,
        flow=flow,
        cognito_sub="auth-sub",
        stop_signal=processor._BatchStopSignal(batch.id),
        session_factory=_checkpoint_factory(batch, batch_doc),
    )

    assert batch_doc.status == BatchDocumentStatus.COMPLETED
    assert batch_doc.result_files == [result_file]
    assert batch_doc.review_details == {"set_aside": SET_ASIDE_SUMMARY}
    assert batch.completed_documents == 1


def test_cancel_stops_validator_in_its_own_loop_and_fences_later_work(monkeypatch):
    from threading import Event
    from src.lib.openai_agents import runner
    from src.lib.batch.cancellation import run_document_child

    started, cancelled = Event(), Event()
    late_call = Mock()

    batch_id = uuid4()
    stop_signal = processor._BatchStopSignal(batch_id)

    async def fake_model(*args, **kwargs):
        started.set()
        stop_signal.trigger_cancelled()
        try:
            await asyncio.wait_for(asyncio.Event().wait(), timeout=5)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def run_document(**kwargs):
        try:
            await asyncio.to_thread(runner.run_agent_sync_with_owned_openai_resources,
                                    SimpleNamespace(model=object()), input="validate", max_turns=2)
        finally:
            # The document's children inherit its stop even if scheduled during cleanup.
            with pytest.raises(asyncio.CancelledError):
                await run_document_child(late_call)

    monkeypatch.setattr(runner.Runner, "run", fake_model)
    monkeypatch.setattr(processor, "_execute_flow_for_document", run_document)
    with pytest.raises(processor.BatchCancelled):
        asyncio.run(
            processor._run_document_until_cancelled(
                batch_id=batch_id,
                stop_signal=stop_signal,
            )
        )
    assert started.is_set()
    assert cancelled.is_set()
    late_call.assert_not_called()


def test_batch_review_cleanup_reports_sanitized_failure(monkeypatch):
    from src.lib.validation_review import flow_steps

    secret = "fake-sensitive-database-parameters"
    monkeypatch.setattr(flow_steps.store, "SessionLocal", Mock(side_effect=RuntimeError(secret)))
    capture = Mock(return_value=True)
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", capture)
    with pytest.raises(RuntimeError, match=secret):
        flow_steps.interrupt_batch_document(run_id="batch", document_id="doc", owner_id="owner")
    capture.assert_called_once()
    (safe,), details = capture.call_args
    assert details["component"] == "validation_review"
    assert details["operation"] == "interrupt_batch_review"
    assert details["context"]["exception_type"] == "RuntimeError"
    assert secret not in str(safe)
    assert secret not in str(details)
    assert safe.__context__ is safe.__cause__ is None


def test_failed_flow_cleanup_is_reported_without_replacing_cancellation(monkeypatch):
    secret = "fake private failure during provider teardown"
    capture = Mock(return_value=True)
    batch_id = uuid4()
    stop_signal = processor._BatchStopSignal(batch_id)

    async def failing_cleanup(**kwargs):
        asyncio.get_running_loop().call_soon(stop_signal.trigger_cancelled)
        try:
            await asyncio.Event().wait()
        finally:
            raise RuntimeError(secret)

    monkeypatch.setattr(processor, "_execute_flow_for_document", failing_cleanup)
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", capture)
    with pytest.raises(processor.BatchCancelled):
        asyncio.run(
            processor._run_document_until_cancelled(
                batch_id=batch_id,
                stop_signal=stop_signal,
            )
        )
    capture.assert_called_once()
    (safe,), _ = capture.call_args
    assert secret not in str(safe)
    assert safe.__context__ is safe.__cause__ is None


def test_claimed_batch_skips_skipped_documents_without_running_them(monkeypatch):
    batch, pending_doc, flow = _build_batch_context()
    skipped_doc = SimpleNamespace(
        id=uuid4(),
        document_id=uuid4(),
        position=0,
        status=BatchDocumentStatus.SKIPPED,
        selected_file_ids=[],
        files_read=None,
        skip_reason="No files selected",
        result_files=None,
        output_status=None,
        review_session_ids=None,
        processing_time_ms=None,
        processed_at=None,
        error_message=None,
    )
    pending_doc.position = 1
    batch.documents = [skipped_doc, pending_doc]
    batch.flow_id = uuid4()
    batch.total_documents = 2
    batch.skipped_documents = 1
    batch.status = BatchStatus.RUNNING
    lease_owner = uuid4()
    batch.lease_owner = lease_owner
    batch.lease_expires_at = datetime.min.replace(tzinfo=timezone.utc)
    db = _DummyDB(
        batch=batch,
        batch_doc=pending_doc,
        flow=flow,
        user=SimpleNamespace(id=batch.user_id, auth_sub="auth-sub"),
    )
    @contextmanager
    def _fake_get_db_session():
        yield db

    processed: list[Any] = []

    def process_pending(*_args, **kwargs):
        assert kwargs["batch_doc_id"] == pending_doc.id
        processed.append(pending_doc)
        pending_doc.status = BatchDocumentStatus.COMPLETED

    monkeypatch.setattr(processor, "get_db_session", _fake_get_db_session)
    monkeypatch.setattr(processor, "_process_single_document", process_pending)

    processor.process_batch_task(batch.id)

    assert processed == [pending_doc]
    assert skipped_doc.status == BatchDocumentStatus.SKIPPED
    assert skipped_doc.skip_reason == "No files selected"


def test_resolve_reading_scope_fails_naming_removed_file_without_sentry_capture(monkeypatch, caplog):
    batch, batch_doc, flow = _build_batch_context()
    main_id = uuid4()
    removed_supp_id = uuid4()
    batch_doc.selected_file_ids = [str(main_id), str(removed_supp_id)]

    execute_results = iter([
        SimpleNamespace(first=lambda: SimpleNamespace(id=batch_doc.document_id, filename="paper.pdf")),
        SimpleNamespace(
            all=lambda: [
                SimpleNamespace(id=main_id, display_name="paper.pdf", status="ready"),
                SimpleNamespace(id=removed_supp_id, display_name="Table S1.xlsx", status="removed"),
            ]
        ),
    ])
    sessions = _checkpoint_factory(
        batch,
        batch_doc,
        execute_side_effect=lambda *_args, **_kwargs: next(execute_results),
    )
    published = []
    report_calls = []
    monkeypatch.setattr(
        processor,
        "_resolve_batch_document_reading_scope",
        _real_resolve_batch_document_reading_scope,
    )
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda _bid, event: published.append(event)),
    )
    monkeypatch.setattr(
        processor,
        "report_background_task_exception",
        lambda *args, **kwargs: report_calls.append((args, kwargs)),
    )

    with pytest.raises(processor.BatchSelectedFileUnavailableError, match="Table S1.xlsx") as exc_info:
        processor._process_single_document(
            batch.id,
            batch_doc.id,
            flow,
            "auth-sub",
            stop_signal=processor._BatchStopSignal(batch.id),
            session_factory=sessions,
        )

    assert batch_doc.status == BatchDocumentStatus.FAILED
    assert "Table S1.xlsx" in (batch_doc.error_message or "")
    assert "removed" in (batch_doc.error_message or "")
    assert published[-1]["type"] == "DOCUMENT_STATUS"
    assert published[-1]["status"] == "failed"
    assert "Table S1.xlsx" in published[-1]["error_message"]

    caplog.set_level(logging.WARNING, logger=processor.logger.name)
    processor._report_document_failure(exc_info.value, batch.id, batch_doc.id, batch_doc.document_id)
    assert report_calls == []
    assert "Table S1.xlsx" not in caplog.text


def test_resolve_reading_scope_never_falls_back_when_selected_file_ids_empty():
    batch, batch_doc, _flow = _build_batch_context()
    batch_doc.selected_file_ids = []

    with pytest.raises(
        processor.BatchSelectedFileUnavailableError,
        match="No selected files were recorded",
    ):
        _real_resolve_batch_document_reading_scope(Mock(), batch, batch_doc)


def test_review_stop_captures_and_persists_files_read_from_run_trace(monkeypatch):
    batch, document, flow = _build_batch_context()
    expected_files_read = [
        {
            "file_id": document.selected_file_ids[0],
            "file_name": "Table S1.xlsx",
            "role": "supplement",
            "converted_artifact_id": "art-1",
            "converted_artifact_sha256": "abc123",
            "removed": False,
        }
    ]
    files_read_calls = []

    async def execute(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-review-42"}}
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "review_pending",
                "review_reason": "saved_review_stop",
                "review_details": {"episode_id": "ep-1"},
            },
        }

    def fake_files_read(_db, **kwargs):
        files_read_calls.append(kwargs)
        return expected_files_read

    monkeypatch.setattr("src.lib.flows.executor.execute_flow", execute)
    monkeypatch.setattr(processor, "files_read_for_result", fake_files_read)
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_args, **_kwargs: None),
    )

    processor._process_single_document(
        batch.id,
        document.id,
        flow,
        "auth-sub",
        stop_signal=processor._BatchStopSignal(batch.id),
        session_factory=_checkpoint_factory(batch, document),
    )

    assert document.status == BatchDocumentStatus.REVIEW_PENDING
    assert document.files_read == expected_files_read
    assert files_read_calls == [
        {
            "owner_id": "auth-sub",
            "run_id": "trace-review-42",
            "document_id": str(document.document_id),
            "invocation_ids": None,
        }
    ]


def test_resolve_reading_scope_names_physically_deleted_file_from_selected_file_names():
    batch, batch_doc, _flow = _build_batch_context()
    deleted_id = uuid4()
    batch_doc.selected_file_ids = [str(deleted_id)]
    batch_doc.selected_file_names = {str(deleted_id): "Deleted Table S3.xlsx"}

    db = Mock()
    db.execute.side_effect = [
        SimpleNamespace(first=lambda: SimpleNamespace(id=batch_doc.document_id, filename="paper.pdf")),
        SimpleNamespace(all=lambda: []),
    ]

    with pytest.raises(
        processor.BatchSelectedFileUnavailableError,
        match=r"'Deleted Table S3\.xlsx' \(removed\)",
    ):
        _real_resolve_batch_document_reading_scope(db, batch, batch_doc)


def test_db_write_error_sanitizes_bound_filenames_before_logs_and_sentry(monkeypatch, caplog):
    from sqlalchemy.exc import OperationalError

    batch, raw_batch_doc, flow = _build_batch_context()
    private_name = "private_assay_table_s9.xlsx"
    db_exc = OperationalError(
        "UPDATE batch_documents SET files_read = %(files_read)s",
        {"files_read": [{"file_name": private_name}]},
        RuntimeError(f"write failed for {private_name}"),
    )

    class _ExpiringBatchDoc:
        def __init__(self, inner):
            object.__setattr__(self, "_inner", inner)
            object.__setattr__(self, "_expired", False)

        def expire(self):
            object.__setattr__(self, "_expired", True)

        def reload(self):
            object.__setattr__(self, "_expired", False)

        def __getattr__(self, name):
            if object.__getattribute__(self, "_expired"):
                raise RuntimeError(f"Accessed expired ORM attribute '{name}' after rollback")
            return getattr(object.__getattribute__(self, "_inner"), name)

        def __setattr__(self, name, value):
            setattr(object.__getattribute__(self, "_inner"), name, value)

    batch_doc = _ExpiringBatchDoc(raw_batch_doc)
    batch.documents = [batch_doc]

    commit_state = {"commits": 0, "opened": 0, "active": 0}

    class _FailingCommitCheckpointSession:
        def __init__(self):
            self._uncommitted = False
            self._closed = False
            commit_state["opened"] += 1
            commit_state["active"] += 1

        def get(self, model, _identifier):
            if model is processor.Batch:
                return batch
            if model is processor.BatchDocument:
                batch_doc.reload()
                return batch_doc
            return None

        def refresh(self, _obj, **_kwargs):
            batch_doc.reload()
            return None

        def commit(self):
            commit_state["commits"] += 1
            if commit_state["commits"] >= 2:
                self._uncommitted = True
                raise db_exc

        def close(self):
            if not self._closed:
                self._closed = True
                commit_state["active"] -= 1
                if self._uncommitted:
                    raw_batch_doc.status = BatchDocumentStatus.PROCESSING
                batch_doc.expire()

    async def _fake_execute_flow_for_document(**_kwargs):
        assert commit_state["active"] == 0
        return (
            [
                {
                    "file_id": "00000000-0000-0000-0000-000000000123",
                    "filename": "result.json",
                    "download_url": "/api/files/00000000-0000-0000-0000-000000000123/download",
                }
            ],
            [],
            "complete",
            [],
            None,
            None,
        )

    sentry_calls = []
    monkeypatch.setattr(processor, "_execute_flow_for_document", _fake_execute_flow_for_document)
    monkeypatch.setattr(
        processor,
        "report_background_task_exception",
        lambda exc, **kwargs: sentry_calls.append((exc, kwargs)),
    )
    caplog.set_level(logging.ERROR, logger=processor.logger.name)

    processor._process_claimed_document(
        batch_id=batch.id,
        batch_doc_id=batch_doc.id,
        document_id=batch_doc.document_id,
        flow=flow,
        cognito_sub="auth-sub",
        lease_owner=None,
        stop_signal=processor._BatchStopSignal(batch.id),
        session_factory=_FailingCommitCheckpointSession,
    )

    assert commit_state["opened"] >= 4
    assert commit_state["active"] == 0
    assert sentry_calls
    for reported_exc, reported_kwargs in sentry_calls:
        assert isinstance(reported_exc, RuntimeError)
        assert reported_exc.__cause__ is None
        assert reported_exc.__context__ is None
        assert "OperationalError" in str(reported_exc)
        assert private_name not in str(reported_exc)
        assert private_name not in str(reported_kwargs)
    assert private_name not in caplog.text


def test_execute_flow_for_document_does_not_log_raw_sqlalchemy_params(monkeypatch, caplog):
    from sqlalchemy.exc import OperationalError

    private_name = "private_flow_table_s7.xlsx"
    db_exc = OperationalError(
        "SELECT * FROM pdf_document_files WHERE display_name = %(name)s",
        {"name": private_name},
        RuntimeError(f"query failed for {private_name}"),
    )

    async def _failing_flow(**_kwargs):
        if False:
            yield {}
        raise db_exc

    published = []
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _failing_flow)
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda _bid, evt: published.append(evt)),
    )
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _uid: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _sid: None)
    caplog.set_level(logging.ERROR, logger=processor.logger.name)

    with pytest.raises(OperationalError):
        asyncio.run(
            processor._execute_flow_for_document(
                flow=SimpleNamespace(name="Batch Flow"),
                document_id=str(uuid4()),
                cognito_sub="auth-sub",
                batch_id=str(uuid4()),
                active_groups=[],
                db_user_id=7,
            )
        )

    assert "OperationalError" in caplog.text
    assert private_name not in caplog.text
    assert published and private_name not in str(published)


@pytest.mark.parametrize("outcome_mode", ["review_pending", "completed"])
@pytest.mark.parametrize("error_kind", ["integrity", "sqlalchemy"])
def test_files_read_lookup_failure_fails_document_without_masking_provenance(
    monkeypatch,
    outcome_mode,
    error_kind,
    caplog,
):
    from sqlalchemy.exc import OperationalError
    from src.lib.document_files.files_read import FilesReadIntegrityError

    batch, document, flow = _build_batch_context()
    private_name = "private_provenance_table_s4.xlsx"

    async def execute(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-files-read-err"}}
        if outcome_mode == "review_pending":
            yield {
                "type": "FLOW_FINISHED",
                "data": {
                    "status": "review_pending",
                    "review_reason": "Needs curator signoff",
                    "review_details": {"episode_id": "ep-99"},
                },
            }
        else:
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

    if error_kind == "integrity":
        lookup_error: Exception = FilesReadIntegrityError(
            "Files-read history integrity check failed"
        )
    else:
        lookup_error = OperationalError(
            "SELECT * FROM agent_history_events WHERE file = %(name)s",
            {"name": private_name},
            RuntimeError(f"db read failed for {private_name}"),
        )

    sentry_reports = []
    monkeypatch.setattr("src.lib.flows.executor.execute_flow", execute)
    monkeypatch.setattr(
        processor,
        "files_read_for_result",
        Mock(side_effect=lookup_error),
    )
    monkeypatch.setattr(
        processor,
        "report_background_task_exception",
        lambda exc, **kwargs: sentry_reports.append((exc, kwargs)),
    )
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_args, **_kwargs: None),
    )
    caplog.set_level(logging.ERROR, logger=processor.logger.name)

    processor._process_claimed_document(
        batch_id=batch.id,
        batch_doc_id=document.id,
        document_id=document.document_id,
        flow=flow,
        cognito_sub="auth-sub",
        lease_owner=None,
        stop_signal=processor._BatchStopSignal(batch.id),
        session_factory=_checkpoint_factory(batch, document),
    )

    assert document.status == BatchDocumentStatus.FAILED
    assert batch.failed_documents == 1
    assert batch.completed_documents == 0
    assert document.files_read is None
    assert len(sentry_reports) == 1
    reported_exc, reported_kwargs = sentry_reports[0]
    if error_kind == "integrity":
        assert isinstance(reported_exc, FilesReadIntegrityError)
    else:
        assert isinstance(reported_exc, RuntimeError)
        assert reported_exc.__cause__ is None
        assert reported_exc.__context__ is None
        assert "OperationalError" in str(reported_exc)
        assert private_name not in str(reported_exc)
        assert private_name not in str(reported_kwargs)
        assert private_name not in caplog.text
        assert private_name not in (document.error_message or "")


def test_execute_flow_for_document_closes_generator_inside_reading_scope(monkeypatch):
    scope_at_close = []
    doc_id = str(uuid4())
    file_id = str(uuid4())
    expected_scope = SelectedFilesScope(doc_id, frozenset({file_id}))

    async def _fake_execute_flow(**_kwargs):
        try:
            yield {"type": "FILE_READY", "details": None}
        finally:
            scope_at_close.append(current_reading_scope())

    monkeypatch.setattr("src.lib.flows.executor.execute_flow", _fake_execute_flow)
    monkeypatch.setattr(
        processor,
        "get_batch_broadcaster",
        lambda: SimpleNamespace(publish_sync=lambda *_args, **_kwargs: None),
    )
    monkeypatch.setattr("src.lib.context.set_current_user_id", lambda _uid: None)
    monkeypatch.setattr("src.lib.context.set_current_session_id", lambda _sid: None)

    with processor.reading_scope(expected_scope):
        with pytest.raises(processor.BatchFlowExecutionError, match="canonical result-file payload"):
            asyncio.run(
                processor._execute_flow_for_document(
                    flow=SimpleNamespace(name="Batch Flow"),
                    document_id=doc_id,
                    cognito_sub="auth-sub",
                    batch_id=str(uuid4()),
                    active_groups=[],
                    db_user_id=7,
                )
            )

    assert scope_at_close == [expected_scope]


def test_report_document_failure_respects_ai_curation_sentry_captured_flag(monkeypatch, caplog):
    report_calls = []
    monkeypatch.setattr(
        processor,
        "report_background_task_exception",
        lambda *args, **kwargs: report_calls.append((args, kwargs)),
    )
    error = RuntimeError("sensitive original error already captured by review facade")
    setattr(error, "_ai_curation_sentry_captured", True)

    caplog.set_level(logging.WARNING, logger=processor.logger.name)
    processor._report_document_failure(error, uuid4(), uuid4(), uuid4())

    assert report_calls == []
    assert "sensitive original error" not in caplog.text
    assert any(
        "upstream Sentry reporting" in record.getMessage() and record.sentry_skip_event is True
        for record in caplog.records
    )
