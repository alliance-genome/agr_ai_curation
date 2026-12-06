"""Unit tests for curation workspace prep endpoints."""
from unittest.mock import AsyncMock

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from uuid import uuid4

from src.api import curation_workspace as module
from src.schemas.curation_prep import (
    CurationPrepChatPreviewResponse,
    CurationPrepChatRunRequest,
    CurationPrepChatRunResponse,
)
from src.schemas.curation_workspace import (
    CurationBenchmarkDestination,
    CurationBenchmarkDestinationListResponse,
    CurationBenchmarkHandoffRequest,
    CurationBenchmarkHandoffResponse,
    CurationBenchmarkSnapshotCreateRequest,
    CurationBenchmarkSnapshotCreateResponse,
    CurationCandidateDecisionRequest,
    CurationCandidateDraftUpdateRequest,
    CurationDocumentBootstrapAvailabilityResponse,
    CurationDocumentBootstrapRequest,
    CurationEnvelopeFieldPatchRequest,
    CurationEvidenceRecomputeRequest,
    CurationEvidenceResolveRequest,
    CurationFlowRunListRequest,
    CurationFlowRunSessionsRequest,
    CurationManualCandidateCreateRequest,
    CurationManualEvidenceCreateRequest,
    CurationNextSessionRequest,
    CurationSavedViewCreateRequest,
    CurationSessionCreateRequest,
    CurationSessionListRequest,
    CurationSessionStatsRequest,
    CurationSubmissionExecuteRequest,
    CurationSubmissionRetryRequest,
    CurationSubmissionPreviewRequest,
    DomainEnvelopeReviewRowsResponse,
    EvidenceAnchor,
    EvidenceAnchorKind,
    EvidenceLocatorQuality,
    EvidenceSupportsDecision,
)


class _TransactionSpy:
    def __init__(self):
        self.commit_calls = 0
        self.rollback_calls = 0

    def commit(self):
        self.commit_calls += 1

    def rollback(self):
        self.rollback_calls += 1

    def in_transaction(self):
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("include_workspace", [True, False])
async def test_get_review_session_builds_response_off_the_event_loop(monkeypatch, include_workspace):
    import threading

    loop_thread = threading.get_ident()
    calls = []

    def build(db, session_id, *, owner_sub, **viewer):
        assert viewer == ({"user_id": 7, "active_group_ids": []} if include_workspace else {})
        assert owner_sub == "curator-1"
        calls.append(threading.get_ident())
        return {"session_id": str(session_id)}

    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=MagicMock(id=7)))
    monkeypatch.setattr(module, "get_session_workspace", build)
    monkeypatch.setattr(module, "get_session_detail", build)
    session_id = uuid4()

    result = await module.get_review_session(
        session_id=session_id, include_workspace=include_workspace, user={"sub": "curator-1"}, db=object()
    )

    assert result == {"session_id": str(session_id)}
    assert len(calls) == 1
    assert calls[0] != loop_thread


@pytest.mark.asyncio
async def test_get_benchmark_destinations_returns_only_display_safe_configuration(monkeypatch):
    expected = CurationBenchmarkDestinationListResponse(
        destinations=[
            CurationBenchmarkDestination(destination_id="portal", label="Alliance Benchmark")
        ]
    )
    monkeypatch.setattr(module, "list_benchmark_handoff_destinations", lambda: expected)

    result = await module.get_benchmark_destinations(user={"sub": "curator-1"})

    assert result is expected
    assert result.model_dump() == {
        "destinations": [{"destination_id": "portal", "label": "Alliance Benchmark"}]
    }


@pytest.mark.asyncio
async def test_post_benchmark_snapshot_commits_service_result(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    snapshot_id = uuid4()
    expected = CurationBenchmarkSnapshotCreateResponse(
        snapshot_id=str(snapshot_id),
        schema_version="curation-benchmark-snapshot/v1",
        envelope_revision=7,
        envelope_digest="sha256:" + "a" * 64,
        download_path=f"/api/curation-workspace/benchmark-snapshots/{snapshot_id}/download",
    )
    captured = {}

    def _create(db, **kwargs):
        captured.update(kwargs)
        return expected

    monkeypatch.setattr(module, "create_benchmark_snapshot", _create)
    db = _TransactionSpy()
    result = await module.post_benchmark_snapshot(
        uuid4(),
        "env-1",
        CurationBenchmarkSnapshotCreateRequest(expected_revision=7),
        user={"sub": "curator-1"},
        db=db,
    )

    assert result is expected
    assert captured["expected_revision"] == 7
    assert captured["current_user_id"] == "curator-1"
    assert db.commit_calls == 1


@pytest.mark.asyncio
async def test_benchmark_endpoint_returns_stable_sanitized_error(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    reported = []

    def _stale(*_args, **_kwargs):
        raise module.CurationBenchmarkSnapshotError(
            409, "stale_envelope_revision", "Envelope revision is not current"
        )

    monkeypatch.setattr(module, "create_benchmark_snapshot", _stale)
    monkeypatch.setattr(
        module,
        "raise_sanitized_http_exception",
        lambda *_args, **_kwargs: reported.append(_kwargs),
    )
    db = _TransactionSpy()
    with pytest.raises(module.HTTPException) as exc_info:
        await module.post_benchmark_snapshot(
            uuid4(),
            "env-1",
            CurationBenchmarkSnapshotCreateRequest(expected_revision=7),
            user={"sub": "curator-1"},
            db=db,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == {
        "error": "stale_envelope_revision",
        "message": "Envelope revision is not current",
    }
    assert db.rollback_calls == 1
    assert reported == []


@pytest.mark.asyncio
async def test_benchmark_endpoint_reports_sanitized_service_5xx(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    underlying = module.CurationBenchmarkSnapshotError(
        503,
        "handoff_configuration_invalid",
        "Benchmark snapshot handoff configuration is invalid",
    )
    reported = []

    async def _fail(*_args, **_kwargs):
        raise underlying

    def _report(_logger, **kwargs):
        reported.append(kwargs["exc"])
        raise module.HTTPException(
            status_code=kwargs["status_code"], detail=kwargs["detail"]
        )

    monkeypatch.setattr(module, "handoff_benchmark_snapshot", _fail)
    monkeypatch.setattr(module, "raise_sanitized_http_exception", _report)
    db = _TransactionSpy()

    with pytest.raises(module.HTTPException) as exc_info:
        await module.post_benchmark_snapshot_handoff(
            uuid4(),
            CurationBenchmarkHandoffRequest(destination_id="portal"),
            user={"sub": "curator-1"},
            db=db,
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == {
        "error": "handoff_configuration_invalid",
        "message": "Benchmark snapshot handoff configuration is invalid",
    }
    assert db.rollback_calls == 1
    assert len(reported) == 1
    assert isinstance(reported[0], module.CurationBenchmarkSnapshotError)
    assert reported[0] is not underlying
    assert reported[0].__traceback__ is not None
    assert reported[0].__context__ is None
    assert reported[0].__cause__ is None


@pytest.mark.asyncio
async def test_benchmark_endpoint_reports_unexpected_failure_without_exposing_it(
    monkeypatch,
):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    underlying = RuntimeError("private envelope content")
    reported = []

    def _fail(*_args, **_kwargs):
        raise underlying

    def _report(_logger, **kwargs):
        reported.append(kwargs["exc"])
        assert kwargs["exc"] is not underlying
        assert "private envelope content" not in str(kwargs["detail"])
        raise module.HTTPException(
            status_code=kwargs["status_code"], detail=kwargs["detail"]
        )

    monkeypatch.setattr(module, "create_benchmark_snapshot", _fail)
    monkeypatch.setattr(module, "raise_sanitized_http_exception", _report)
    db = _TransactionSpy()

    with pytest.raises(module.HTTPException) as exc_info:
        await module.post_benchmark_snapshot(
            uuid4(),
            "env-1",
            CurationBenchmarkSnapshotCreateRequest(expected_revision=7),
            user={"sub": "curator-1"},
            db=db,
        )

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == {
        "error": "snapshot_persistence_failed",
        "message": "Curation snapshot could not be persisted",
    }
    assert db.rollback_calls == 1
    assert len(reported) == 1
    assert isinstance(reported[0], module._BenchmarkSnapshotPersistenceError)
    assert "RuntimeError" in str(reported[0])
    assert "private envelope content" not in str(reported[0])
    assert reported[0].__traceback__ is not None
    assert reported[0].__context__ is None
    assert reported[0].__cause__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_post_benchmark_handoff_accepts_only_destination_id(monkeypatch, retry):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    snapshot_id = uuid4()

    async def _handoff(_db, **kwargs):
        assert kwargs == {
            "snapshot_id": snapshot_id,
            "destination_id": "portal",
            "current_user_id": "curator-1",
            "sender_issuer": "https://identity.example.org/pool",
            "sender_subject": "curator-1",
            **({"retry_delivery": True} if retry else {}),
        }
        return CurationBenchmarkHandoffResponse(
            handoff_id=str(uuid4()),
            snapshot_id=str(snapshot_id),
            destination_id="portal",
            status="succeeded",
            receipt_id="opaque",
            redirect_path="/comparisons/opaque",
        )

    monkeypatch.setattr(module, "handoff_benchmark_snapshot", _handoff)
    endpoint = module.retry_benchmark_snapshot_handoff if retry else module.post_benchmark_snapshot_handoff
    result = await endpoint(
        snapshot_id,
        CurationBenchmarkHandoffRequest(destination_id="portal"),
        user={"sub": "curator-1", "iss": "https://identity.example.org/pool"},
        db=_TransactionSpy(),
    )
    assert result.redirect_path == "/comparisons/opaque"


def test_run_curation_mutation_commits_only_after_helper_succeeds():
    db = _TransactionSpy()

    result = module._run_curation_mutation(db, lambda: "ok")

    assert result == "ok"
    assert db.commit_calls == 1
    assert db.rollback_calls == 0


def test_run_curation_mutation_rolls_back_helper_failure():
    db = _TransactionSpy()

    with pytest.raises(RuntimeError, match="fault after checkpoint"):
        module._run_curation_mutation(
            db,
            lambda: (_ for _ in ()).throw(RuntimeError("fault after checkpoint")),
        )

    assert db.commit_calls == 0
    assert db.rollback_calls == 1


@pytest.mark.parametrize("identity", [False, True])
def test_profile_failure_rolls_back_and_returns_structured_422(identity):
    db = _TransactionSpy()
    findings = [{"field_path": "attributes.count", "reason": "wrong_type"}]
    error = (
        module.ProfileIdentityError("Saved output structure does not match")
        if identity else module.ProfileConformanceError(findings)
    )
    with pytest.raises(module.HTTPException) as caught:
        module._run_curation_mutation(db, lambda: (_ for _ in ()).throw(error))
    assert caught.value.status_code == 422
    assert caught.value.detail["code"] == (
        "output_structure_identity" if identity else "output_structure_conformance"
    )
    if not identity:
        assert caught.value.detail["findings"] == findings
    assert db.commit_calls == 0
    assert db.rollback_calls == 1


def _anchor() -> EvidenceAnchor:
    return EvidenceAnchor(
        anchor_kind=EvidenceAnchorKind.SNIPPET,
        locator_quality=EvidenceLocatorQuality.EXACT_QUOTE,
        supports_decision=EvidenceSupportsDecision.SUPPORTS,
        snippet_text="Example quote.",
        sentence_text="Example quote.",
        normalized_text=None,
        viewer_search_text=None,
        page_number=2,
        page_label=None,
        section_title="Results",
        subsection_title=None,
        figure_reference=None,
        table_reference=None,
        chunk_ids=[],
    )


@pytest.mark.asyncio
async def test_get_chat_prep_preview_returns_service_payload(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    monkeypatch.setattr(
        module,
        "build_chat_curation_prep_preview",
        lambda **_kwargs: CurationPrepChatPreviewResponse(
            ready=True,
            summary_text="You discussed 2 candidate annotations. Prepare all for curation review?",
            candidate_count=2,
            unscoped_candidate_count=0,
            preparable_candidate_count=2,
            extraction_result_count=1,
            conversation_message_count=4,
            adapter_keys=["reference_adapter"],
            discussed_adapter_keys=["reference_adapter"],
            blocking_reasons=[],
        ),
    )

    response = await module.get_chat_prep_preview(
        session_id="session-1",
        user={"sub": "user-1"},
        db=object(),
    )

    assert response.ready is True
    assert response.adapter_keys == ["reference_adapter"]
    assert response.candidate_count == 2


@pytest.mark.asyncio
async def test_get_chat_prep_preview_maps_value_error_to_sanitized_http_400(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=module.logger.name)
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    monkeypatch.setattr(
        module,
        "build_chat_curation_prep_preview",
        lambda **_kwargs: (_ for _ in ()).throw(
            ValueError("No candidate annotations are available from this chat yet.")
        ),
    )

    with pytest.raises(module.HTTPException) as exc:
        await module.get_chat_prep_preview(
            session_id="session-1",
            user={"sub": "user-1"},
            db=object(),
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid curation prep preview request"
    assert "No candidate annotations" not in str(exc.value.detail)
    assert "No candidate annotations" in caplog.text


@pytest.mark.asyncio
async def test_get_domain_envelope_review_rows_delegates_to_materializer(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=MagicMock(id=7)))
    expected = DomainEnvelopeReviewRowsResponse(
        envelope_id="env-1",
        envelope_revision=2,
        row_count=0,
        rows=[],
    )
    captured: dict[str, object] = {}

    import threading
    loop_thread = threading.get_ident()

    def _materialize(db, envelope_id, *, revision=None, active_group_ids=(), user_id=None):
        assert threading.get_ident() != loop_thread
        captured["user_id"] = user_id
        captured["db"] = db
        captured["envelope_id"] = envelope_id
        captured["revision"] = revision
        captured["active_group_ids"] = active_group_ids
        return expected

    monkeypatch.setattr(module, "materialize_persisted_envelope_review_rows", _materialize)

    response = await module.get_domain_envelope_review_rows(
        "env-1",
        revision=2,
        user={"sub": "user-1", "cognito:groups": ["zfin-curators", "rgd-curators"]},
        db=object(),
    )

    assert captured["user_id"] == 7
    assert response is expected
    assert captured["envelope_id"] == "env-1"
    assert captured["revision"] == 2
    assert captured["active_group_ids"] == ["ZFIN", "RGD"]


@pytest.mark.asyncio
async def test_post_review_session_delegates_to_manual_create_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _create_manual_session(request, *, current_user_id, actor_claims, db):
        captured["request"] = request
        captured["current_user_id"] = current_user_id
        captured["actor_claims"] = actor_claims
        captured["db"] = db
        return expected

    monkeypatch.setattr(module, "create_manual_session", _create_manual_session)

    request = CurationSessionCreateRequest(
        document_id="document-1",
        adapter_key="reference_adapter",
        notes="Manual queue seed.",
        tags=["triage"],
    )
    db = object()
    user = {"sub": "user-1", "email": "user-1@example.org"}

    response = await module.post_review_session(
        request,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured == {
        "request": request,
        "current_user_id": "user-1",
        "actor_claims": user,
        "db": db,
    }


@pytest.mark.asyncio
async def test_post_review_session_propagates_missing_document_error(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))

    def _raise_not_found(*_args, **_kwargs):
        raise module.HTTPException(status_code=404, detail="Document document-404 not found")

    monkeypatch.setattr(module, "create_manual_session", _raise_not_found)

    with pytest.raises(module.HTTPException) as exc:
        await module.post_review_session(
            CurationSessionCreateRequest(
                document_id="document-404",
                adapter_key="reference_adapter",
            ),
            user={"sub": "user-1"},
            db=object(),
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Document document-404 not found"


@pytest.mark.asyncio
async def test_list_review_sessions_passes_current_user_scope_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _list_sessions(db, request, *, current_user_id):
        captured["db"] = db
        captured["request"] = request
        captured["current_user_id"] = current_user_id
        return expected

    monkeypatch.setattr(module, "list_sessions", _list_sessions)

    request = CurationSessionListRequest()
    db = object()

    response = await module.list_review_sessions(
        request=request,
        user={"sub": "user-1"},
        db=db,
    )

    assert response is expected
    assert captured == {
        "db": db,
        "request": request,
        "current_user_id": "user-1",
    }


@pytest.mark.asyncio
async def test_get_saved_views_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}
    db = object()

    def _list_saved_views(db, *, current_user_id):
        captured["db"] = db
        captured["current_user_id"] = current_user_id
        return expected

    monkeypatch.setattr(module, "list_saved_view_records", _list_saved_views)

    response = await module.get_saved_views(
        user={"sub": "user-1"},
        db=db,
    )

    assert response is expected
    assert captured == {
        "db": db,
        "current_user_id": "user-1",
    }


@pytest.mark.asyncio
async def test_post_saved_view_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}
    db = object()

    def _create_saved_view(db, request, *, current_user_id):
        captured["db"] = db
        captured["request"] = request
        captured["current_user_id"] = current_user_id
        return expected

    monkeypatch.setattr(module, "create_saved_view_record", _create_saved_view)

    request = CurationSavedViewCreateRequest(
        name="My pending sessions",
        filters={},
        sort_by="prepared_at",
        sort_direction="desc",
    )

    response = await module.post_saved_view(
        request,
        user={"sub": "user-1"},
        db=db,
    )

    assert response is expected
    assert captured["db"] is db
    assert captured["request"] == request
    assert captured["current_user_id"] == "user-1"


@pytest.mark.asyncio
async def test_delete_saved_view_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}
    db = object()

    def _delete_saved_view(db, view_id, *, current_user_id):
        captured["db"] = db
        captured["view_id"] = view_id
        captured["current_user_id"] = current_user_id
        return expected

    monkeypatch.setattr(module, "delete_saved_view_record", _delete_saved_view)

    view_id = uuid4()
    response = await module.delete_saved_view(
        view_id,
        user={"sub": "user-1"},
        db=db,
    )

    assert response is expected
    assert captured["db"] is db
    assert captured["view_id"] == view_id
    assert captured["current_user_id"] == "user-1"


@pytest.mark.asyncio
async def test_get_saved_views_requires_user_id(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))

    with pytest.raises(module.HTTPException) as exc:
        await module.get_saved_views(
            user={"email": "user@example.org"},
            db=object(),
        )

    assert exc.value.status_code == 401
    assert exc.value.detail == "User identifier not found in token"


@pytest.mark.asyncio
async def test_post_document_bootstrap_delegates_to_bootstrap_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    async def _bootstrap_document_session(
        document_id, request, *, current_user_id, active_groups, db
    ):
        captured["document_id"] = document_id
        captured["request"] = request
        captured["current_user_id"] = current_user_id
        captured["active_groups"] = active_groups
        captured["db"] = db
        return expected

    monkeypatch.setattr(module, "bootstrap_document_session", _bootstrap_document_session)

    request = CurationDocumentBootstrapRequest(
        adapter_key="reference_adapter",
        flow_run_id="flow-7",
        origin_session_id="chat-session-7",
    )
    db = object()

    response = await module.post_document_bootstrap(
        "document-1",
        request,
        user={"sub": "user-1", "cognito:groups": ["zfin-curators"]},
        db=db,
    )

    assert response is expected
    assert captured == {
        "document_id": "document-1",
        "request": request,
        "current_user_id": "user-1",
        "active_groups": ("ZFIN",),
        "db": db,
    }


@pytest.mark.asyncio
async def test_review_and_curate_refuses_a_newest_result_quoting_a_removed_file_with_its_code(monkeypatch):
    from src.lib.curation_workspace.removed_file_gate import ResultQuotesRemovedFile

    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))

    async def _refuse(*_args, **_kwargs):
        raise ResultQuotesRemovedFile()

    monkeypatch.setattr(module, "bootstrap_document_session", _refuse)

    with pytest.raises(module.HTTPException) as exc:
        await module.post_document_bootstrap(
            "document-1", CurationDocumentBootstrapRequest(), user={"sub": "user-1"}, db=object(),
        )

    assert (exc.value.status_code, exc.value.detail) == (409, {"error": "result_quotes_removed_file"})


@pytest.mark.asyncio
async def test_post_document_bootstrap_propagates_no_extraction_results_error(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))

    async def _raise_not_found(*_args, **_kwargs):
        raise module.HTTPException(
            status_code=404,
            detail=(
                "No persisted curation prep extraction results were found for "
                "document document-1"
            ),
        )

    monkeypatch.setattr(module, "bootstrap_document_session", _raise_not_found)

    with pytest.raises(module.HTTPException) as exc:
        await module.post_document_bootstrap(
            "document-1",
            CurationDocumentBootstrapRequest(),
            user={"sub": "user-1"},
            db=object(),
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == (
        "No persisted curation prep extraction results were found for document document-1"
    )


@pytest.mark.asyncio
async def test_get_document_bootstrap_status_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = CurationDocumentBootstrapAvailabilityResponse(eligible=True)
    captured: dict[str, object] = {}

    def _get_document_bootstrap_availability(document_id, request, *, current_user_id, db):
        captured["document_id"] = document_id
        captured["request"] = request
        captured["current_user_id"] = current_user_id
        captured["db"] = db
        return expected

    monkeypatch.setattr(
        module,
        "get_document_bootstrap_availability",
        _get_document_bootstrap_availability,
    )

    db = object()
    response = await module.get_document_bootstrap_status(
        "document-1",
        CurationDocumentBootstrapRequest(
            adapter_key="reference_adapter",
            flow_run_id="flow-7",
        ),
        user={"sub": "user-1"},
        db=db,
    )

    assert response == expected
    assert captured == {
        "document_id": "document-1",
        "request": CurationDocumentBootstrapRequest(
            adapter_key="reference_adapter",
            flow_run_id="flow-7",
        ),
        "current_user_id": "user-1",
        "db": db,
    }


@pytest.mark.asyncio
async def test_post_evidence_recompute_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _recompute(request, *, current_user_id, actor_claims, db):
        captured["request"] = request
        captured["current_user_id"] = current_user_id
        captured["actor_claims"] = actor_claims
        captured["db"] = db
        return expected

    monkeypatch.setattr(module, "recompute_evidence", _recompute)

    request = CurationEvidenceRecomputeRequest(
        session_id="session-1",
        candidate_ids=["candidate-1"],
        force=True,
    )
    db = MagicMock()
    user = {"sub": "user-1", "email": "user-1@example.org"}

    response = await module.post_evidence_recompute(
        request,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured == {
        "request": request,
        "current_user_id": "user-1",
        "actor_claims": user,
        "db": db,
    }
    db.commit.assert_called_once_with()


@pytest.mark.asyncio
async def test_post_manual_candidate_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _create_manual_candidate(db, session_id, request, *, actor_claims):
        captured["db"] = db
        captured["session_id"] = session_id
        captured["request"] = request
        captured["actor_claims"] = actor_claims
        return expected

    monkeypatch.setattr(module, "create_manual_candidate", _create_manual_candidate)

    session_id = uuid4()
    request = CurationManualCandidateCreateRequest(
        session_id=str(session_id),
        adapter_key="reference_adapter",
        source="manual",
        display_label="Manual candidate",
        draft={
            "draft_id": "draft-temp-1",
            "candidate_id": "candidate-temp-1",
            "adapter_key": "reference_adapter",
            "version": 1,
            "title": "Manual candidate",
            "fields": [
                {
                    "field_key": "field_a",
                    "label": "Field A",
                    "value": "value alpha",
                    "seed_value": "value alpha",
                    "field_type": "string",
                    "group_key": "group_one",
                    "group_label": "Group One",
                    "order": 0,
                    "required": True,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "metadata": {},
                }
            ],
            "created_at": "2026-03-21T10:00:00Z",
            "updated_at": "2026-03-21T10:00:00Z",
            "metadata": {},
        },
        evidence_anchors=[],
    )
    db = MagicMock()
    user = {"sub": "user-1", "email": "user-1@example.org"}

    response = await module.post_manual_candidate(
        session_id,
        request,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured == {
        "db": db,
        "session_id": session_id,
        "request": request,
        "actor_claims": user,
    }


@pytest.mark.asyncio
async def test_post_manual_evidence_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _create_manual_evidence(request, *, actor_claims, db):
        captured["request"] = request
        captured["actor_claims"] = actor_claims
        captured["db"] = db
        return expected

    monkeypatch.setattr(module, "create_manual_evidence", _create_manual_evidence)

    request = CurationManualEvidenceCreateRequest(
        session_id="session-1",
        candidate_id="candidate-1",
        field_keys=["gene.symbol"],
        anchor=_anchor(),
        file_id="6f1c2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c",
        is_primary=True,
    )
    db = MagicMock()
    user = {"sub": "user-1", "email": "user-1@example.org"}

    response = await module.post_manual_evidence(
        request,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured == {
        "request": request,
        "actor_claims": user,
        "db": db,
    }
    db.commit.assert_called_once_with()


@pytest.mark.asyncio
async def test_post_manual_evidence_rolls_back_post_mutation_failure(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    monkeypatch.setattr(
        module,
        "create_manual_evidence",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("fault after evidence mutation")
        ),
    )
    db = _TransactionSpy()

    with pytest.raises(RuntimeError, match="fault after evidence mutation"):
        await module.post_manual_evidence(
            CurationManualEvidenceCreateRequest(
                session_id="session-1",
                candidate_id="candidate-1",
                field_keys=["gene.symbol"],
                anchor=_anchor(),
                file_id="6f1c2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c",
                is_primary=True,
            ),
            user={"sub": "user-1"},
            db=db,
        )

    assert db.commit_calls == 0
    assert db.rollback_calls == 1


@pytest.mark.asyncio
async def test_post_candidate_decision_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    import threading
    loop_thread = threading.get_ident()

    def _decide_candidate(db, candidate_id, request, actor_claims):
        assert threading.get_ident() != loop_thread
        captured["db"] = db
        captured["candidate_id"] = candidate_id
        captured["request"] = request
        captured["actor_claims"] = actor_claims
        return expected

    monkeypatch.setattr(module, "decide_candidate", _decide_candidate)

    candidate_id = uuid4()
    request = CurationCandidateDecisionRequest(
        session_id="session-1",
        candidate_id=str(candidate_id),
        action="accept",
        advance_queue=True,
    )
    db = MagicMock()
    user = {"sub": "user-1", "email": "user-1@example.org"}

    response = await module.post_candidate_decision(
        candidate_id,
        request,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured == {
        "db": db,
        "candidate_id": candidate_id,
        "request": request,
        "actor_claims": user,
    }


@pytest.mark.asyncio
async def test_delete_review_candidate_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _delete_candidate(db, session_id, candidate_id, *, actor_claims):
        captured["db"] = db
        captured["session_id"] = session_id
        captured["candidate_id"] = candidate_id
        captured["actor_claims"] = actor_claims
        return expected

    monkeypatch.setattr(module, "delete_candidate", _delete_candidate)

    session_id = uuid4()
    candidate_id = uuid4()
    db = MagicMock()
    user = {"sub": "user-1", "email": "user-1@example.org"}

    response = await module.delete_review_candidate(
        session_id,
        candidate_id,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured == {
        "db": db,
        "session_id": session_id,
        "candidate_id": candidate_id,
        "actor_claims": user,
    }


@pytest.mark.asyncio
async def test_patch_review_candidate_draft_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _update_candidate_draft(db, session_id, candidate_id, request, actor_claims):
        captured["db"] = db
        captured["session_id"] = session_id
        captured["candidate_id"] = candidate_id
        captured["request"] = request
        captured["actor_claims"] = actor_claims
        return expected

    monkeypatch.setattr(module, "update_candidate_draft", _update_candidate_draft)

    session_id = uuid4()
    candidate_id = uuid4()
    request = CurationCandidateDraftUpdateRequest(
        session_id=str(session_id),
        candidate_id=str(candidate_id),
        draft_id=str(uuid4()),
        expected_version=2,
        field_changes=[
            {
                "field_key": "field_a",
                "value": "updated",
            }
        ],
        autosave=True,
    )
    db = MagicMock()
    user = {"sub": "user-1", "email": "user-1@example.org"}

    response = await module.patch_review_candidate_draft(
        session_id,
        candidate_id,
        request,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured == {
        "db": db,
        "session_id": session_id,
        "candidate_id": candidate_id,
        "request": request,
        "actor_claims": user,
    }


@pytest.mark.asyncio
async def test_patch_review_envelope_field_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _patch_envelope_field(db, session_id, request, actor_claims):
        captured["db"] = db
        captured["session_id"] = session_id
        captured["request"] = request
        captured["actor_claims"] = actor_claims
        return expected

    monkeypatch.setattr(module, "patch_envelope_field", _patch_envelope_field)

    session_id = uuid4()
    request = CurationEnvelopeFieldPatchRequest(
        session_id=str(session_id),
        envelope_id="env-1",
        expected_revision=1,
        object_id="gene-1",
        field_path="gene.symbol",
        before="abc-1",
        value="abc-2",
        reason="Curator correction.",
    )
    db = MagicMock()
    user = {"sub": "user-1", "email": "user-1@example.org"}

    response = await module.patch_review_envelope_field(
        session_id,
        "env-1",
        request,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured == {
        "db": db,
        "session_id": session_id,
        "request": request,
        "actor_claims": user,
    }


@pytest.mark.asyncio
async def test_patch_review_envelope_field_rejects_path_body_mismatch(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    session_id = uuid4()

    with pytest.raises(module.HTTPException) as exc:
        await module.patch_review_envelope_field(
            session_id,
            "env-2",
            CurationEnvelopeFieldPatchRequest(
                session_id=str(session_id),
                envelope_id="env-1",
                expected_revision=1,
                object_id="gene-1",
                field_path="gene.symbol",
                before="abc-1",
                value="abc-2",
            ),
            user={"sub": "user-1"},
            db=object(),
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Path envelope_id does not match request body envelope_id"








@pytest.mark.asyncio
async def test_post_submission_preview_delegates_to_service(monkeypatch):
    from src.lib.document_sources import access as document_source_access

    monkeypatch.setattr(document_source_access, "is_dev_mode", lambda: False)
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _submission_preview(db, session_id, request, *, actor_claims, auth_context=None):
        captured["db"] = db
        captured["session_id"] = session_id
        captured["request"] = request
        captured["actor_claims"] = actor_claims
        captured["auth_context"] = auth_context
        return expected

    monkeypatch.setattr(module, "submission_preview", _submission_preview)

    session_id = uuid4()
    request = CurationSubmissionPreviewRequest(
        session_id=str(session_id),
        mode="preview",
        candidate_ids=[str(uuid4())],
        include_payload=True,
    )
    http_request = SimpleNamespace(
        cookies={"auth_token": "cookie-id-token-preview"},
        state=SimpleNamespace(),
    )
    db = MagicMock()
    user = {
        "sub": "user-1",
        "iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
        "cognito:groups": ["rgd-curators"],
    }

    response = await module.post_submission_preview(
        session_id,
        request,
        http_request,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured["db"] is db
    assert captured["session_id"] == session_id
    assert captured["request"] is request
    assert captured["actor_claims"] == user
    assert captured["auth_context"].bearer_token == "cookie-id-token-preview"
    assert captured["auth_context"].authorized_group_ids == ("RGD",)
    db.commit.assert_called_once_with()


@pytest.mark.asyncio
async def test_post_submission_execute_delegates_to_service(monkeypatch):
    from src.lib.document_sources import access as document_source_access

    monkeypatch.setattr(document_source_access, "is_dev_mode", lambda: False)
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _execute_submission(db, session_id, request, *, actor_claims, auth_context=None):
        captured["db"] = db
        captured["session_id"] = session_id
        captured["request"] = request
        captured["actor_claims"] = actor_claims
        captured["auth_context"] = auth_context
        return expected

    monkeypatch.setattr(module, "execute_submission", _execute_submission)

    session_id = uuid4()
    request = CurationSubmissionExecuteRequest(
        session_id=str(session_id),
        idempotency_key=str(uuid4()),
        target_key="review_export_bundle",
        candidate_ids=[str(uuid4())],
    )
    http_request = SimpleNamespace(
        cookies={"auth_token": "stale-cookie-token"},
        state=SimpleNamespace(refreshed_id_token="refreshed-id-token-exec"),
    )
    user = {
        "sub": "user-1",
        "iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
        "email": "user-1@example.org",
        "cognito:groups": ["WormBaseCurator"],
    }
    db = _TransactionSpy()

    response = await module.post_submission_execute(
        session_id,
        request,
        http_request,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured["db"] is db
    assert captured["session_id"] == session_id
    assert captured["request"] is request
    assert captured["actor_claims"] == user
    assert captured["auth_context"].bearer_token == "refreshed-id-token-exec"
    assert captured["auth_context"].authorized_group_ids == ("WB",)
    assert db.commit_calls == 1
    assert db.rollback_calls == 0


@pytest.mark.asyncio
async def test_post_submission_preview_ignores_cookie_in_dev_mode_or_without_issuer(monkeypatch):
    from src.lib.document_sources import access as document_source_access

    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    captured_contexts = []

    def _submission_preview(db, session_id, request, *, actor_claims, auth_context=None):
        _ = db, session_id, request, actor_claims
        captured_contexts.append(auth_context)
        return object()

    monkeypatch.setattr(module, "submission_preview", _submission_preview)
    session_id = uuid4()
    request = CurationSubmissionPreviewRequest(session_id=str(session_id), mode="preview")
    http_request = SimpleNamespace(
        cookies={"auth_token": "unvalidated-browser-cookie"},
        state=SimpleNamespace(),
    )

    # Missing issuer claim -> cookie must NOT be forwarded.
    monkeypatch.setattr(document_source_access, "is_dev_mode", lambda: False)
    await module.post_submission_preview(
        session_id,
        request,
        http_request,
        user={"sub": "user-1", "cognito:groups": ["WormBaseCurator"]},
        db=MagicMock(),
    )

    # DEV_MODE=true -> cookie must NOT be forwarded even if claims contain an issuer.
    monkeypatch.setattr(document_source_access, "is_dev_mode", lambda: True)
    await module.post_submission_preview(
        session_id,
        request,
        http_request,
        user={
            "sub": "dev-user-123",
            "iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
            "cognito:groups": ["WormBaseCurator"],
        },
        db=MagicMock(),
    )

    assert [ctx.bearer_token for ctx in captured_contexts] == [None, None]
    assert [ctx.authorized_group_ids for ctx in captured_contexts] == [("WB",), ("WB",)]


@pytest.mark.asyncio
async def test_post_submission_execute_rolls_back_rejected_attempt(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))

    def _reject_submission(*_args, **_kwargs):
        raise module.HTTPException(status_code=400, detail="No eligible candidates")

    monkeypatch.setattr(module, "execute_submission", _reject_submission)

    session_id = uuid4()
    request = CurationSubmissionExecuteRequest(
        session_id=str(session_id),
        idempotency_key=str(uuid4()),
        target_key="review_export_bundle",
        candidate_ids=[str(uuid4())],
    )
    http_request = SimpleNamespace(cookies={}, state=SimpleNamespace())
    db = _TransactionSpy()

    with pytest.raises(module.HTTPException, match="No eligible candidates"):
        await module.post_submission_execute(
            session_id,
            request,
            http_request,
            user={"sub": "user-1"},
            db=db,
        )

    assert db.commit_calls == 0
    assert db.rollback_calls == 1


@pytest.mark.asyncio
async def test_post_submission_retry_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _retry_submission(
        db, session_id, submission_id, request, *, actor_claims, auth_context=None
    ):
        captured["db"] = db
        captured["session_id"] = session_id
        captured["submission_id"] = submission_id
        captured["request"] = request
        captured["actor_claims"] = actor_claims
        captured["auth_context"] = auth_context
        return expected

    monkeypatch.setattr(module, "retry_submission", _retry_submission)

    session_id = uuid4()
    submission_id = uuid4()
    request = CurationSubmissionRetryRequest(
        submission_id=str(submission_id),
        reason="Retry after downstream outage.",
    )
    http_request = SimpleNamespace(
        cookies={"auth_token": "cookie-should-not-pass-for-api-key"},
        state=SimpleNamespace(),
    )
    user = {"sub": "api-key-test-user", "email": "user-1@example.org"}
    db = _TransactionSpy()

    response = await module.post_submission_retry(
        session_id,
        submission_id,
        request,
        http_request,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured["db"] is db
    assert captured["session_id"] == session_id
    assert captured["submission_id"] == submission_id
    assert captured["request"] is request
    assert captured["actor_claims"] == user
    assert captured["auth_context"].bearer_token is None
    assert db.commit_calls == 1
    assert db.rollback_calls == 0


@pytest.mark.asyncio
async def test_get_submission_history_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _get_submission(db, session_id, submission_id, *, owner_sub):
        captured["owner_sub"] = owner_sub
        captured["db"] = db
        captured["session_id"] = session_id
        captured["submission_id"] = submission_id
        return expected

    monkeypatch.setattr(module, "get_submission", _get_submission)

    session_id = uuid4()
    submission_id = uuid4()
    db = object()

    response = await module.get_submission_history(
        session_id,
        submission_id,
        user={"sub": "user-1"},
        db=db,
    )

    assert response is expected
    assert captured == {
        "owner_sub": "user-1",
        "db": db,
        "session_id": session_id,
        "submission_id": submission_id,
    }


@pytest.mark.asyncio
async def test_get_review_flow_runs_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _list_flow_runs(db, request, *, current_user_id):
        captured["db"] = db
        captured["request"] = request
        captured["current_user_id"] = current_user_id
        return expected

    monkeypatch.setattr(module, "list_flow_runs", _list_flow_runs)

    request = CurationFlowRunListRequest()
    db = object()

    response = await module.get_review_flow_runs(
        request=request,
        user={"sub": "user-1"},
        db=db,
    )

    assert response is expected
    assert captured == {
        "db": db,
        "request": request,
        "current_user_id": "user-1",
    }


@pytest.mark.asyncio
async def test_get_review_flow_run_sessions_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _list_flow_run_sessions(db, request, *, current_user_id):
        captured["db"] = db
        captured["request"] = request
        captured["current_user_id"] = current_user_id
        return expected

    monkeypatch.setattr(module, "list_flow_run_sessions", _list_flow_run_sessions)

    request = CurationFlowRunSessionsRequest(flow_run_id="flow-alpha", page=2, page_size=10)
    db = object()

    response = await module.get_review_flow_run_sessions(
        request=request,
        user={"sub": "user-1"},
        db=db,
    )

    assert response is expected
    assert captured == {
        "db": db,
        "request": request,
        "current_user_id": "user-1",
    }


@pytest.mark.asyncio
async def test_get_review_session_stats_passes_current_user_scope_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _get_session_stats(db, request, *, current_user_id):
        captured["db"] = db
        captured["request"] = request
        captured["current_user_id"] = current_user_id
        return expected

    monkeypatch.setattr(module, "get_session_stats", _get_session_stats)

    request = CurationSessionStatsRequest()
    db = object()

    response = await module.get_review_session_stats(
        request=request,
        user={"uid": "uid-1"},
        db=db,
    )

    assert response is expected
    assert captured == {
        "db": db,
        "request": request,
        "current_user_id": "uid-1",
    }


@pytest.mark.asyncio
async def test_get_next_review_session_passes_current_user_scope_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _get_next_session(db, request, *, current_user_id):
        captured["db"] = db
        captured["request"] = request
        captured["current_user_id"] = current_user_id
        return expected

    monkeypatch.setattr(module, "get_next_session", _get_next_session)

    request = CurationNextSessionRequest()
    db = object()

    response = await module.get_next_review_session(
        request=request,
        user={"sub": "user-1"},
        db=db,
    )

    assert response is expected
    assert captured == {
        "db": db,
        "request": request,
        "current_user_id": "user-1",
    }


@pytest.mark.asyncio
async def test_post_evidence_resolve_delegates_to_service(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    expected = object()
    captured: dict[str, object] = {}

    def _resolve_evidence(request, *, current_user_id, db):
        captured["request"] = request
        captured["current_user_id"] = current_user_id
        captured["db"] = db
        return expected

    monkeypatch.setattr(module, "resolve_evidence", _resolve_evidence)

    request = CurationEvidenceResolveRequest(
        session_id="session-1",
        candidate_id="candidate-1",
        field_key="gene.symbol",
        anchor=_anchor(),
        file_id="6f1c2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c",
        replace_existing=True,
    )
    db = MagicMock()
    user = {"sub": "user-1", "email": "user-1@example.org"}

    response = await module.post_evidence_resolve(
        request,
        user=user,
        db=db,
    )

    assert response is expected
    assert captured == {
        "request": request,
        "current_user_id": "user-1",
        "db": db,
    }
    db.commit.assert_called_once_with()


@pytest.mark.asyncio
async def test_trigger_chat_prep_maps_value_error_to_http_400(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=module.logger.name)
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))

    async def _raise_value_error(*_args, **_kwargs):
        raise ValueError("No candidate annotations are available from this chat yet.")

    monkeypatch.setattr(module, "prepare_chat_curation_sessions", _raise_value_error)

    with pytest.raises(module.HTTPException) as exc:
        await module.trigger_chat_prep(
            CurationPrepChatRunRequest(session_id="session-1"),
            user={"sub": "user-1"},
            db=object(),
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid curation prep request"
    assert "No candidate annotations" not in str(exc.value.detail)
    assert "No candidate annotations" in caplog.text


@pytest.mark.asyncio
async def test_trigger_chat_prep_refuses_a_result_quoting_a_removed_file_with_its_code(monkeypatch):
    from src.lib.curation_workspace.removed_file_gate import ResultQuotesRemovedFile

    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))

    async def _refuse(*_args, **_kwargs):
        raise ResultQuotesRemovedFile()

    monkeypatch.setattr(module, "prepare_chat_curation_sessions", _refuse)

    with pytest.raises(module.HTTPException) as exc:
        await module.trigger_chat_prep(
            CurationPrepChatRunRequest(session_id="session-1"),
            user={"sub": "user-1"},
            db=object(),
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == {"error": "result_quotes_removed_file"}


@pytest.mark.asyncio
async def test_trigger_chat_prep_returns_service_payload(monkeypatch):
    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))

    async def _run_chat_prep(*_args, **_kwargs):
        return CurationPrepChatRunResponse(
            summary_text="Prepared 2 candidate annotations for curation review.",
            document_id="document-1",
            candidate_count=2,
            warnings=["Review evidence alignment before downstream normalization."],
            processing_notes=["Prepared from chat extraction context."],
            adapter_keys=["reference_adapter"],
            prepared_sessions=[],
        )

    monkeypatch.setattr(module, "prepare_chat_curation_sessions", _run_chat_prep)

    response = await module.trigger_chat_prep(
        CurationPrepChatRunRequest(session_id="session-1"),
        user={"sub": "user-1"},
        db=object(),
    )

    assert response.candidate_count == 2
    assert response.document_id == "document-1"
    assert response.summary_text == "Prepared 2 candidate annotations for curation review."


# --- KANBAN-1773: internal integrity failures are not curator 422s -----------


def test_envelope_integrity_failure_rolls_back_and_returns_server_error():
    """A broken canonical envelope is our defect, not a curator 422."""
    db = _TransactionSpy()
    findings = [{"field_path": "metadata.evidence_records.0.status", "reason": "invalid_envelope"}]
    error = module.EnvelopeIntegrityError(findings)

    with pytest.raises(module.HTTPException) as caught:
        module._run_curation_mutation(db, lambda: (_ for _ in ()).throw(error))

    assert caught.value.status_code == 500
    assert caught.value.detail["code"] == "envelope_integrity"
    assert caught.value.detail["code"] != "output_structure_conformance"
    assert "does not need to change" in caught.value.detail["message"]
    assert caught.value.detail["findings"] == findings
    assert db.commit_calls == 0
    assert db.rollback_calls == 1


@pytest.mark.asyncio
async def test_workspace_round_is_committed_without_running_a_provider(monkeypatch):
    from src.lib.curation_workspace import review_operations
    from src.schemas.workspace_review import WorkspaceReviewRequest
    monkeypatch.setattr(module, 'provision_user_async', AsyncMock(return_value=None))
    expected = {'operation_id': str(uuid4()), 'state': 'queued'}
    observed = []
    monkeypatch.setattr(review_operations, 'submit', lambda db, **kw: observed.append(kw) or expected)
    monkeypatch.setattr(review_operations, 'execute', lambda *args: pytest.fail('HTTP must not run a provider'))
    db = MagicMock()
    sid, cid, rid = uuid4(), uuid4(), uuid4()
    response = await module.post_workspace_review_operation(sid,
        WorkspaceReviewRequest(request_id=rid, candidate_ids=[cid], guidance='Check B'),
        user={'sub': 'user-1', 'cognito:groups': ['zfin-curators']}, db=db)
    assert response == expected
    assert observed == [{'owner_id': 'user-1', 'session_id': str(sid), 'request_id': str(rid),
                         'candidate_ids': [str(cid)], 'guidance': 'Check B', 'groups': ['ZFIN']}]
    db.commit.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,status,detail", [
    ("source_projection_invalid", 500,
     "A system error stopped this save before it changed anything, and it was reported. "
     "Your saved results are unchanged."),
    ("referenced", 409, 'This record refers to "B", which is still removed from the results; '
                        "restore that record first"),
])
async def test_a_restore_stopped_by_a_system_error_reads_as_plain_words(monkeypatch, error, status, detail):
    """v0.11.6: an invalid review source is a system error, never a curator conflict or a code name.

    A restore the curator can act on (restore the referenced record first) stays a conflict with its words.
    """
    from src.lib.validation_history.store import HistoryConflict
    from src.lib.validation_review.admission import ReviewStopped
    from src.schemas.workspace_review import WorkspaceRecordRestoreRequest

    monkeypatch.setattr(module, 'provision_user_async', AsyncMock(return_value=None))

    def restore(*args, **kwargs):
        raise HistoryConflict(detail) if error == "referenced" else ReviewStopped(error)

    monkeypatch.setattr('src.lib.curation_workspace.record_retirement_service.restore', restore)
    with pytest.raises(module.HTTPException) as caught:
        await module.restore_workspace_record('envelope-1', WorkspaceRecordRestoreRequest(
            request_id=uuid4(), target_id=uuid4(), expected_version=1, reason='Review it again'),
            user={'sub': 'user-1'})
    assert (caught.value.status_code, caught.value.detail) == (status, detail)


@pytest.mark.asyncio
async def test_set_aside_records_are_read_for_the_caller_only(monkeypatch):
    """ALL-1561: the read-only viewer lists the caller's own set-aside records of one run and paper."""
    from src.schemas.set_aside_records import FlowRunSetAsideRecordsResponse

    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))
    document_id = uuid4()
    expected = FlowRunSetAsideRecordsResponse(flow_run_id="flow-alpha", document_id=str(document_id),
                                              set_aside_count=0, results=[])
    captured = {}

    def _list(**kwargs):
        captured.update(kwargs)
        return expected

    monkeypatch.setattr(module, "list_set_aside_records", _list)
    response = await module.get_flow_run_set_aside_records(
        flow_run_id="flow-alpha", document_id=document_id, user={"sub": "user-1"})
    assert response is expected
    assert captured == {"user_id": "user-1", "flow_run_id": "flow-alpha",
                        "document_id": str(document_id), "included_keys": None}


@pytest.mark.asyncio
async def test_retire_workspace_record_delegates_with_owner_and_groups(monkeypatch):
    from src.schemas.workspace_review import WorkspaceRecordRetireRequest

    monkeypatch.setattr(module, 'provision_user_async', AsyncMock(return_value=None))
    monkeypatch.setattr(module, '_authenticated_active_groups', lambda _user: ['FB'])
    captured = {}
    expected = {'decision_id': 'dec-1', 'decision': 'retire', 'target_id': 't-1', 'retired': True}

    def fake_retire(envelope_id, *, owner_id, request, groups):
        captured.update(envelope_id=envelope_id, owner_id=owner_id, request=request, groups=groups)
        return expected

    monkeypatch.setattr('src.lib.curation_workspace.record_retirement_service.retire', fake_retire)
    request = WorkspaceRecordRetireRequest(
        request_id=uuid4(), target_id=uuid4(), expected_version=2, reason='Out of scope background allele')
    response = await module.retire_workspace_record(
        'envelope-1', request, user={'sub': 'user-1'})
    assert response == expected
    assert captured == {'envelope_id': 'envelope-1', 'owner_id': 'user-1', 'request': request, 'groups': ['FB']}


def test_retire_workspace_record_rejects_blank_reason():
    from pydantic import ValidationError
    from src.schemas.workspace_review import WorkspaceRecordRetireRequest

    with pytest.raises(ValidationError):
        WorkspaceRecordRetireRequest(request_id=uuid4(), target_id=uuid4(), expected_version=0, reason='')
    with pytest.raises(ValidationError):
        WorkspaceRecordRetireRequest(request_id=uuid4(), target_id=uuid4(), expected_version=0, reason='   ')


@pytest.mark.asyncio
@pytest.mark.parametrize("error_kind,status,detail", [
    ("access", 403, "Workspace review unavailable"),
    ("conflict", 409, 'Record "Construct A" still refers to this record; remove that record first, or keep this record'),
    ("stale", 409, "Workspace envelope changed; refresh and try again"),
    ("system", 500, None),
])
async def test_retire_workspace_record_maps_errors_cleanly(monkeypatch, error_kind, status, detail):
    from src.lib.domain_envelopes.persistence import StaleDomainEnvelopeRevisionError
    from src.lib.validation_history.store import HistoryAccessError, HistoryConflict
    from src.lib.validation_review.admission import (
        REVIEW_SYSTEM_ERROR_DETAIL, ReviewStopped, SOURCE_PROJECTION_INVALID,
    )
    from src.schemas.workspace_review import WorkspaceRecordRetireRequest

    monkeypatch.setattr(module, 'provision_user_async', AsyncMock(return_value=None))
    expected_detail = REVIEW_SYSTEM_ERROR_DETAIL if detail is None else detail

    def fake_retire(*args, **kwargs):
        if error_kind == "access":
            raise HistoryAccessError("denied")
        if error_kind == "conflict":
            raise HistoryConflict(expected_detail)
        if error_kind == "stale":
            raise StaleDomainEnvelopeRevisionError(
                envelope_id='envelope-1', expected_revision=1, actual_revision=2)
        raise ReviewStopped(SOURCE_PROJECTION_INVALID)

    monkeypatch.setattr('src.lib.curation_workspace.record_retirement_service.retire', fake_retire)
    with pytest.raises(module.HTTPException) as caught:
        await module.retire_workspace_record('envelope-1', WorkspaceRecordRetireRequest(
            request_id=uuid4(), target_id=uuid4(), expected_version=1, reason='Exclude record'),
            user={'sub': 'user-1'})
    assert (caught.value.status_code, caught.value.detail) == (status, expected_detail)


@pytest.mark.asyncio
async def test_restore_workspace_record_maps_stale_envelope_revision_to_409(monkeypatch):
    from src.lib.domain_envelopes.persistence import StaleDomainEnvelopeRevisionError
    from src.schemas.workspace_review import WorkspaceRecordRestoreRequest

    monkeypatch.setattr(module, 'provision_user_async', AsyncMock(return_value=None))

    def fake_restore(*args, **kwargs):
        raise StaleDomainEnvelopeRevisionError(
            envelope_id='envelope-1', expected_revision=1, actual_revision=2)

    monkeypatch.setattr('src.lib.curation_workspace.record_retirement_service.restore', fake_restore)
    with pytest.raises(module.HTTPException) as caught:
        await module.restore_workspace_record('envelope-1', WorkspaceRecordRestoreRequest(
            request_id=uuid4(), target_id=uuid4(), expected_version=1, reason='Bring back'),
            user={'sub': 'user-1'})
    assert (caught.value.status_code, caught.value.detail) == (409, 'Workspace envelope changed; refresh and try again')


@pytest.mark.asyncio
async def test_set_aside_records_of_a_run_without_the_callers_results_are_not_found(monkeypatch):
    from fastapi import HTTPException
    from src.lib.flows.set_aside_records import FlowRunResultsNotFound

    monkeypatch.setattr(module, "provision_user_async", AsyncMock(return_value=None))

    def _list(**kwargs):
        raise FlowRunResultsNotFound("none")

    monkeypatch.setattr(module, "list_set_aside_records", _list)
    with pytest.raises(HTTPException) as raised:
        await module.get_flow_run_set_aside_records(
            flow_run_id="someone-elses-run", document_id=uuid4(), user={"sub": "user-1"})
    assert raised.value.status_code == 404
