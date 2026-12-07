"""Unit tests for durable PDF job service helpers."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from src.lib.pdf_jobs import service as service_module
from src.lib.pipeline.processing_receipt import PDF_PROCESSING_RECEIPT_KEY, PDFProcessingReceipt
from src.models.sql.pdf_document import PDFDocument
from src.models.sql.pdf_processing_job import PdfJobStatus, PdfProcessingJob
from tests.pdf_document_test_support import new_paper


class _ScalarResult:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row

    def scalar_one(self):
        return self._row

    def scalars(self):
        return self

    def all(self):
        return self._row


class _FakeSession:
    def __init__(self, responses, *, commit_error: Exception | None = None):
        self.responses = list(responses) if isinstance(responses, list) else [responses]
        self.commit_error = commit_error
        self.commit_calls = 0
        self.refresh_calls = 0
        self.rollback_calls = 0
        self.closed = False
        self.added = []
        self.flush_calls = 0
        self.statements = []

    def execute(self, statement, *_args, **_kwargs):
        self.statements.append(statement)
        if not self.responses:
            raise AssertionError("unexpected query")
        response = self.responses.pop(0)
        if callable(response):
            response = response(self)
        if isinstance(response, Exception):
            raise response
        return _ScalarResult(response)

    def add(self, row):
        self.added.append(row)

    def begin_nested(self):
        return nullcontext()

    def flush(self):
        self.flush_calls += 1
        for row in self.added:
            if getattr(row, "id", None) is None:
                row.id = uuid4()

    def commit(self):
        self.commit_calls += 1
        if self.commit_error is not None:
            raise self.commit_error

    def refresh(self, row):
        self.refresh_calls += 1
        if getattr(row, "id", None) is None:
            row.id = uuid4()
        now = datetime.now(timezone.utc)
        if hasattr(row, "created_at") and getattr(row, "created_at", None) is None:
            row.created_at = now
        if hasattr(row, "updated_at") and getattr(row, "updated_at", None) is None:
            row.updated_at = now

    def rollback(self):
        self.rollback_calls += 1

    def close(self):
        self.closed = True


def _build_job(*, status: str) -> PdfProcessingJob:
    now = datetime.now(timezone.utc)
    return PdfProcessingJob(
        id=uuid4(),
        document_id=uuid4(),
        user_id=42,
        filename="paper.pdf",
        status=status,
        current_stage="parsing",
        progress_percentage=35,
        message="Still running",
        process_id=None,
        cancel_requested=status == PdfJobStatus.CANCEL_REQUESTED.value,
        error_message=None,
        metadata_json=None,
        created_at=now - timedelta(hours=5),
        started_at=now - timedelta(hours=4),
        updated_at=now - timedelta(hours=3),
        completed_at=None,
    )


def _build_document(job: PdfProcessingJob, *, status: str = "processing") -> PDFDocument:
    return new_paper(
        id=job.document_id,
        filename=job.filename or "paper.pdf",
        file_path=f"/tmp/{job.document_id}.pdf",
        file_hash=str(job.document_id).replace("-", ""),
        file_size=100,
        page_count=1,
        user_id=job.user_id,
        status=status,
        processing_started_at=None,
        processing_completed_at=None,
        error_message=None,
    )


def test_get_job_by_id_returns_none_when_missing(monkeypatch):
    session = _FakeSession(None)
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    assert service_module.get_job_by_id(job_id=uuid4()) is None
    assert session.commit_calls == 0
    assert session.refresh_calls == 0
    assert session.closed is True


@pytest.mark.parametrize("reader", ["get_job", "get_job_by_id", "get_latest_job_for_document"])
@pytest.mark.parametrize(
    ("job_status", "document_status", "expected_stage"),
    [
        (PdfJobStatus.RUNNING.value, "processing", "parsing"),
        (PdfJobStatus.PENDING.value, "pending", "pending"),
    ],
)
def test_single_job_readers_reconcile_stale_nonterminal_job(
    monkeypatch,
    reader,
    job_status,
    document_status,
    expected_stage,
):
    job = _build_job(status=job_status)
    if job_status == PdfJobStatus.PENDING.value:
        job.current_stage = "pending"
        job.started_at = None
    document = _build_document(job, status=document_status)
    session = _FakeSession([job, document, job])

    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    monkeypatch.setattr(service_module, "_stale_timeout_seconds", lambda: 60)

    if reader == "get_job":
        response = service_module.get_job(job_id=job.id, user_id=job.user_id)
    elif reader == "get_job_by_id":
        response = service_module.get_job_by_id(job_id=job.id)
    else:
        response = service_module.get_latest_job_for_document(
            document_id=job.document_id,
            user_id=job.user_id,
        )

    assert response is not None
    assert response.job_id == str(job.id)
    assert response.status == PdfJobStatus.FAILED.value
    assert response.current_stage == expected_stage
    assert response.error_message == (
        "Job marked failed automatically after stale inactivity; "
        "likely interrupted before terminal state update"
    )
    assert response.metadata is not None
    receipt = response.metadata[PDF_PROCESSING_RECEIPT_KEY]
    assert receipt["outcome"] == "failed"
    assert receipt["stages"]["total"]["status"] == "failed"
    assert session.commit_calls == 1
    assert session.refresh_calls == 1
    assert document.status == "failed"
    assert document.processing_started_at == job.started_at
    assert document.processing_completed_at == job.completed_at
    assert document.error_message == response.error_message
    assert document.main_file.status == "failed"
    assert document.main_file.error_message == response.error_message
    assert session.closed is True


def test_list_jobs_reconciles_stale_cancel_requested_job(monkeypatch):
    job = _build_job(status=PdfJobStatus.CANCEL_REQUESTED.value)
    document = _build_document(job)
    session = _FakeSession([[job], document, job, 1, [job]])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    monkeypatch.setattr(service_module, "_stale_timeout_seconds", lambda: 60)

    response = service_module.list_jobs(user_id=job.user_id)

    assert response.total == 1
    assert response.jobs[0].status == PdfJobStatus.CANCELLED.value
    assert response.jobs[0].metadata is not None
    receipt = response.jobs[0].metadata[PDF_PROCESSING_RECEIPT_KEY]
    assert receipt["outcome"] == "cancelled"
    assert document.status == "failed"
    assert document.processing_completed_at == job.completed_at
    assert document.error_message == "Cancellation finalized automatically after stale inactivity"
    assert document.main_file.status == "failed"
    assert session.commit_calls == 1


def test_list_jobs_filters_by_document_id_before_pagination_and_skips_window_for_active_only(
    monkeypatch,
):
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    target_doc_id = job.document_id
    session = _FakeSession([[], 1, [job]])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    monkeypatch.setattr(service_module, "_stale_timeout_seconds", lambda: 60)

    response = service_module.list_jobs(
        user_id=job.user_id,
        statuses=["pending", "running", "cancel_requested"],
        document_id=target_doc_id,
        limit=10,
        offset=5,
    )

    assert response.total == 1
    assert len(response.jobs) == 1
    assert response.jobs[0].document_id == str(target_doc_id)
    assert len(session.statements) == 3

    compiled_sql = [str(stmt.compile()) for stmt in session.statements]
    # All three statements (stale reconcile, count, paginated rows) scope to document_id
    # and skip the history window_days created_at cutoff for strictly active-status queries.
    for sql, stmt in zip(compiled_sql, session.statements, strict=True):
        assert "pdf_processing_jobs.user_id =" in sql
        assert "pdf_processing_jobs.document_id =" in sql
        assert "pdf_processing_jobs.created_at >=" not in sql
        assert target_doc_id in stmt.compile().params.values()

    rows_sql = compiled_sql[2]
    assert rows_sql.index("pdf_processing_jobs.document_id =") < rows_sql.index("LIMIT")
    assert "OFFSET" in rows_sql


def test_list_jobs_keeps_history_window_for_unfiltered_or_terminal_status_queries(monkeypatch):
    doc_id = uuid4()
    for statuses in (None, ["completed"], ["running", "completed"]):
        session = _FakeSession([[], 0, []])
        monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
        monkeypatch.setattr(service_module, "_stale_timeout_seconds", lambda: 60)

        service_module.list_jobs(
            user_id=42,
            statuses=statuses,
            document_id=doc_id,
        )

        compiled_sql = [str(stmt.compile()) for stmt in session.statements]
        for sql in compiled_sql:
            assert "pdf_processing_jobs.created_at >=" in sql
            assert "pdf_processing_jobs.document_id =" in sql


@pytest.mark.parametrize("terminal_status", ["completed", "failed"])
def test_stale_job_reconciliation_leaves_terminal_document_unchanged(
    monkeypatch,
    terminal_status,
):
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    document = _build_document(job, status=terminal_status)
    completed_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    document.processing_started_at = completed_at - timedelta(hours=1)
    document.processing_completed_at = completed_at
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    monkeypatch.setattr(service_module, "_stale_timeout_seconds", lambda: 60)

    response = service_module.get_job_by_id(job_id=job.id)

    assert response is not None
    assert response.status == PdfJobStatus.FAILED.value
    assert document.status == terminal_status
    assert document.processing_started_at == completed_at - timedelta(hours=1)
    assert document.processing_completed_at == completed_at
    assert document.error_message is None
    assert session.commit_calls == 1


@pytest.mark.parametrize(
    ("finalizer", "expected_job_status", "expected_error"),
    [
        ("failed", PdfJobStatus.FAILED.value, "Extractor crashed"),
        ("cancelled", PdfJobStatus.CANCELLED.value, "Curator cancelled"),
    ],
)
def test_explicit_terminal_finalizers_reconcile_document(
    monkeypatch,
    finalizer,
    expected_job_status,
    expected_error,
):
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    document = _build_document(job)
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    if finalizer == "failed":
        response = service_module.mark_failed(job_id=job.id, message=expected_error)
    else:
        response = service_module.mark_cancelled(job_id=job.id, reason=expected_error)

    assert response is not None
    assert response.status == expected_job_status
    assert document.status == "failed"
    assert document.processing_started_at == job.started_at
    assert document.processing_completed_at == job.completed_at
    assert document.error_message == expected_error
    assert response.metadata is not None
    receipt = response.metadata[PDF_PROCESSING_RECEIPT_KEY]
    assert receipt["outcome"] == (
        "cancelled" if finalizer == "cancelled" else "failed"
    )
    assert receipt["stages"]["total"]["status"] == receipt["outcome"]
    assert session.commit_calls == 1


@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_job_finalizes_observed_provider_stages_at_its_durable_boundaries(monkeypatch, outcome):
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    session = _FakeSession(job)
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    observed = PDFProcessingReceipt(document_id=str(job.document_id))
    observed.record_figure_locator_batch_count(2)
    observed.record_stage(
        "figure_locator", status="failed", started_at=job.started_at,
        completed_at=job.started_at + timedelta(seconds=1), duration_ms=1000,
    )
    kwargs = {
        "job_id": job.id,
        "metadata": {PDF_PROCESSING_RECEIPT_KEY: observed.to_dict()},
        "reconcile_document": False,
    }
    if outcome == "failed":
        result = service_module.mark_failed(message="Import timed out", **kwargs)
    else:
        result = service_module.mark_cancelled(reason="Cancelled by curator", **kwargs)

    receipt = result.metadata[PDF_PROCESSING_RECEIPT_KEY]
    assert receipt["outcome"] == outcome
    assert receipt["started_at"] == job.started_at.isoformat()
    assert receipt["completed_at"] == job.completed_at.isoformat()
    assert receipt["stages"]["total"]["duration_ms"] == round(
        (job.completed_at - job.started_at).total_seconds() * 1000, 1
    )
    assert receipt["stages"]["figure_locator"] == observed.to_dict()["stages"]["figure_locator"]


def test_mark_completed_atomically_preserves_detailed_receipt_in_api_metadata(monkeypatch):
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    session = _FakeSession(job)
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    detailed_receipt = {
        "schema_version": 1,
        "outcome": "completed",
        "selection": {"cache_hit": True},
        "stages": {"external_request": {"status": "completed", "duration_ms": 12.3}},
    }

    response = service_module.mark_completed(
        job_id=job.id,
        metadata={PDF_PROCESSING_RECEIPT_KEY: detailed_receipt},
    )

    assert response is not None
    assert response.metadata == {PDF_PROCESSING_RECEIPT_KEY: detailed_receipt}
    assert job.metadata_json == response.metadata
    assert session.commit_calls == 1


def test_mark_failed_atomically_preserves_detailed_receipt_in_api_metadata(monkeypatch):
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    document = _build_document(job)
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    detailed_receipt = {
        "schema_version": 1,
        "outcome": "failed",
        "selection": {"extraction_method": "pdf_service"},
        "stages": {
            "external_request": {
                "status": "failed",
                "duration_ms": 456.7,
            }
        },
    }

    response = service_module.mark_failed(
        job_id=job.id,
        message="extractor failed",
        metadata={PDF_PROCESSING_RECEIPT_KEY: detailed_receipt},
    )

    assert response is not None
    assert response.metadata == {PDF_PROCESSING_RECEIPT_KEY: detailed_receipt}
    assert job.metadata_json == response.metadata
    assert document.status == "failed"
    assert session.commit_calls == 1


def test_terminal_reconciliation_honors_configured_document_error_limit(monkeypatch):
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    document = _build_document(job)
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    monkeypatch.setenv("PDF_DOCUMENT_ERROR_MESSAGE_MAX_CHARS", "7")

    response = service_module.mark_failed(job_id=job.id, message="extractor crashed")

    assert response is not None
    assert response.error_message == "extractor crashed"
    assert document.error_message == "extract"


@pytest.mark.parametrize(
    ("configured_limit", "expected_limit"),
    [(None, 2000), ("37", 37), ("2500", 2500)],
)
def test_mark_failed_honors_job_error_retention_limit(
    monkeypatch, configured_limit, expected_limit
):
    monkeypatch.delenv("PDF_JOB_ERROR_MESSAGE_MAX_CHARS", raising=False)
    if configured_limit is not None:
        monkeypatch.setenv("PDF_JOB_ERROR_MESSAGE_MAX_CHARS", configured_limit)
    monkeypatch.setenv("PDF_DOCUMENT_ERROR_MESSAGE_MAX_CHARS", "11")
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    document = _build_document(job)
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    message = "Extractor failure detail. " * 200

    response = service_module.mark_failed(job_id=job.id, message=message)

    assert response is not None
    assert job.error_message == message[:expected_limit]
    assert job.message == message[:expected_limit]
    assert response.error_message == message[:expected_limit]
    assert response.message == message[:expected_limit]
    assert document.error_message == message[:11]
    assert session.commit_calls == 1


@pytest.mark.parametrize("finalizer", ["failed", "cancelled"])
def test_explicit_terminal_finalizers_leave_completed_document_unchanged(
    monkeypatch,
    finalizer,
):
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    document = _build_document(job, status="completed")
    completed_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    document.processing_started_at = completed_at - timedelta(hours=1)
    document.processing_completed_at = completed_at
    document.error_message = None
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    if finalizer == "failed":
        response = service_module.mark_failed(job_id=job.id, message="Late failure")
    else:
        response = service_module.mark_cancelled(job_id=job.id, reason="Late cancellation")

    assert response is not None
    assert document.status == "completed"
    assert document.processing_started_at == completed_at - timedelta(hours=1)
    assert document.processing_completed_at == completed_at
    assert document.error_message is None
    assert session.commit_calls == 1


def test_repeated_finalizer_reconciles_from_durable_first_terminal_winner(monkeypatch):
    job = _build_job(status=PdfJobStatus.CANCELLED.value)
    job.completed_at = datetime.now(timezone.utc)
    job.message = "Original cancellation"
    document = _build_document(job)
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    response = service_module.mark_failed(job_id=job.id, message="Late failure")

    assert response is not None
    assert response.status == PdfJobStatus.CANCELLED.value
    assert response.message == "Original cancellation"
    assert document.status == "failed"
    assert document.error_message == "Original cancellation"
    assert session.commit_calls == 1


def test_no_job_orphan_dry_run_reports_without_writes():
    now = datetime(2026, 8, 27, 12, tzinfo=timezone.utc)
    document = new_paper(
        id=uuid4(),
        filename="private-paper.pdf",
        file_path="private-paper.pdf",
        file_hash=uuid4().hex,
        file_size=100,
        page_count=1,
        user_id=42,
        status="pending",
        upload_timestamp=now - timedelta(days=7),
    )
    # The selection, then the report-only query for processed papers (skipped).
    session = _FakeSession([[document], []])

    summary = service_module._reconcile_pending_documents_without_jobs(
        session,
        apply=False,
        cutoff=now - timedelta(days=1),
        batch_size=25,
        now=now,
    )

    assert summary.dry_run is True
    assert summary.qualifying_count == 1
    assert summary.records[0].status == "would_fail"
    assert summary.records[0].job_id is None
    assert "private-paper.pdf" not in str(summary.to_json())
    assert session.added == []
    assert session.flush_calls == 0
    compiled = str(session.statements[0])
    assert "pdf_documents.status" in compiled
    assert "pdf_documents.upload_timestamp" in compiled
    assert "NOT (EXISTS" in compiled
    assert "pdf_processing_jobs.document_id = pdf_documents.id" in compiled
    # Only papers whose main file was never processed can be failed (processed papers are skipped).
    assert "pdf_document_files.role" in compiled
    assert "pdf_document_files.processed_json_path IS NOT NULL" in compiled
    assert "pdf_document_files.pdfx_json_path IS NOT NULL" in compiled
    assert "pdf_document_files.chunk_index_start IS NOT NULL" in compiled
    assert summary.skipped == ()


def test_no_job_orphan_apply_creates_canonical_failed_job_and_reconciles_document():
    now = datetime(2026, 8, 27, 12, tzinfo=timezone.utc)
    document = new_paper(
        id=uuid4(),
        filename="paper.pdf",
        file_path="paper.pdf",
        file_hash=uuid4().hex,
        file_size=100,
        page_count=1,
        user_id=42,
        status="pending",
        upload_timestamp=now - timedelta(days=7),
        error_message=None,
    )
    session = _FakeSession(
        [
            [document],
            document,
            lambda current_session: current_session.added[-1],
            [],
        ]
    )

    summary = service_module._reconcile_pending_documents_without_jobs(
        session,
        apply=True,
        cutoff=now - timedelta(days=1),
        batch_size=25,
        now=now,
    )

    assert summary.dry_run is False
    assert summary.qualifying_count == 1
    assert summary.records[0].status == "failed"
    assert summary.records[0].job_id is not None
    job = session.added[0]
    assert job.status == PdfJobStatus.FAILED.value
    assert job.error_message == service_module.NO_JOB_ORPHAN_FAILURE_MESSAGE
    assert job.started_at == document.upload_timestamp
    assert job.completed_at == now
    assert job.metadata_json[PDF_PROCESSING_RECEIPT_KEY]["outcome"] == "failed"
    assert document.status == "failed"
    assert document.processing_started_at == document.upload_timestamp
    assert document.processing_completed_at == now
    assert document.error_message == service_module.NO_JOB_ORPHAN_FAILURE_MESSAGE


def test_no_job_orphan_repair_is_idempotent_when_no_pending_no_job_rows_remain():
    now = datetime(2026, 8, 27, 12, tzinfo=timezone.utc)
    session = _FakeSession([[], []])

    summary = service_module._reconcile_pending_documents_without_jobs(
        session,
        apply=True,
        cutoff=now - timedelta(days=1),
        batch_size=25,
        now=now,
    )

    assert summary.qualifying_count == 0
    assert session.added == []
    assert session.flush_calls == 0


def test_no_job_orphan_repair_retries_transient_database_failure(monkeypatch):
    failure = OperationalError("select", {}, RuntimeError("transient"))
    failed_session = _FakeSession([failure])
    successful_session = _FakeSession([[], []])
    sessions = iter((failed_session, successful_session))
    monkeypatch.setattr(service_module, "SessionLocal", lambda: next(sessions))
    monkeypatch.setattr(
        service_module,
        "get_pdf_no_job_orphan_threshold_seconds",
        lambda: 86400,
    )
    monkeypatch.setattr(
        service_module,
        "get_pdf_no_job_orphan_batch_size",
        lambda: 10,
    )
    monkeypatch.setattr(
        service_module,
        "get_pdf_no_job_orphan_repair_timeout_seconds",
        lambda: 30,
    )
    monkeypatch.setattr(
        service_module,
        "get_pdf_no_job_orphan_repair_retry_count",
        lambda: 1,
    )

    summary = service_module.reconcile_pending_documents_without_jobs(
        apply=False,
        now=datetime(2026, 8, 27, 12, tzinfo=timezone.utc),
    )

    assert summary.qualifying_count == 0
    assert failed_session.rollback_calls == 1
    assert failed_session.closed is True
    assert successful_session.rollback_calls == 1
    assert successful_session.closed is True


def test_terminal_reconciliation_rejects_missing_failure_message(monkeypatch):
    job = _build_job(status=PdfJobStatus.FAILED.value)
    job.completed_at = datetime.now(timezone.utc)
    job.message = None
    job.error_message = None
    document = _build_document(job)
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    with pytest.raises(ValueError, match=f"Terminal job {job.id} has no failure message"):
        service_module.mark_failed(job_id=job.id, message="Late failure")

    assert session.commit_calls == 0
    assert session.rollback_calls == 1
    assert document.status == "processing"


def test_terminal_reconciliation_rejects_missing_completed_at(monkeypatch):
    job = _build_job(status=PdfJobStatus.CANCELLED.value)
    job.message = "Original cancellation"
    document = _build_document(job)
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    with pytest.raises(ValueError, match=f"Terminal job {job.id} has no completed_at"):
        service_module.mark_cancelled(job_id=job.id, reason="Late cancellation")

    assert session.commit_calls == 0
    assert session.rollback_calls == 1
    assert document.status == "processing"
    assert document.processing_started_at is None
    assert document.processing_completed_at is None
    assert document.error_message is None


def test_document_reconciliation_failure_rolls_back_job_transition(monkeypatch):
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    document = _build_document(job)
    session = _FakeSession(
        [job, document, job],
        commit_error=RuntimeError("document write failed"),
    )
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    with pytest.raises(RuntimeError, match="document write failed"):
        service_module.mark_failed(job_id=job.id, message="Extractor crashed")

    assert session.commit_calls == 1
    assert session.rollback_calls == 1
    assert session.closed is True


def test_older_terminal_job_does_not_overwrite_document_when_newer_job_exists(monkeypatch):
    old_job = _build_job(status=PdfJobStatus.RUNNING.value)
    newer_job = _build_job(status=PdfJobStatus.RUNNING.value)
    newer_job.document_id = old_job.document_id
    newer_job.created_at = old_job.created_at + timedelta(minutes=1)
    document = _build_document(old_job)
    session = _FakeSession([old_job, document, newer_job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    response = service_module.mark_cancelled(job_id=old_job.id, reason="Superseded")

    assert response is not None
    assert response.status == PdfJobStatus.CANCELLED.value
    assert document.status == "processing"
    assert document.processing_completed_at is None
    assert session.commit_calls == 1


@pytest.mark.parametrize("failure", [None, "sql", "conversion"])
def test_snapshot_single_select_no_repair_and_closes_on_failure(monkeypatch, failure):
    job = _build_job(status="running")
    session = _FakeSession([RuntimeError("sql") if failure == "sql" else [job]])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    if failure == "conversion":
        def fail(_job):
            raise ValueError("conversion")
        monkeypatch.setattr(service_module, "_to_response", fail)
    if failure:
        with pytest.raises((RuntimeError, ValueError)):
            service_module.snapshot_jobs(user_id=42, window_days=7, limit=3)
    else:
        result = service_module.snapshot_jobs(user_id=42, window_days=7, limit=3)
        assert result[0].status == "running"  # Deliberately stale; snapshot is pure.
    assert session.closed
    assert session.commit_calls == 0
    assert len(session.statements) == 1
    sql = str(session.statements[0])
    assert "count(" not in sql and "FOR UPDATE" not in sql
    assert "ORDER BY pdf_processing_jobs.created_at DESC, pdf_processing_jobs.id DESC" in sql
    assert session.statements[0].compile().params["param_1"] == 3


# --- KANBAN-1976 / ALL-1460, P7w: every poll is a heartbeat; cancel of a dead wait


def test_update_progress_moves_updated_at_even_when_nothing_else_changes(monkeypatch):
    """A wait whose ABC answer does not change must still look alive."""

    job = _build_job(status=PdfJobStatus.RUNNING.value)
    job.current_stage = "provider_conversion"
    stale_mark = job.updated_at
    session = _FakeSession([job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    before = datetime.now(timezone.utc)
    service_module.update_progress(
        job_id=job.id,
        stage=job.current_stage,
        progress_percentage=job.progress_percentage,
        message=job.message,
        status=PdfJobStatus.RUNNING.value,
    )

    assert job.updated_at != stale_mark
    assert job.updated_at >= before
    assert session.commit_calls == 1


def _dead_wait_defaults(monkeypatch):
    monkeypatch.delenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("DOCUMENT_SOURCE_DEAD_WAIT_POLLS", raising=False)
    monkeypatch.delenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", raising=False)


def test_cancel_of_a_wait_that_stopped_polling_finalizes_at_once(monkeypatch):
    """A restart leaves the job active with no task; cancel must free the paper."""

    _dead_wait_defaults(monkeypatch)
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    job.current_stage = "provider_conversion"
    # Two minutes and forty seconds since the last poll; a living wait polls
    # at most every 30 s plus two 10 s provider reads.
    job.updated_at = datetime.now(timezone.utc) - timedelta(seconds=160)
    document = _build_document(job, status="pending")
    document.main_file.status = "pending"
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    response = service_module.request_cancel(job_id=job.id, user_id=job.user_id)

    assert response is not None
    assert response.status == PdfJobStatus.CANCELLED.value
    assert job.status == PdfJobStatus.CANCELLED.value
    assert job.current_stage == "cancelled"
    assert job.cancel_requested is True
    assert job.completed_at is not None
    assert job.message == "Processing cancelled by user request"
    assert response.metadata[PDF_PROCESSING_RECEIPT_KEY]["outcome"] == "cancelled"
    # As after any cancelled import: failed in the Library, can be deleted or retried.
    assert document.status == "failed"
    assert document.main_file.status == "failed"
    assert session.commit_calls == 1


@pytest.mark.parametrize(
    ("stage", "seconds_since_last_poll"),
    [
        ("provider_conversion", 100),  # alive: within 3 x (30 s + 20 s)
        ("parsing", 3 * 3600),  # ingestion stages do not poll
        ("chunking", 3 * 3600),
    ],
)
def test_cancel_of_a_living_wait_or_a_non_polling_stage_only_sets_the_flag(
    monkeypatch, stage, seconds_since_last_poll
):
    _dead_wait_defaults(monkeypatch)
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    job.current_stage = stage
    job.updated_at = datetime.now(timezone.utc) - timedelta(seconds=seconds_since_last_poll)
    session = _FakeSession([job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    response = service_module.request_cancel(job_id=job.id, user_id=job.user_id)

    assert response is not None
    assert response.status == PdfJobStatus.CANCEL_REQUESTED.value
    assert job.cancel_requested is True
    assert job.completed_at is None
    assert session.commit_calls == 1


def test_dead_wait_threshold_follows_the_declared_settings(monkeypatch):
    monkeypatch.delenv("DOCUMENT_SOURCE_DEAD_WAIT_POLLS", raising=False)
    monkeypatch.setenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", "5")
    monkeypatch.setenv("DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS", "10")
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    job.current_stage = "provider_conversion"
    job.updated_at = datetime.now(timezone.utc) - timedelta(seconds=80)
    document = _build_document(job, status="pending")
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    response = service_module.request_cancel(job_id=job.id, user_id=job.user_id)

    # 3 x (5 s + 20 s) = 75 s < 80 s since the last poll.
    assert response.status == PdfJobStatus.CANCELLED.value


def test_a_wider_dead_wait_margin_keeps_a_slow_living_wait_alive(monkeypatch):
    _dead_wait_defaults(monkeypatch)
    monkeypatch.setenv("DOCUMENT_SOURCE_DEAD_WAIT_POLLS", "5")
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    job.current_stage = "provider_conversion"
    # Dead at the default 3 x (30 s + 20 s) = 150 s; alive at 5 x 50 s = 250 s.
    job.updated_at = datetime.now(timezone.utc) - timedelta(seconds=160)
    session = _FakeSession([job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    response = service_module.request_cancel(job_id=job.id, user_id=job.user_id)

    assert response.status == PdfJobStatus.CANCEL_REQUESTED.value


def test_a_non_polling_stage_records_activity_only_when_something_changes(monkeypatch):
    """The heartbeat is for provider waits, whose liveness is judged from it;
    a local PDF's every-2-second extraction poll keeps today's behaviour."""

    job = _build_job(status=PdfJobStatus.RUNNING.value)
    job.current_stage = "parsing"
    stale_mark = job.updated_at
    session = _FakeSession([job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    service_module.update_progress(
        job_id=job.id,
        stage=job.current_stage,
        progress_percentage=job.progress_percentage,
        message=job.message,
        status=PdfJobStatus.RUNNING.value,
    )

    assert job.updated_at == stale_mark


# --- KANBAN-1976 / ALL-1460, P7b: the supplement wait is a polling stage


def test_cancel_of_a_supplement_wait_that_stopped_polling_finalizes_and_keeps_the_paper(monkeypatch):
    _dead_wait_defaults(monkeypatch)
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    job.current_stage = "waiting_for_supplements"
    # Three listing polls (60 s) plus two 10 s requests each: 240 s.
    job.updated_at = datetime.now(timezone.utc) - timedelta(seconds=250)
    document = _build_document(job, status="completed")
    session = _FakeSession([job, document, job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    response = service_module.request_cancel(job_id=job.id, user_id=job.user_id)

    assert response.status == PdfJobStatus.CANCELLED.value
    # The main paper was already usable; it stays so.
    assert document.status == "completed"


def test_a_supplement_wait_poll_records_activity_even_when_nothing_changes(monkeypatch):
    job = _build_job(status=PdfJobStatus.RUNNING.value)
    job.current_stage = "waiting_for_supplements"
    stale_mark = job.updated_at
    session = _FakeSession([job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    service_module.update_progress(
        job_id=job.id, stage=job.current_stage, progress_percentage=job.progress_percentage,
        message=job.message, status=PdfJobStatus.RUNNING.value,
    )

    assert job.updated_at != stale_mark


@pytest.mark.parametrize(
    ("status", "stage", "seconds_since_last_poll", "active"),
    [
        ("running", "waiting_for_supplements", 10, True),
        # Queued behind the limit on simultaneous stages, or before its first
        # heartbeat: its supplements are just as much on their way.
        ("pending", "waiting_for_supplements", 10, True),
        # The wait reads the listing every 60 s, so 150 s without a read is still alive
        # (the main poll's 3 x (30 s + 20 s) does not apply to it).
        ("running", "waiting_for_supplements", 150, True),
        # No read for longer than 3 x (60 s + 20 s): the process is gone.
        ("running", "waiting_for_supplements", 250, False),
        ("pending", "waiting_for_supplements", 250, False),
        # The curator asked it to stop; it ends at its next poll.
        ("cancel_requested", "waiting_for_supplements", 10, False),
        # The main paper's own wait, and the add after the wait, are not this signal.
        ("running", "provider_conversion", 10, False),
        ("running", "adding_supplements", 10, False),
    ],
)
def test_the_outline_signal_is_a_living_supplement_wait_only(
    monkeypatch, status, stage, seconds_since_last_poll, active
):
    _dead_wait_defaults(monkeypatch)
    job = _build_job(status=status)
    job.current_stage = stage
    job.updated_at = datetime.now(timezone.utc) - timedelta(seconds=seconds_since_last_poll)
    session = _FakeSession(
        [job if status in {"pending", "running"} and stage == "waiting_for_supplements" else None]
    )

    assert service_module.supplement_wait_active(session, job.document_id) is active


def test_the_outline_signal_is_false_for_a_paper_with_no_supplement_wait(monkeypatch):
    _dead_wait_defaults(monkeypatch)
    session = _FakeSession([None])

    assert service_module.supplement_wait_active(session, uuid4()) is False


@pytest.mark.parametrize("source_filename", ["different-source-job.pdf", None, "   "])
def test_complete_import_and_start_supplement_wait_uses_persisted_paper_filename(
    monkeypatch,
    source_filename,
):
    from src.lib.document_files import paper_lock

    source_job = _build_job(status=PdfJobStatus.RUNNING.value)
    source_job.filename = source_filename
    source_job.metadata_json = {
        "supplements": [
            {
                "provider_file_id": "supp-1",
                "display_name": "Table_S1.xlsx",
                "state": "queued",
                "reason_code": None,
                "observed_at": None,
                "file_id": None,
                "measured_value": None,
                "limit_value": None,
            }
        ]
    }
    paper = _build_document(source_job, status="completed")
    paper.filename = "persisted-paper.pdf"
    session = _FakeSession([source_job, paper])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    monkeypatch.setattr(paper_lock, "try_lock_paper_for_add", lambda _session, _doc_id: True)

    completed_main, stage_job = service_module.complete_import_and_start_supplement_wait(
        job_id=source_job.id,
        document_id=source_job.document_id,
        user_id=source_job.user_id,
        selection_checksums={"supp-1": {"md5": None, "converted_md5": None}},
        message="Processing completed",
    )

    assert completed_main is not None
    assert stage_job is not None
    assert stage_job.filename == "persisted-paper.pdf"
    assert session.added[0].filename == "persisted-paper.pdf"
    assert session.commit_calls == 1


@pytest.mark.parametrize(
    ("use_source_job", "source_filename"),
    [
        (True, "different-source-job.pdf"),
        (True, None),
        (True, "   "),
        (False, None),
    ],
)
def test_start_supplement_wait_job_uses_persisted_paper_filename(
    monkeypatch,
    use_source_job,
    source_filename,
):
    from src.lib.document_files import paper_lock

    source_job = _build_job(status=PdfJobStatus.COMPLETED.value)
    source_job.filename = source_filename
    source_job.cancel_requested = False
    source_job.metadata_json = {
        "supplements": [
            {
                "provider_file_id": "supp-1",
                "display_name": "Table_S1.xlsx",
                "state": "queued",
                "reason_code": None,
                "observed_at": None,
                "file_id": None,
                "measured_value": None,
                "limit_value": None,
            }
        ]
    }
    paper = _build_document(source_job, status="completed")
    paper.filename = "persisted-paper.pdf"
    session = _FakeSession([source_job, paper] if use_source_job else [paper])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    monkeypatch.setattr(paper_lock, "try_lock_paper_for_add", lambda _session, _doc_id: True)

    stage_job = service_module.start_supplement_wait_job(
        document_id=source_job.document_id,
        user_id=source_job.user_id,
        source_job_id=source_job.id if use_source_job else None,
    )

    assert stage_job.filename == "persisted-paper.pdf"
    assert session.added[0].filename == "persisted-paper.pdf"
    assert session.commit_calls == 1


def test_get_job_strips_legacy_per_file_conversion_details_from_response_metadata(monkeypatch):
    """ALL-1343: PdfJobResponse strips legacy per-file conversion metadata on read."""
    job = _build_job(status=PdfJobStatus.FAILED.value)
    job.metadata_json = {
        "document_source": {
            "provider": "abc_literature",
            "conversion_status": "failed",
            "conversion_job_id": "abc-job-99",
            "converted_markdown_status": "access_denied",
            "text_source": "local_pdf",
            "converted_classes": ["converted_merged_main", "converted_merged_supplement"],
            "conversion_error_message": "GROUP_B_secret.docx: parser failure",
            "per_mod_status": [{"mod": "GROUP_B", "main_converted": True}],
            "per_file_progress": [
                {
                    "source": {"display_name": "GROUP_B_secret.pdf", "file_class": "main"},
                    "status": "failed",
                    "error": "GROUP_B internal error",
                }
            ],
        },
        "supplements": [{"provider_file_id": "10", "state": "added"}],
    }
    session = _FakeSession([job])
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)

    response = service_module.get_job(
        job_id=job.id,
        user_id=job.user_id,
        reconcile_stale=False,
    )

    assert response is not None
    assert response.metadata == {
        "document_source": {
            "provider": "abc_literature",
            "conversion_status": "failed",
            "conversion_job_id": "abc-job-99",
            "converted_markdown_status": "access_denied",
            "text_source": "local_pdf",
        },
        "supplements": [{"provider_file_id": "10", "state": "added"}],
    }
    # Does not mutate the stored ORM dict in place.
    assert "per_file_progress" in job.metadata_json["document_source"]


def test_interrupted_worker_cannot_overwrite_resumed_progress(monkeypatch):
    job = _build_job(status="pending")
    job.metadata_json = {"wait_attempt": "second-attempt"}
    session = _FakeSession(job)
    monkeypatch.setattr(service_module, "SessionLocal", lambda: session)
    with pytest.raises(service_module.WaitAttemptEnded):
        service_module.update_progress(job_id=job.id, status="running", stage="adding_supplements")
    assert session.commit_calls == 0 and job.status == "pending"
