"""Unit tests for batch Review & Curate handoff helpers."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4, uuid5

import pytest
import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.transport import Transport

from src.lib.batch import curation_handoff as module
from src.lib.curation_workspace.bootstrap_service import FlowCurationHandoffResult
from src.lib.curation_workspace.removed_file_gate import ResultQuotesRemovedFile
from src.lib.observability.sentry import before_send, hash_sentry_identifier
from src.models.sql.batch import BatchDocumentStatus
from src.schemas.curation_workspace import (
    CurationExtractionResultRecord,
    CurationExtractionSourceKind,
)


def _extraction_record(
    *,
    document_id: UUID,
    batch_id: UUID,
    adapter_key: str | None = "gene",
    candidate_count: int = 2,
    origin_session_id: str | None = "batch-origin-1",
) -> CurationExtractionResultRecord:
    return CurationExtractionResultRecord(
        # Both locked reads must see the same persisted source identity.
        extraction_result_id=str(uuid5(document_id, str(adapter_key))),
        document_id=str(document_id),
        adapter_key=adapter_key,
        agent_key="gene_extractor",
        source_kind=CurationExtractionSourceKind.FLOW,
        origin_session_id=origin_session_id,
        trace_id="trace-1",
        flow_run_id=str(batch_id),
        user_id="auth-sub-1",
        candidate_count=candidate_count,
        conversation_summary=None,
        payload_json={"extracted_objects": [{"id": "obj-1"}]},
        created_at="2026-12-08T12:00:00Z",
    )


def _make_session_factory(docs_by_id: dict[UUID, SimpleNamespace]):
    """Build a fake per-paper session factory returning isolated mock sessions."""
    sessions: list[MagicMock] = []

    def _factory():
        db = MagicMock()
        db.in_transaction.return_value = True

        def _scalars(stmt):
            # Resolve by inspecting bound parameters for batch_doc_id.
            compiled = stmt.compile()
            matched = None
            for val in compiled.params.values():
                if isinstance(val, UUID) and val in docs_by_id:
                    matched = docs_by_id[val]
                    break
            result = MagicMock()
            result.first.return_value = matched
            result.all.return_value = []
            return result

        db.scalars.side_effect = _scalars
        sessions.append(db)
        return db

    return _factory, sessions


@pytest.mark.asyncio
async def test_prepare_batch_curation_sessions_reuses_existing_ids_without_calling_handoff(
    monkeypatch,
):
    batch_id = uuid4()
    doc_id = uuid4()
    batch_doc_id = uuid4()
    existing_session_id = str(uuid4())
    batch_doc = SimpleNamespace(
        id=batch_doc_id,
        batch_id=batch_id,
        document_id=doc_id,
        status=BatchDocumentStatus.COMPLETED,
        review_session_ids=[existing_session_id],
    )
    factory, sessions = _make_session_factory({batch_doc_id: batch_doc})
    monkeypatch.setattr(module, "materialize_curation_sources", lambda _: pytest.fail("unexpected prep"))
    handoff_mock = AsyncMock(side_effect=AssertionError("must not call run_flow_curation_handoff"))
    monkeypatch.setattr(module, "run_flow_curation_handoff", handoff_mock)
    monkeypatch.setattr(
        module,
        "load_session_adapter_keys_for_system",
        lambda _db, ids: {UUID(existing_session_id): "gene"} if ids else {},
    )

    response = await module.prepare_batch_curation_sessions(
        batch_id=batch_id,
        target_documents=[(batch_doc_id, doc_id)],
        runner_user_id="auth-sub-1",
        active_groups=("GROUP_A",),
        flow_name="Gene Flow",
        single_document_request=True,
        session_factory=factory,
    )

    handoff_mock.assert_not_awaited()
    assert response.reused_count == 1
    assert response.created_count == 0
    assert response.prepared_session_ids == [existing_session_id]
    assert response.documents[0].status == "reused"
    assert response.documents[0].review_session_ids == [existing_session_id]
    assert response.documents[0].adapter_keys == ["gene"]
    assert len(sessions) == 1
    sessions[0].close.assert_called_once()


@pytest.mark.asyncio
async def test_prepare_batch_curation_sessions_creates_multi_adapter_and_persists_ids(
    monkeypatch,
):
    batch_id = uuid4()
    doc_id = uuid4()
    batch_doc_id = uuid4()
    session_gene = str(uuid4())
    session_allele = str(uuid4())
    batch_doc = SimpleNamespace(
        id=batch_doc_id,
        batch_id=batch_id,
        document_id=doc_id,
        status=BatchDocumentStatus.COMPLETED,
        review_session_ids=None,
    )
    factory, sessions = _make_session_factory({batch_doc_id: batch_doc})

    records = [
        _extraction_record(document_id=doc_id, batch_id=batch_id, adapter_key="gene", candidate_count=2),
        _extraction_record(document_id=doc_id, batch_id=batch_id, adapter_key="allele", candidate_count=1),
        _extraction_record(document_id=doc_id, batch_id=batch_id, adapter_key="disease", candidate_count=0),
    ]
    monkeypatch.setattr(module, "list_extraction_results", lambda **_kwargs: records)
    handoff_mock = AsyncMock(
        return_value=FlowCurationHandoffResult(
            review_session_ids=[session_gene, session_allele],
            adapter_keys=["gene", "allele"],
        )
    )
    monkeypatch.setattr(module, "run_flow_curation_handoff", handoff_mock)
    monkeypatch.setattr(
        module,
        "load_session_adapter_keys_for_system",
        lambda _db, _ids: {UUID(session_gene): "gene", UUID(session_allele): "allele"},
    )

    response = await module.prepare_batch_curation_sessions(
        batch_id=batch_id,
        target_documents=[(batch_doc_id, doc_id)],
        runner_user_id="auth-sub-1",
        active_groups=("GROUP_A", "GROUP_B"),
        flow_name="Multi Flow",
        single_document_request=False,
        session_factory=factory,
    )

    handoff_mock.assert_awaited_once()
    call_kwargs = handoff_mock.call_args.kwargs
    assert [r.adapter_key for r in call_kwargs["extraction_results"]] == ["gene", "allele"]
    assert call_kwargs["active_groups"] == ("GROUP_A", "GROUP_B")
    assert call_kwargs["flow_run_id"] == str(batch_id)
    assert call_kwargs["manage_transaction"] is False
    assert batch_doc.review_session_ids == [session_gene, session_allele]
    assert response.created_count == 1
    assert response.prepared_session_ids == [session_gene, session_allele]
    assert response.documents[0].status == "created"
    assert response.documents[0].adapter_keys == ["gene", "allele"]
    sessions[0].commit.assert_called_once()


@pytest.mark.asyncio
async def test_prepare_batch_curation_sessions_isolates_failures_and_skips_ineligible_docs(
    monkeypatch,
):
    batch_id = uuid4()
    doc_failed_status = uuid4()
    bd_failed_status = uuid4()
    doc_empty = uuid4()
    bd_empty = uuid4()
    doc_removed_file = uuid4()
    bd_removed_file = uuid4()
    doc_ok = uuid4()
    bd_ok = uuid4()
    created_sid = str(uuid4())

    docs = {
        bd_failed_status: SimpleNamespace(
            id=bd_failed_status,
            batch_id=batch_id,
            document_id=doc_failed_status,
            status=BatchDocumentStatus.FAILED,
            review_session_ids=None,
        ),
        bd_empty: SimpleNamespace(
            id=bd_empty,
            batch_id=batch_id,
            document_id=doc_empty,
            status=BatchDocumentStatus.COMPLETED,
            review_session_ids=None,
        ),
        bd_removed_file: SimpleNamespace(
            id=bd_removed_file,
            batch_id=batch_id,
            document_id=doc_removed_file,
            status=BatchDocumentStatus.COMPLETED,
            review_session_ids=None,
        ),
        bd_ok: SimpleNamespace(
            id=bd_ok,
            batch_id=batch_id,
            document_id=doc_ok,
            status=BatchDocumentStatus.COMPLETED,
            review_session_ids=None,
        ),
    }
    factory, sessions = _make_session_factory(docs)

    def _list_records(*, document_id, **_kwargs):
        if document_id == str(doc_empty):
            return [_extraction_record(document_id=doc_empty, batch_id=batch_id, candidate_count=0)]
        return [_extraction_record(document_id=UUID(document_id), batch_id=batch_id, candidate_count=1)]

    async def _handoff(*, document_id, **_kwargs):
        if document_id == str(doc_removed_file):
            raise ResultQuotesRemovedFile()
        return FlowCurationHandoffResult(review_session_ids=[created_sid], adapter_keys=["gene"])

    monkeypatch.setattr(module, "list_extraction_results", _list_records)
    monkeypatch.setattr(module, "run_flow_curation_handoff", _handoff)
    monkeypatch.setattr(
        module,
        "load_session_adapter_keys_for_system",
        lambda _db, _ids: {UUID(created_sid): "gene"},
    )

    response = await module.prepare_batch_curation_sessions(
        batch_id=batch_id,
        target_documents=[
            (bd_failed_status, doc_failed_status),
            (bd_empty, doc_empty),
            (bd_removed_file, doc_removed_file),
            (bd_ok, doc_ok),
        ],
        runner_user_id="auth-sub-1",
        active_groups=(),
        flow_name="Files Flow",
        single_document_request=False,
        session_factory=factory,
    )

    assert len(sessions) == 4
    assert response.created_count == 1
    assert response.skipped_count == 2
    assert response.failed_count == 1
    assert response.prepared_session_ids == [created_sid]
    assert [d.status for d in response.documents] == ["skipped", "skipped", "failed", "created"]
    assert response.documents[1].reason == module.NO_EXTRACTED_RECORDS_REASON
    assert response.documents[2].error_code == "result_quotes_removed_file"
    assert docs[bd_ok].review_session_ids == [created_sid]


@pytest.mark.asyncio
async def test_prepare_batch_curation_sessions_single_doc_propagates_removed_file_error(
    monkeypatch,
):
    batch_id = uuid4()
    doc_id = uuid4()
    bd_id = uuid4()
    batch_doc = SimpleNamespace(
        id=bd_id,
        batch_id=batch_id,
        document_id=doc_id,
        status=BatchDocumentStatus.COMPLETED,
        review_session_ids=None,
    )
    factory, _sessions = _make_session_factory({bd_id: batch_doc})
    monkeypatch.setattr(
        module,
        "list_extraction_results",
        lambda **_kwargs: [_extraction_record(document_id=doc_id, batch_id=batch_id)],
    )
    monkeypatch.setattr(
        module,
        "run_flow_curation_handoff",
        AsyncMock(side_effect=ResultQuotesRemovedFile()),
    )

    with pytest.raises(ResultQuotesRemovedFile):
        await module.prepare_batch_curation_sessions(
            batch_id=batch_id,
            target_documents=[(bd_id, doc_id)],
            runner_user_id="auth-sub-1",
            active_groups=(),
            flow_name="Files Flow",
            single_document_request=True,
            session_factory=factory,
        )


@pytest.mark.asyncio
async def test_prepare_batch_curation_sessions_fails_when_stored_sessions_are_missing(
    monkeypatch,
):
    batch_id = uuid4()
    doc_id = uuid4()
    bd_id = uuid4()
    missing_sid = str(uuid4())
    batch_doc = SimpleNamespace(
        id=bd_id,
        batch_id=batch_id,
        document_id=doc_id,
        status=BatchDocumentStatus.COMPLETED,
        review_session_ids=[missing_sid],
    )
    factory, sessions = _make_session_factory({bd_id: batch_doc})
    handoff_mock = AsyncMock(side_effect=AssertionError("must not call handoff for stale IDs"))
    monkeypatch.setattr(module, "run_flow_curation_handoff", handoff_mock)
    monkeypatch.setattr(module, "load_session_adapter_keys_for_system", lambda _db, _ids: {})

    response = await module.prepare_batch_curation_sessions(
        batch_id=batch_id,
        target_documents=[(bd_id, doc_id)],
        runner_user_id="auth-sub-1",
        active_groups=(),
        flow_name="Files Flow",
        single_document_request=True,
        session_factory=factory,
    )

    handoff_mock.assert_not_awaited()
    assert response.reused_count == 0
    assert response.failed_count == 1
    assert response.prepared_session_ids == []
    assert response.documents[0].status == "failed"
    assert response.documents[0].error_code == "missing_review_session"
    assert response.documents[0].reason == module.MISSING_REVIEW_SESSION_REASON
    assert batch_doc.review_details == {
        "curation_handoff": {
            "status": "failed",
            "reason": module.MISSING_REVIEW_SESSION_REASON,
            "error_code": "missing_review_session",
        }
    }
    sessions[0].rollback.assert_called_once()
    sessions[0].commit.assert_called_once()


@pytest.mark.asyncio
async def test_prepare_batch_curation_sessions_redacts_unexpected_errors_for_sentry(
    monkeypatch,
    caplog,
):
    batch_id = uuid4()
    doc_val_err = uuid4()
    bd_val_err = uuid4()
    doc_rt_err = uuid4()
    bd_rt_err = uuid4()
    docs = {
        bd_val_err: SimpleNamespace(
            id=bd_val_err,
            batch_id=batch_id,
            document_id=doc_val_err,
            status=BatchDocumentStatus.COMPLETED,
            review_session_ids=None,
        ),
        bd_rt_err: SimpleNamespace(
            id=bd_rt_err,
            batch_id=batch_id,
            document_id=doc_rt_err,
            status=BatchDocumentStatus.COMPLETED,
            review_session_ids=None,
        ),
    }
    factory, _sessions = _make_session_factory(docs)
    monkeypatch.setattr(
        module,
        "list_extraction_results",
        lambda *, document_id, **_kwargs: [_extraction_record(document_id=UUID(document_id), batch_id=batch_id)],
    )

    async def _failing_handoff(*, document_id, **_kwargs):
        if document_id == str(doc_val_err):
            raise ValueError("SECRET_VALUE_PAYLOAD_12345")
        raise RuntimeError("SECRET_RUNTIME_SQL_98765")

    reported: list[tuple[BaseException, dict]] = []
    monkeypatch.setattr(module, "run_flow_curation_handoff", _failing_handoff)
    monkeypatch.setattr(
        module,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )

    response = await module.prepare_batch_curation_sessions(
        batch_id=batch_id,
        target_documents=[(bd_val_err, doc_val_err), (bd_rt_err, doc_rt_err)],
        runner_user_id="auth-sub-1",
        active_groups=(),
        flow_name="Files Flow",
        single_document_request=False,
        session_factory=factory,
    )

    assert response.failed_count == 2
    assert [item.error_code for item in response.documents] == [
        "handoff_validation_failed",
        "handoff_failed",
    ]
    assert len(reported) == 2
    for reported_exc, reported_kwargs in reported:
        assert reported_kwargs["component"] == "batch"
        assert reported_kwargs["operation"] == "prepare_curation_sessions"
        assert reported_kwargs["include_request"] is False
        assert reported_kwargs["context"]["batch_id"] == str(batch_id)
        assert "SECRET_VALUE_PAYLOAD_12345" not in str(reported_exc)
        assert "SECRET_RUNTIME_SQL_98765" not in str(reported_exc)
    assert "SECRET_VALUE_PAYLOAD_12345" not in caplog.text
    assert "SECRET_RUNTIME_SQL_98765" not in caplog.text


def test_prepare_batch_curation_sessions_sync_skips_empty_prep_cleanly(monkeypatch):
    batch_id = uuid4()
    doc_id = uuid4()
    bd_id = uuid4()
    batch_doc = SimpleNamespace(
        id=bd_id,
        batch_id=batch_id,
        document_id=doc_id,
        status=BatchDocumentStatus.COMPLETED,
        review_session_ids=None,
    )
    factory, _sessions = _make_session_factory({bd_id: batch_doc})
    monkeypatch.setattr(
        module,
        "list_extraction_results",
        lambda **_kwargs: [_extraction_record(document_id=doc_id, batch_id=batch_id, candidate_count=1)],
    )
    monkeypatch.setattr(
        module,
        "run_flow_curation_handoff",
        AsyncMock(
            side_effect=ValueError(
                "No evidence-verified candidates were available to prepare for curation review."
            )
        ),
    )

    response = module.prepare_batch_curation_sessions_sync(
        batch_id=batch_id,
        target_documents=[(bd_id, doc_id)],
        runner_user_id="auth-sub-1",
        active_groups=(),
        flow_name="Files Flow",
        single_document_request=False,
        session_factory=factory,
        operation="opt_in_curation_handoff",
    )

    assert response.skipped_count == 1
    assert response.failed_count == 0
    assert response.prepared_session_ids == []
    assert response.documents[0].reason == module.NO_EXTRACTED_RECORDS_REASON


@pytest.mark.parametrize("redaction", ["false", "true"])
def test_persist_document_handoff_outcome_sends_only_hashed_batch_id(monkeypatch, redaction):
    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", redaction)
    batch_id, batch_doc_id = uuid4(), uuid4()
    factory, _ = _make_session_factory({batch_doc_id: SimpleNamespace()})
    db = factory()
    db.commit.side_effect = RuntimeError("SENSITIVE_COMMIT_SECRET_77777")
    events = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            events.extend(item.get_event() for item in envelope.items if item.headers["type"] == "event")

    with sentry_sdk.Client(
        dsn="https://public@example.invalid/1",
        transport=MemoryTransport,
        before_send=before_send,
        include_local_variables=False,
        default_integrations=False,
        integrations=[LoggingIntegration(event_level=logging.WARNING)],
    ) as client, sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        scope.add_event_processor(lambda event, hint: {**event, "request": {"url": "https://example.invalid/"}})
        module._persist_document_handoff_outcome(
            db, batch_id=batch_id, batch_doc_id=batch_doc_id, outcome={"status": "skipped"},
        )

    db.rollback.assert_called_once()
    event, = events
    serialized = json.dumps(event)
    assert str(batch_id) not in serialized
    assert str(batch_doc_id) not in serialized
    assert "SENSITIVE_COMMIT_SECRET_77777" not in serialized
    assert "request" not in event
    assert event["contexts"]["runtime_exception"] == {
        "component": "batch",
        "operation": "curation_handoff_outcome_persist_failed",
        "batch_id": hash_sentry_identifier(str(batch_id)),
    }


@pytest.mark.asyncio
async def test_persist_document_handoff_outcome_preserves_skip_when_reporting_raises(
    monkeypatch,
    caplog,
):
    batch_id = uuid4()
    doc_id = uuid4()
    bd_id = uuid4()
    batch_doc = SimpleNamespace(
        id=bd_id,
        batch_id=batch_id,
        document_id=doc_id,
        status=BatchDocumentStatus.COMPLETED,
        review_session_ids=None,
    )
    factory, sessions = _make_session_factory({bd_id: batch_doc})

    def _failing_commit_factory():
        db = factory()
        db.commit.side_effect = RuntimeError("SENSITIVE_COMMIT_SECRET_77777")
        return db

    reporter = MagicMock(side_effect=RuntimeError("SENSITIVE_REPORTER_ERROR"))
    monkeypatch.setattr(module, "list_extraction_results", lambda **_kwargs: [])
    monkeypatch.setattr(module, "report_runtime_exception", reporter)

    response = await module.prepare_batch_curation_sessions(
        batch_id=batch_id,
        target_documents=[(bd_id, doc_id)],
        runner_user_id="auth-sub-1",
        active_groups=(),
        flow_name="Files Flow",
        single_document_request=False,
        session_factory=_failing_commit_factory,
    )

    # Best-effort outcome persistence failure does not raise or alter the skipped result.
    assert response.skipped_count == 1
    assert response.failed_count == 0
    assert response.documents[0].status == "skipped"
    assert response.documents[0].reason == module.NO_EXTRACTED_RECORDS_REASON
    reporter.assert_called_once()
    reported_exc, = reporter.call_args.args
    reported_kwargs = reporter.call_args.kwargs
    assert reported_kwargs["component"] == "batch"
    assert reported_kwargs["operation"] == "curation_handoff_outcome_persist_failed"
    assert reported_kwargs["include_request"] is False
    assert reported_kwargs["context"] == {"batch_id": str(batch_id)}
    assert "SENSITIVE_COMMIT_SECRET_77777" not in str(reported_exc)
    assert reported_exc.__cause__ is None
    assert reported_exc.__context__ is None
    assert "SENSITIVE_COMMIT_SECRET_77777" not in caplog.text
    assert "SENSITIVE_REPORTER_ERROR" not in caplog.text
    warnings = [record for record in caplog.records if record.name == module.__name__]
    assert len(warnings) == 2
    assert all(record.sentry_skip_event for record in warnings)
    assert len(sessions) == 1
    # Release the initial read lock, then roll back the failed outcome write.
    assert sessions[0].rollback.call_count == 2
