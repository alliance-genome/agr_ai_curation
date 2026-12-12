"""Inventory-facing curation workspace session endpoints."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import logging
from typing import Annotated, Any, Callable, NoReturn, TypeVar
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from src.api.auth import get_auth_dependency
from src.api.curation_workspace_access import (
    owned_benchmark_session_in_path,
    owned_candidate_in_path,
    owned_document_in_path,
    owned_document_in_session_create,
    owned_operation_in_path,
    owned_session_in_candidate_decision,
    owned_session_in_evidence_recompute,
    owned_session_in_evidence_resolve,
    owned_session_in_manual_evidence,
    owned_session_in_path,
    owned_snapshot_in_path,
    owned_submission_in_path,
    visible_envelope_in_path,
    require_current_user_id as _require_current_user_id,
)
from src.lib.curation_workspace.removed_file_gate import ResultQuotesRemovedFile
from src.lib.curation_workspace.cv_lookup_service import get_cv_options
from src.lib.curation_workspace.typeahead_service import (
    is_typeahead_candidate_key,
    resolve_typeahead_selection,
    search_typeahead,
)
from src.lib.curation_workspace.session_serializers import CurationCandidateEnvelopeMissingError
from src.lib.curation_workspace.bootstrap_service import (
    bootstrap_document_session,
    create_manual_session,
    get_document_bootstrap_availability,
    prepare_chat_curation_sessions,
)
from src.lib.curation_workspace.benchmark_snapshots import (
    CurationBenchmarkSnapshotError,
    create_benchmark_snapshot,
    handoff_benchmark_snapshot,
    list_benchmark_handoff_destinations,
    load_benchmark_snapshot_bytes,
)
from src.lib.curation_workspace.curation_prep_invocation import (
    build_chat_curation_prep_preview,
)
from src.lib.curation_workspace.document_reference import (
    find_document_reference,
    link_document_reference,
    require_document_can_be_linked,
    unlink_document_reference,
)
from src.lib.curation_workspace.evidence_service import (
    create_manual_evidence,
    recompute_evidence,
    resolve_evidence,
)
from src.lib.curation_workspace.saved_view_service import (
    create_saved_view as create_saved_view_record,
    delete_saved_view as delete_saved_view_record,
    list_saved_views as list_saved_view_records,
)
from src.lib.curation_workspace.submission_adapters import SubmissionAuthContext
from src.lib.document_sources.access import extract_curator_token
from src.lib.http_errors import raise_sanitized_http_exception
from src.lib.pdf_jobs.upload_intake_service import external_document_source_import_enabled
from src.lib.group_rules import get_groups_from_provider_groups
from src.lib.domain_packs.materialization import (
    DomainEnvelopeMaterializationError,
    DomainEnvelopeRevisionUnavailableError,
    materialize_persisted_envelope_review_rows,
)
from src.lib.curation_workspace.session_service import (
    RejectedEnvelopeFieldPatchError,
    create_manual_candidate,
    delete_candidate,
    bulk_accept_candidates,
    decide_candidate,
    execute_submission,
    get_submission,
    get_next_session,
    get_session_detail,
    get_session_workspace,
    get_session_stats,
    list_flow_run_sessions,
    list_flow_runs,
    list_sessions,
    patch_envelope_field,
    retry_submission,
    submission_preview,
    update_candidate_draft,
    update_session,
    waive_validation_finding,
)
from src.models.sql.database import get_db
from src.schemas.curation_prep import (
    CurationPrepChatPreviewResponse,
    CurationPrepChatRunRequest,
    CurationPrepChatRunResponse,
)
from src.schemas.workspace_review import (
    WorkspaceRecordRestoreRequest,
    WorkspaceRecordRetireRequest,
    WorkspaceReviewDecisionRequest,
    WorkspaceReviewRequest,
)
from src.schemas.curation_workspace import (
    CurationBulkAcceptRequest,
    CurationBulkAcceptResponse,
    CurationCandidateDecisionRequest,
    CurationCandidateDecisionResponse,
    CurationCandidateDeleteResponse,
    CurationDocumentReferenceRequest,
    CurationDocumentReferenceResult,
    CurationDocumentReferenceStatus,
    CurationCandidateDraftUpdateRequest,
    CurationCandidateDraftUpdateResponse,
    CurationBenchmarkErrorResponse,
    CurationBenchmarkDestinationListResponse,
    CurationBenchmarkHandoffRequest,
    CurationBenchmarkHandoffResponse,
    CurationBenchmarkSnapshotBundleV1,
    CurationBenchmarkSnapshotCreateRequest,
    CurationBenchmarkSnapshotCreateResponse,
    CurationDateRange,
    CurationDocumentBootstrapAvailabilityResponse,
    CurationDocumentBootstrapRequest,
    CurationDocumentBootstrapResponse,
    CurationEvidenceRecomputeRequest,
    CurationEvidenceRecomputeResponse,
    CurationEvidenceResolveRequest,
    CurationEvidenceResolveResponse,
    CurationCVOptionsResponse,
    CurationTypeaheadRequest,
    CurationTypeaheadResponse,
    CurationEnvelopeFieldPatchRequest,
    CurationEnvelopeFieldPatchResponse,
    CurationFlowRunListRequest,
    CurationFlowRunListResponse,
    CurationFlowRunSessionsRequest,
    CurationFlowRunSessionsResponse,
    CurationManualCandidateCreateRequest,
    CurationManualCandidateCreateResponse,
    CurationNextSessionRequest,
    CurationNextSessionResponse,
    CurationManualEvidenceCreateRequest,
    CurationManualEvidenceCreateResponse,
    CurationQueueNavigationDirection,
    CurationReviewSession,
    CurationSavedViewCreateRequest,
    CurationSavedViewCreateResponse,
    CurationSavedViewDeleteResponse,
    CurationSavedViewListResponse,
    CurationSessionFilters,
    CurationSessionCreateRequest,
    CurationSessionCreateResponse,
    CurationSessionListRequest,
    CurationSessionListResponse,
    CurationSessionSortField,
    CurationSessionStatsRequest,
    CurationSessionStatsResponse,
    CurationSessionStatus,
    CurationSubmissionExecuteRequest,
    CurationSubmissionExecuteResponse,
    CurationSubmissionHistoryResponse,
    CurationSubmissionPreviewRequest,
    CurationSubmissionPreviewResponse,
    CurationSubmissionRetryRequest,
    CurationSubmissionRetryResponse,
    CurationSessionUpdateRequest,
    CurationSessionUpdateResponse,
    CurationSortDirection,
    CurationValidationFindingWaiveRequest,
    CurationValidationFindingWaiveResponse,
    CurationWorkspaceResponse,
    DomainEnvelopeReviewRowsResponse,
)
from src.lib.flows.set_aside_records import FlowRunResultsNotFound, list_set_aside_records
from src.schemas.set_aside_records import FlowRunSetAsideRecordsResponse
from src.services.user_service import principal_from_claims, provision_user_async
from src.lib.agent_studio.profile_conformance import (
    EnvelopeIntegrityError,
    ProfileConformanceError,
    ProfileIdentityError,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/curation-workspace", tags=["Curation Workspace"])
_MutationResult = TypeVar("_MutationResult")


@contextmanager
def _candidate_envelope_errors():
    try:
        yield
    except CurationCandidateEnvelopeMissingError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc), "candidate_id": str(exc.candidate_id)},
        ) from exc


def _run_curation_mutation(
    db: Session,
    mutation: Callable[[], _MutationResult],
) -> _MutationResult:
    """Own the HTTP transaction around a shared-session mutation helper."""

    try:
        with _candidate_envelope_errors():
            result = mutation()
        db.commit()
        return result
    except EnvelopeIntegrityError as exc:
        # Our canonical envelope is broken, not the curator's Output Structure.
        # Must be caught before the profile handlers so it cannot be reported
        # as a 422 the curator is expected to act on (KANBAN-1773).
        if db.in_transaction():
            db.rollback()
        logger.error(
            "Canonical envelope integrity failure during curation mutation: %s",
            exc.issues,
            exc_info=exc,
        )
        raise HTTPException(
            status_code=500,
            detail={
                "code": exc.code,
                "message": str(exc),
                "findings": exc.issues,
            },
        ) from exc
    except (ProfileConformanceError, ProfileIdentityError) as exc:
        if db.in_transaction():
            db.rollback()
        detail: dict[str, object] = {
            "code": "output_structure_conformance" if isinstance(exc, ProfileConformanceError) else "output_structure_identity",
            "message": str(exc),
        }
        if isinstance(exc, ProfileConformanceError):
            detail["findings"] = exc.issues
        raise HTTPException(status_code=422, detail=detail) from exc
    except RejectedEnvelopeFieldPatchError:
        # Rejected patches intentionally retain their checkpoint and audit row.
        try:
            db.commit()
        except Exception:
            if db.in_transaction():
                db.rollback()
            raise
        raise
    except Exception:
        if db.in_transaction():
            db.rollback()
        raise


def _date_range(from_at: datetime | None, to_at: datetime | None) -> CurationDateRange | None:
    if from_at is None and to_at is None:
        return None
    return CurationDateRange(from_at=from_at, to_at=to_at)


def _session_filters_from_query(
    statuses: Annotated[list[CurationSessionStatus] | None, Query(alias="status")] = None,
    adapter_keys: Annotated[list[str] | None, Query(alias="adapter_key")] = None,
    tags: Annotated[list[str] | None, Query(alias="tag")] = None,
    flow_run_id: str | None = Query(default=None),
    origin_session_id: str | None = Query(default=None),
    document_id: str | None = Query(default=None),
    search: str | None = Query(default=None),
    saved_view_id: str | None = Query(default=None, alias="saved_view_id"),
    prepared_from: datetime | None = Query(default=None, alias="prepared_from"),
    prepared_to: datetime | None = Query(default=None, alias="prepared_to"),
    last_worked_from: datetime | None = Query(default=None, alias="last_worked_from"),
    last_worked_to: datetime | None = Query(default=None, alias="last_worked_to"),
) -> CurationSessionFilters:
    return CurationSessionFilters(
        statuses=statuses or [],
        adapter_keys=adapter_keys or [],
        tags=tags or [],
        flow_run_id=flow_run_id,
        origin_session_id=origin_session_id,
        document_id=document_id,
        search=search,
        saved_view_id=saved_view_id,
        prepared_between=_date_range(prepared_from, prepared_to),
        last_worked_between=_date_range(last_worked_from, last_worked_to),
    )


def _build_list_request(
    filters: CurationSessionFilters = Depends(_session_filters_from_query),
    sort_by: CurationSessionSortField = Query(default=CurationSessionSortField.PREPARED_AT),
    sort_direction: CurationSortDirection = Query(default=CurationSortDirection.DESC),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    group_by_flow_run: bool = Query(default=False),
) -> CurationSessionListRequest:
    return CurationSessionListRequest(
        filters=filters,
        sort_by=sort_by,
        sort_direction=sort_direction,
        page=page,
        page_size=page_size,
        group_by_flow_run=group_by_flow_run,
    )


def _build_stats_request(
    filters: CurationSessionFilters = Depends(_session_filters_from_query),
) -> CurationSessionStatsRequest:
    return CurationSessionStatsRequest(filters=filters)


def _build_flow_run_list_request(
    filters: CurationSessionFilters = Depends(_session_filters_from_query),
) -> CurationFlowRunListRequest:
    return CurationFlowRunListRequest(filters=filters)


def _build_flow_run_sessions_request(
    run_id: str,
    filters: CurationSessionFilters = Depends(_session_filters_from_query),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
) -> CurationFlowRunSessionsRequest:
    return CurationFlowRunSessionsRequest(
        flow_run_id=run_id,
        filters=filters,
        page=page,
        page_size=page_size,
    )


def _bootstrap_request_from_query(
    adapter_key: str | None = Query(default=None),
    flow_run_id: str | None = Query(default=None),
    origin_session_id: str | None = Query(default=None),
) -> CurationDocumentBootstrapRequest:
    return CurationDocumentBootstrapRequest(
        adapter_key=adapter_key,
        flow_run_id=flow_run_id,
        origin_session_id=origin_session_id,
    )


def _build_next_request(
    filters: CurationSessionFilters = Depends(_session_filters_from_query),
    current_session_id: str | None = Query(default=None),
    direction: CurationQueueNavigationDirection = Query(
        default=CurationQueueNavigationDirection.NEXT
    ),
    sort_by: CurationSessionSortField = Query(default=CurationSessionSortField.PREPARED_AT),
    sort_direction: CurationSortDirection = Query(default=CurationSortDirection.DESC),
) -> CurationNextSessionRequest:
    return CurationNextSessionRequest(
        current_session_id=current_session_id,
        direction=direction,
        filters=filters,
        sort_by=sort_by,
        sort_direction=sort_direction,
    )


def _authenticated_active_groups(user: dict) -> list[str]:
    raw_groups = user.get("groups")
    if raw_groups is None:
        raw_groups = user.get("cognito:groups", [])
    if not isinstance(raw_groups, list):
        raw_groups = [str(raw_groups)] if raw_groups else []
    return get_groups_from_provider_groups(raw_groups)


def _sanitized_benchmark_error(
    exc: CurationBenchmarkSnapshotError,
) -> CurationBenchmarkSnapshotError:
    try:
        raise CurationBenchmarkSnapshotError(
            exc.status_code,
            exc.error,
            exc.message,
        ) from None
    except CurationBenchmarkSnapshotError as sanitized:
        sanitized.__context__ = None
        sanitized.__cause__ = None
        return sanitized


def _raise_benchmark_error(exc: CurationBenchmarkSnapshotError) -> NoReturn:
    detail = {"error": exc.error, "message": exc.message}
    if exc.status_code >= 500:
        raise_sanitized_http_exception(
            logger,
            status_code=exc.status_code,
            detail=detail,
            log_message="Curation benchmark snapshot operation failed",
            exc=_sanitized_benchmark_error(exc),
        )
    raise HTTPException(status_code=exc.status_code, detail=detail) from None


class _BenchmarkSnapshotPersistenceError(RuntimeError):
    """Sanitized snapshot persistence failure safe for logs and Sentry."""


def _sanitized_snapshot_persistence_error(
    orig_type_name: str,
) -> _BenchmarkSnapshotPersistenceError:
    try:
        raise _BenchmarkSnapshotPersistenceError(
            f"Curation benchmark snapshot persistence failed ({orig_type_name})"
        ) from None
    except _BenchmarkSnapshotPersistenceError as sanitized:
        sanitized.__context__ = None
        sanitized.__cause__ = None
        return sanitized


_BENCHMARK_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    code: {"model": CurationBenchmarkErrorResponse}
    for code in (400, 403, 404, 409, 413, 500, 503)
}


@router.get(
    "/benchmark-destinations",
    response_model=CurationBenchmarkDestinationListResponse,
    responses=_BENCHMARK_ERROR_RESPONSES,
)
async def get_benchmark_destinations(
    user: dict = get_auth_dependency(),
) -> CurationBenchmarkDestinationListResponse:
    _require_current_user_id(user)
    try:
        return list_benchmark_handoff_destinations()
    except CurationBenchmarkSnapshotError as exc:
        _raise_benchmark_error(exc)


@router.post(
    "/sessions/{session_id}/envelopes/{envelope_id}/benchmark-snapshots",
    dependencies=[Depends(owned_benchmark_session_in_path)],
    response_model=CurationBenchmarkSnapshotCreateResponse,
    responses=_BENCHMARK_ERROR_RESPONSES,
)
async def post_benchmark_snapshot(
    session_id: UUID,
    envelope_id: str,
    request: CurationBenchmarkSnapshotCreateRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationBenchmarkSnapshotCreateResponse:
    await provision_user_async(principal_from_claims(user))
    owner_subject = _require_current_user_id(user)
    try:
        result = create_benchmark_snapshot(
            db,
            session_id=session_id,
            envelope_id=envelope_id,
            expected_revision=request.expected_revision,
            current_user_id=owner_subject,
        )
        db.commit()
        return result
    except CurationBenchmarkSnapshotError as exc:
        db.rollback()
        _raise_benchmark_error(exc)
    except Exception as exc:
        db.rollback()
        sanitized = _sanitized_snapshot_persistence_error(type(exc).__name__)
        raise_sanitized_http_exception(
            logger,
            status_code=500,
            detail={
                "error": "snapshot_persistence_failed",
                "message": "Curation snapshot could not be persisted",
            },
            log_message="Curation benchmark snapshot persistence failed",
            exc=sanitized,
        )


@router.get(
    "/benchmark-snapshots/{snapshot_id}/download",
    dependencies=[Depends(owned_snapshot_in_path)],
    response_class=Response,
    responses={
        200: {"model": CurationBenchmarkSnapshotBundleV1},
        **_BENCHMARK_ERROR_RESPONSES,
    },
)
async def download_benchmark_snapshot(
    snapshot_id: UUID,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> Response:
    await provision_user_async(principal_from_claims(user))
    try:
        content = load_benchmark_snapshot_bytes(
            db, snapshot_id=snapshot_id, current_user_id=_require_current_user_id(user)
        )
    except CurationBenchmarkSnapshotError as exc:
        _raise_benchmark_error(exc)
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="curation-benchmark-{snapshot_id}.json"'},
    )


@router.post(
    "/benchmark-snapshots/{snapshot_id}/handoffs",
    dependencies=[Depends(owned_snapshot_in_path)],
    response_model=CurationBenchmarkHandoffResponse,
    response_model_exclude_none=True,
    responses=_BENCHMARK_ERROR_RESPONSES,
)
async def post_benchmark_snapshot_handoff(
    snapshot_id: UUID,
    request: CurationBenchmarkHandoffRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationBenchmarkHandoffResponse:
    await provision_user_async(principal_from_claims(user))
    try:
        return await handoff_benchmark_snapshot(
            db,
            snapshot_id=snapshot_id,
            destination_id=request.destination_id,
            current_user_id=_require_current_user_id(user),
            sender_issuer=user.get("iss"),
            sender_subject=user.get("sub"),
        )
    except CurationBenchmarkSnapshotError as exc:
        if db.in_transaction():
            db.rollback()
        _raise_benchmark_error(exc)


@router.post(
    "/benchmark-snapshots/{snapshot_id}/handoffs/retry",
    dependencies=[Depends(owned_snapshot_in_path)],
    response_model=CurationBenchmarkHandoffResponse,
    response_model_exclude_none=True,
    responses=_BENCHMARK_ERROR_RESPONSES,
)
async def retry_benchmark_snapshot_handoff(
    snapshot_id: UUID,
    request: CurationBenchmarkHandoffRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationBenchmarkHandoffResponse:
    """Explicit recovery of a saved delivery, using its original bytes and identity."""
    await provision_user_async(principal_from_claims(user))
    try:
        return await handoff_benchmark_snapshot(
            db, snapshot_id=snapshot_id, destination_id=request.destination_id,
            current_user_id=_require_current_user_id(user),
            sender_issuer=user.get("iss"), sender_subject=user.get("sub"),
            retry_delivery=True,
        )
    except CurationBenchmarkSnapshotError as exc:
        if db.in_transaction():
            db.rollback()
        _raise_benchmark_error(exc)


@router.get("/sessions", response_model=CurationSessionListResponse)
async def list_review_sessions(
    request: CurationSessionListRequest = Depends(_build_list_request),
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationSessionListResponse:
    await provision_user_async(principal_from_claims(user))
    return list_sessions(db, request, current_user_id=_require_current_user_id(user))


@router.post("/sessions", dependencies=[Depends(owned_document_in_session_create)], response_model=CurationSessionCreateResponse)
async def post_review_session(
    request: CurationSessionCreateRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationSessionCreateResponse:
    await provision_user_async(principal_from_claims(user))
    user_id = _require_current_user_id(user)
    return create_manual_session(
        request,
        current_user_id=user_id,
        actor_claims=user,
        db=db,
    )


@router.get("/views", response_model=CurationSavedViewListResponse)
async def get_saved_views(
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationSavedViewListResponse:
    user_id = _require_current_user_id(user)
    await provision_user_async(principal_from_claims(user))
    return list_saved_view_records(db, current_user_id=user_id)


@router.post("/views", response_model=CurationSavedViewCreateResponse)
async def post_saved_view(
    request: CurationSavedViewCreateRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationSavedViewCreateResponse:
    user_id = _require_current_user_id(user)
    await provision_user_async(principal_from_claims(user))
    return create_saved_view_record(
        db,
        request,
        current_user_id=user_id,
    )


@router.delete("/views/{view_id}", response_model=CurationSavedViewDeleteResponse)
async def delete_saved_view(
    view_id: UUID,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationSavedViewDeleteResponse:
    user_id = _require_current_user_id(user)
    await provision_user_async(principal_from_claims(user))
    return delete_saved_view_record(
        db,
        view_id,
        current_user_id=user_id,
    )


@router.get("/sessions/stats", response_model=CurationSessionStatsResponse)
async def get_review_session_stats(
    request: CurationSessionStatsRequest = Depends(_build_stats_request),
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationSessionStatsResponse:
    await provision_user_async(principal_from_claims(user))
    return get_session_stats(
        db,
        request,
        current_user_id=_require_current_user_id(user),
    )


@router.get("/flow-runs", response_model=CurationFlowRunListResponse)
async def get_review_flow_runs(
    request: CurationFlowRunListRequest = Depends(_build_flow_run_list_request),
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationFlowRunListResponse:
    await provision_user_async(principal_from_claims(user))
    return list_flow_runs(db, request, current_user_id=_require_current_user_id(user))


@router.get("/flow-runs/{run_id}/sessions", response_model=CurationFlowRunSessionsResponse)
async def get_review_flow_run_sessions(
    request: CurationFlowRunSessionsRequest = Depends(_build_flow_run_sessions_request),
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationFlowRunSessionsResponse:
    await provision_user_async(principal_from_claims(user))
    return list_flow_run_sessions(db, request, current_user_id=_require_current_user_id(user))


@router.get("/flow-runs/{flow_run_id}/set-aside-records", response_model=FlowRunSetAsideRecordsResponse)
async def get_flow_run_set_aside_records(
    flow_run_id: str,
    document_id: UUID = Query(...),
    user: dict = get_auth_dependency(),
) -> FlowRunSetAsideRecordsResponse:
    """Read the run-wide list, including for historical count-only receipts."""
    return await _read_set_aside_records(flow_run_id, document_id, user, included_keys=None)


@router.post("/flow-runs/{flow_run_id}/set-aside-records", response_model=FlowRunSetAsideRecordsResponse)
async def get_output_set_aside_records(
    flow_run_id: str,
    included_keys: Annotated[set[str], Body(embed=True)],
    document_id: UUID = Query(...),
    user: dict = get_auth_dependency(),
) -> FlowRunSetAsideRecordsResponse:
    """Read the selected output's records. Its full receipt membership travels in the body."""
    return await _read_set_aside_records(flow_run_id, document_id, user, included_keys)


async def _read_set_aside_records(
    flow_run_id: str, document_id: UUID, user: dict, included_keys: set[str] | None,
) -> FlowRunSetAsideRecordsResponse:
    await provision_user_async(principal_from_claims(user))
    try:
        return await run_in_threadpool(list_set_aside_records, user_id=_require_current_user_id(user),
                                       flow_run_id=flow_run_id, document_id=str(document_id), included_keys=included_keys)
    except FlowRunResultsNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"Flow run {flow_run_id} not found") from exc


@router.get("/sessions/next", response_model=CurationNextSessionResponse)
async def get_next_review_session(
    request: CurationNextSessionRequest = Depends(_build_next_request),
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationNextSessionResponse:
    await provision_user_async(principal_from_claims(user))
    return get_next_session(db, request, current_user_id=_require_current_user_id(user))


@router.get("/sessions/{session_id}", dependencies=[Depends(owned_session_in_path)], response_model=None)
async def get_review_session(
    session_id: UUID,
    include_workspace: bool = Query(default=False),
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationReviewSession | CurationWorkspaceResponse:
    acting_user = await provision_user_async(principal_from_claims(user))
    # The database reads and model building run in the thread pool so the
    # single worker's event loop keeps serving other users. Response encoding
    # still happens on the loop after this returns.
    owner_sub = _require_current_user_id(user)
    if include_workspace:
        with _review_row_errors(), _candidate_envelope_errors():
            return await run_in_threadpool(
                get_session_workspace, db, session_id, owner_sub=owner_sub,
                active_group_ids=_authenticated_active_groups(user), user_id=acting_user.id,
            )
    return await run_in_threadpool(get_session_detail, db, session_id, owner_sub=owner_sub)


class _DocumentReferencePersistenceError(RuntimeError):
    """Sanitized document-reference persistence failure safe for logs and Sentry."""


def _sanitized_document_reference_persistence_error(
    operation: str,
    exc: BaseException,
) -> _DocumentReferencePersistenceError:
    orig = getattr(exc, "orig", None)
    orig_type_name = type(orig).__name__ if orig is not None else type(exc).__name__
    try:
        raise _DocumentReferencePersistenceError(
            f"Document reference {operation} failed ({orig_type_name})"
        ) from None
    except _DocumentReferencePersistenceError as sanitized:
        sanitized.__context__ = None
        sanitized.__cause__ = None
        return sanitized


def _run_session_document_reference_db_op(
    db: Session,
    *,
    operation: str,
    detail: str,
    commit: bool,
    fn: Callable[[], _MutationResult],
) -> _MutationResult:
    sanitized_failure: _DocumentReferencePersistenceError | None = None
    try:
        result = fn()
        if commit:
            db.commit()
        elif db.in_transaction():
            db.rollback()
        return result
    except HTTPException:
        if db.in_transaction():
            db.rollback()
        raise
    except Exception as exc:
        if db.in_transaction():
            db.rollback()
        sanitized_failure = _sanitized_document_reference_persistence_error(operation, exc)

    raise_sanitized_http_exception(
        logger,
        status_code=500,
        detail=detail,
        log_message=f"Session document reference {operation} persistence failed",
        exc=sanitized_failure,
    )


def _require_document_source_import() -> None:
    if not external_document_source_import_enabled():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Document-source import is disabled",
        )


@router.post(
    "/sessions/{session_id}/document-reference/find",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationDocumentReferenceResult,
)
async def find_session_document_reference(
    session_id: UUID,
    payload: CurationDocumentReferenceRequest,
    request: Request,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationDocumentReferenceResult:
    """Look up the paper an identifier names, without saving anything."""
    _require_document_source_import()
    acting_user = await provision_user_async(principal_from_claims(user))
    actor_db_user_id = acting_user.id if acting_user is not None else None
    owner_sub = _require_current_user_id(user)
    _run_session_document_reference_db_op(
        db,
        operation="lookup",
        detail="Failed to verify document reference state",
        commit=False,
        fn=lambda: require_document_can_be_linked(
            db,
            session_id,
            owner_sub=owner_sub,
            owner_user_id=actor_db_user_id,
        ),
    )
    return await find_document_reference(
        payload.identifier,
        request=request,
        user_claims=user,
    )


@router.put(
    "/sessions/{session_id}/document-reference",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationDocumentReferenceResult,
)
async def link_session_document_reference(
    session_id: UUID,
    payload: CurationDocumentReferenceRequest,
    request: Request,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationDocumentReferenceResult:
    """Resolve the identifier again on the server and save what it names."""
    _require_document_source_import()
    acting_user = await provision_user_async(principal_from_claims(user))
    actor_db_user_id = acting_user.id if acting_user is not None else None
    owner_sub = _require_current_user_id(user)
    _run_session_document_reference_db_op(
        db,
        operation="lookup",
        detail="Failed to verify document reference state",
        commit=False,
        fn=lambda: require_document_can_be_linked(
            db,
            session_id,
            owner_sub=owner_sub,
            owner_user_id=actor_db_user_id,
        ),
    )
    found = await find_document_reference(
        payload.identifier,
        request=request,
        user_claims=user,
    )
    if found.status is not CurationDocumentReferenceStatus.FOUND:
        return found
    return _run_session_document_reference_db_op(
        db,
        operation="link",
        detail="Failed to link document reference",
        commit=True,
        fn=lambda: link_document_reference(
            db,
            session_id,
            found,
            actor_claims=user,
            actor_user_id=actor_db_user_id,
        ),
    )


@router.delete(
    "/sessions/{session_id}/document-reference",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationDocumentReferenceResult,
)
async def unlink_session_document_reference(
    session_id: UUID,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationDocumentReferenceResult:
    """Remove a curator link from the session's document."""
    _require_document_source_import()
    acting_user = await provision_user_async(principal_from_claims(user))
    actor_db_user_id = acting_user.id if acting_user is not None else None
    return _run_session_document_reference_db_op(
        db,
        operation="unlink",
        detail="Failed to unlink document reference",
        commit=True,
        fn=lambda: unlink_document_reference(
            db,
            session_id,
            actor_claims=user,
            actor_user_id=actor_db_user_id,
        ),
    )


@router.get(
    "/domain-envelopes/{envelope_id}/review-rows",
    dependencies=[Depends(visible_envelope_in_path)],
    response_model=DomainEnvelopeReviewRowsResponse,
)
async def get_domain_envelope_review_rows(
    envelope_id: str,
    revision: int | None = Query(default=None, ge=1),
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> DomainEnvelopeReviewRowsResponse:
    acting_user = await provision_user_async(principal_from_claims(user))
    with _review_row_errors():
        return await run_in_threadpool(
            materialize_persisted_envelope_review_rows,
            db,
            envelope_id,
            revision=revision,
            active_group_ids=_authenticated_active_groups(user), user_id=acting_user.id,
        )


@contextmanager
def _review_row_errors():
    try:
        yield
    except DomainEnvelopeRevisionUnavailableError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=409,
            detail="Requested domain envelope revision is not available",
            log_message="Domain envelope review-row revision request rejected",
            exc=exc,
            level=logging.WARNING,
        )
    except DomainEnvelopeMaterializationError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=404,
            detail="Domain envelope review rows were not found",
            log_message="Domain envelope review-row materialization failed",
            exc=exc,
            level=logging.WARNING,
        )


@router.patch("/sessions/{session_id}", dependencies=[Depends(owned_session_in_path)], response_model=CurationSessionUpdateResponse)
async def patch_review_session(
    session_id: UUID,
    request: CurationSessionUpdateRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationSessionUpdateResponse:
    await provision_user_async(principal_from_claims(user))
    return _run_curation_mutation(
        db,
        lambda: update_session(db, session_id, request, user),
    )


@router.post("/evidence/recompute", dependencies=[Depends(owned_session_in_evidence_recompute)], response_model=CurationEvidenceRecomputeResponse)
async def post_evidence_recompute(
    request: CurationEvidenceRecomputeRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationEvidenceRecomputeResponse:
    await provision_user_async(principal_from_claims(user))
    user_id = _require_current_user_id(user)
    return _run_curation_mutation(
        db,
        lambda: recompute_evidence(
            request,
            current_user_id=user_id,
            actor_claims=user,
            db=db,
        ),
    )


@router.post("/evidence/manual", dependencies=[Depends(owned_session_in_manual_evidence)], response_model=CurationManualEvidenceCreateResponse)
async def post_manual_evidence(
    request: CurationManualEvidenceCreateRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationManualEvidenceCreateResponse:
    await provision_user_async(principal_from_claims(user))
    _require_current_user_id(user)
    return _run_curation_mutation(
        db,
        lambda: create_manual_evidence(
            request,
            actor_claims=user,
            db=db,
        ),
    )


@router.post(
    "/evidence/resolve",
    dependencies=[Depends(owned_session_in_evidence_resolve)],
    response_model=CurationEvidenceResolveResponse,
    responses={
        409: {
            "description": (
                "The file is unavailable for resolution or the selected evidence is shared. "
                "When `detail.code` is `shared_evidence`, no changes were saved. "
                "Retry with `replace_existing=false` to add evidence separately."
            ),
        },
    },
)
async def post_evidence_resolve(
    request: CurationEvidenceResolveRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationEvidenceResolveResponse:
    """Resolve a quote and add it as new evidence by default.

    With `replace_existing=true`, the oldest primary match for `field_key` takes
    precedence, followed by the oldest non-primary match. No match creates a new
    record. If another field shares the selected record through a field key,
    draft anchor ID, or field group, the request returns 409 without trying
    another match.
    """
    await provision_user_async(principal_from_claims(user))
    user_id = _require_current_user_id(user)
    return _run_curation_mutation(
        db,
        lambda: resolve_evidence(
            request,
            current_user_id=user_id,
            db=db,
        ),
    )


@router.post(
    "/documents/{document_id}/bootstrap",
    dependencies=[Depends(owned_document_in_path)],
    response_model=CurationDocumentBootstrapResponse,
)
async def post_document_bootstrap(
    document_id: str,
    request: CurationDocumentBootstrapRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationDocumentBootstrapResponse:
    await provision_user_async(principal_from_claims(user))
    user_id = _require_current_user_id(user)
    try:
        return await bootstrap_document_session(
            document_id,
            request,
            current_user_id=user_id,
            active_groups=tuple(_authenticated_active_groups(user)),
            db=db,
        )
    except ResultQuotesRemovedFile as refused:
        # Review & Curate replays the paper's newest result; it quotes a file removed since.
        raise HTTPException(status_code=409, detail={"error": refused.code}) from None


@router.get(
    "/documents/{document_id}/bootstrap-availability",
    dependencies=[Depends(owned_document_in_path)],
    response_model=CurationDocumentBootstrapAvailabilityResponse,
)
async def get_document_bootstrap_status(
    document_id: str,
    request: CurationDocumentBootstrapRequest = Depends(_bootstrap_request_from_query),
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationDocumentBootstrapAvailabilityResponse:
    await provision_user_async(principal_from_claims(user))
    user_id = _require_current_user_id(user)
    return get_document_bootstrap_availability(
        document_id,
        request,
        current_user_id=user_id,
        db=db,
    )


@router.get("/prep/preview", response_model=CurationPrepChatPreviewResponse)
async def get_chat_prep_preview(
    session_id: str = Query(..., min_length=1),
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationPrepChatPreviewResponse:
    await provision_user_async(principal_from_claims(user))
    user_id = _require_current_user_id(user)

    try:
        return build_chat_curation_prep_preview(
            session_id=session_id,
            user_id=user_id,
            db=db,
        )
    except ValueError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=400,
            detail="Invalid curation prep preview request",
            log_message="Curation prep preview request rejected",
            exc=exc,
            level=logging.WARNING,
        )


@router.post("/prep", response_model=CurationPrepChatRunResponse)
async def trigger_chat_prep(
    request: CurationPrepChatRunRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationPrepChatRunResponse:
    await provision_user_async(principal_from_claims(user))
    user_id = _require_current_user_id(user)


    try:
        return await prepare_chat_curation_sessions(
            request,
            current_user_id=user_id,
            active_groups=tuple(_authenticated_active_groups(user)),
            db=db,
        )
    except ResultQuotesRemovedFile as refused:
        # The result quotes a file removed from the paper (ALL-1460 P10b, Q2): a typed code.
        raise HTTPException(status_code=409, detail={"error": refused.code}) from None
    except ValueError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=400,
            detail="Invalid curation prep request",
            log_message="Curation prep request rejected",
            exc=exc,
            level=logging.WARNING,
        )


@router.post(
    "/sessions/{session_id}/candidates",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationManualCandidateCreateResponse,
)
async def post_manual_candidate(
    session_id: UUID,
    request: CurationManualCandidateCreateRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationManualCandidateCreateResponse:
    await provision_user_async(principal_from_claims(user))
    _require_current_user_id(user)
    return _run_curation_mutation(
        db,
        lambda: create_manual_candidate(
            db,
            session_id,
            request,
            actor_claims=user,
        ),
    )


@router.patch(
    "/sessions/{session_id}/candidates/{candidate_id}/draft",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationCandidateDraftUpdateResponse,
)
async def patch_review_candidate_draft(
    session_id: UUID,
    candidate_id: UUID,
    request: CurationCandidateDraftUpdateRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationCandidateDraftUpdateResponse:
    await provision_user_async(principal_from_claims(user))
    return _run_curation_mutation(
        db,
        lambda: update_candidate_draft(
            db,
            session_id,
            candidate_id,
            request,
            user,
        ),
    )


@router.get(
    "/sessions/{session_id}/envelopes/{envelope_id}/cv-options",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationCVOptionsResponse,
)
def review_cv_options(
    session_id: UUID, envelope_id: str, object_id: str, field_path: str, db: Session = Depends(get_db),
) -> CurationCVOptionsResponse:
    return get_cv_options(db, session_id, envelope_id, object_id, field_path)


@router.post(
    "/sessions/{session_id}/envelopes/{envelope_id}/typeahead",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationTypeaheadResponse,
)
async def review_typeahead_search(
    session_id: UUID,
    envelope_id: str,
    request: CurationTypeaheadRequest,
    db: Session = Depends(get_db),
) -> CurationTypeaheadResponse:
    return await search_typeahead(db, session_id, envelope_id, request)


@router.patch(
    "/sessions/{session_id}/envelopes/{envelope_id}/field",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationEnvelopeFieldPatchResponse,
)
async def patch_review_envelope_field(
    session_id: UUID,
    envelope_id: str,
    request: CurationEnvelopeFieldPatchRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationEnvelopeFieldPatchResponse:
    await provision_user_async(principal_from_claims(user))
    if request.envelope_id != envelope_id:
        raise HTTPException(
            status_code=400,
            detail="Path envelope_id does not match request body envelope_id",
        )
    pre_resolved_picker = None
    if is_typeahead_candidate_key(request.candidate_key):
        assert request.candidate_key is not None
        pre_resolved_picker = await resolve_typeahead_selection(
            db,
            session_id,
            envelope_id,
            object_id=request.object_id,
            field_path=request.field_path,
            expected_revision=request.expected_revision,
            candidate_key=request.candidate_key,
        )
    if pre_resolved_picker is not None:
        return await run_in_threadpool(
            _run_curation_mutation,
            db,
            lambda: patch_envelope_field(
                db,
                session_id,
                request,
                user,
                pre_resolved_picker=pre_resolved_picker,
            ),
        )
    return await run_in_threadpool(
        _run_curation_mutation,
        db,
        lambda: patch_envelope_field(db, session_id, request, user),
    )


@router.post(
    "/sessions/{session_id}/envelopes/{envelope_id}/validation-findings/{finding_id}/waive",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationValidationFindingWaiveResponse,
)
async def post_review_validation_finding_waiver(
    session_id: UUID,
    envelope_id: str,
    finding_id: str,
    request: CurationValidationFindingWaiveRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationValidationFindingWaiveResponse:
    await provision_user_async(principal_from_claims(user))
    if request.envelope_id != envelope_id:
        raise HTTPException(
            status_code=400,
            detail="Path envelope_id does not match request body envelope_id",
        )
    if request.finding_id != finding_id:
        raise HTTPException(
            status_code=400,
            detail="Path finding_id does not match request body finding_id",
        )
    return _run_curation_mutation(
        db,
        lambda: waive_validation_finding(
            db,
            session_id,
            request,
            user,
        ),
    )


@router.delete(
    "/sessions/{session_id}/candidates/{candidate_id}",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationCandidateDeleteResponse,
)
async def delete_review_candidate(
    session_id: UUID,
    candidate_id: UUID,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationCandidateDeleteResponse:
    await provision_user_async(principal_from_claims(user))
    _require_current_user_id(user)
    return _run_curation_mutation(
        db,
        lambda: delete_candidate(
            db,
            session_id,
            candidate_id,
            actor_claims=user,
        ),
    )


@router.post(
    "/candidates/{candidate_id}/decision",
    dependencies=[Depends(owned_session_in_candidate_decision)],
    response_model=CurationCandidateDecisionResponse,
)
async def post_candidate_decision(
    candidate_id: UUID,
    request: CurationCandidateDecisionRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationCandidateDecisionResponse:
    await provision_user_async(principal_from_claims(user))
    _require_current_user_id(user)
    return await run_in_threadpool(
        _run_curation_mutation,
        db,
        lambda: decide_candidate(
            db,
            candidate_id,
            request,
            user,
        ),
    )


@router.post(
    "/sessions/{session_id}/bulk-accept",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationBulkAcceptResponse,
)
async def post_bulk_accept(
    session_id: UUID,
    request: CurationBulkAcceptRequest,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationBulkAcceptResponse:
    await provision_user_async(principal_from_claims(user))
    return await run_in_threadpool(
        _run_curation_mutation, db, lambda: bulk_accept_candidates(db, session_id, request, user),
    )


def _submission_auth_context(
    http_request: Request | None,
    user: dict[str, Any],
) -> SubmissionAuthContext:
    return SubmissionAuthContext(
        bearer_token=extract_curator_token(
            http_request,
            user,
            require_verified_issuer=True,
        ),
        authorized_group_ids=tuple(_authenticated_active_groups(user)),
    )


@router.post(
    "/sessions/{session_id}/submission-preview",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationSubmissionPreviewResponse,
)
async def post_submission_preview(
    session_id: UUID,
    request: CurationSubmissionPreviewRequest,
    http_request: Request,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationSubmissionPreviewResponse:
    await provision_user_async(principal_from_claims(user))
    auth_context = _submission_auth_context(http_request, user)
    return await run_in_threadpool(
        _run_curation_mutation,
        db,
        lambda: submission_preview(
            db,
            session_id,
            request,
            actor_claims=user,
            auth_context=auth_context,
        ),
    )


@router.post(
    "/sessions/{session_id}/submit",
    dependencies=[Depends(owned_session_in_path)],
    response_model=CurationSubmissionExecuteResponse,
)
async def post_submission_execute(
    session_id: UUID,
    request: CurationSubmissionExecuteRequest,
    http_request: Request,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationSubmissionExecuteResponse:
    await provision_user_async(principal_from_claims(user))
    _require_current_user_id(user)
    auth_context = _submission_auth_context(http_request, user)
    return await run_in_threadpool(
        _run_curation_mutation,
        db,
        lambda: execute_submission(
            db,
            session_id,
            request,
            actor_claims=user,
            auth_context=auth_context,
        ),
    )


@router.post(
    "/sessions/{session_id}/submissions/{submission_id}/retry",
    dependencies=[Depends(owned_submission_in_path)],
    response_model=CurationSubmissionRetryResponse,
)
async def post_submission_retry(
    session_id: UUID,
    submission_id: UUID,
    request: CurationSubmissionRetryRequest,
    http_request: Request,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationSubmissionRetryResponse:
    await provision_user_async(principal_from_claims(user))
    _require_current_user_id(user)
    auth_context = _submission_auth_context(http_request, user)
    return await run_in_threadpool(
        _run_curation_mutation,
        db,
        lambda: retry_submission(
            db,
            session_id,
            submission_id,
            request,
            actor_claims=user,
            auth_context=auth_context,
        ),
    )


@router.get(
    "/sessions/{session_id}/submissions/{submission_id}",
    dependencies=[Depends(owned_submission_in_path)],
    response_model=CurationSubmissionHistoryResponse,
)
async def get_submission_history(
    session_id: UUID,
    submission_id: UUID,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> CurationSubmissionHistoryResponse:
    await provision_user_async(principal_from_claims(user))
    return get_submission(db, session_id, submission_id, owner_sub=_require_current_user_id(user))


__all__ = ["router"]


@router.get("/candidates/{candidate_id}/validation-history", dependencies=[Depends(owned_candidate_in_path)])
async def get_candidate_validation_history(
    candidate_id: UUID,
    after: Annotated[int, Query(ge=0)] = 0,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> dict:
    from src.lib.curation_workspace.review_history_service import history_page
    from src.lib.validation_history.store import HistoryAccessError
    await provision_user_async(principal_from_claims(user))
    try:
        return history_page(db, candidate_id, owner_id=_require_current_user_id(user), after=after)
    except HistoryAccessError as exc:
        raise HTTPException(403, "Validation history unavailable") from exc


@router.get("/candidates/{candidate_id}/validation-history/{fact_id}", dependencies=[Depends(owned_candidate_in_path)])
async def get_candidate_validation_history_detail(
    candidate_id: UUID,
    fact_id: str,
    sha256: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    offset: Annotated[int, Query(ge=0)] = 0,
    user: dict = get_auth_dependency(),
    db: Session = Depends(get_db),
) -> dict:
    from src.lib.curation_workspace.review_history_service import history_detail
    from src.lib.validation_history.store import HistoryAccessError, HistoryConflict
    await provision_user_async(principal_from_claims(user))
    try:
        return history_detail(db, candidate_id, owner_id=_require_current_user_id(user),
                              fact_id=fact_id, sha256=sha256, offset=offset)
    except HistoryAccessError as exc:
        raise HTTPException(403, "Validation history unavailable") from exc
    except (HistoryConflict, ValueError) as exc:
        raise HTTPException(409, "Historical reference is unavailable; refresh the history") from exc




def _workspace_review_error(error):
    from src.lib.domain_envelopes.persistence import StaleDomainEnvelopeRevisionError
    from src.lib.validation_history.store import HistoryAccessError, HistoryConflict
    from src.lib.validation_review.admission import (
        CURATOR_REVALIDATION_REQUIRED, CURATOR_REVALIDATION_WORDING, REVIEW_SYSTEM_ERROR_DETAIL,
        SOURCE_PROJECTION_INVALID, ReviewStopped,
    )
    if isinstance(error, HistoryAccessError):
        raise HTTPException(403, 'Workspace review unavailable') from error
    if isinstance(error, StaleDomainEnvelopeRevisionError):
        raise HTTPException(409, 'Workspace envelope changed; refresh and try again') from error
    if isinstance(error, ReviewStopped) and error.reason == SOURCE_PROJECTION_INVALID:
        # A system error, not a conflict to refresh; it was logged and reported where
        # it was raised, and its code name is not curator text.
        raise HTTPException(500, REVIEW_SYSTEM_ERROR_DETAIL) from error
    if isinstance(error, ReviewStopped) and error.reason == CURATOR_REVALIDATION_REQUIRED:
        raise HTTPException(409, CURATOR_REVALIDATION_WORDING) from error
    if isinstance(error, HistoryConflict):
        raise HTTPException(409, str(error)) from error
    if isinstance(error, ValueError):
        raise HTTPException(422, str(error)) from error
    raise error


@router.post('/sessions/{session_id}/review-operations', dependencies=[Depends(owned_session_in_path)], status_code=202)
async def post_workspace_review_operation(
    session_id: UUID, request: WorkspaceReviewRequest,
    user: dict = get_auth_dependency(), db: Session = Depends(get_db),
) -> dict:
    from src.lib.curation_workspace import review_operations
    await provision_user_async(principal_from_claims(user))
    try:
        return _run_curation_mutation(db, lambda: review_operations.submit(db,
            owner_id=_require_current_user_id(user), session_id=str(session_id),
            request_id=str(request.request_id), candidate_ids=[str(value) for value in request.candidate_ids],
            guidance=request.guidance, groups=_authenticated_active_groups(user)))
    except ValueError as error:
        _workspace_review_error(error)


@router.get('/sessions/{session_id}/review-operation', dependencies=[Depends(owned_session_in_path)])
async def get_session_review_operation(
    session_id: UUID, user: dict = get_auth_dependency(), db: Session = Depends(get_db),
) -> dict | None:
    from src.lib.curation_workspace import review_operations
    try:
        return review_operations.latest_for_session(db, str(session_id), owner_id=_require_current_user_id(user))
    except ValueError as error:
        _workspace_review_error(error)


@router.get('/candidates/{candidate_id}/review-operation', dependencies=[Depends(owned_candidate_in_path)])
async def get_candidate_review_operation(
    candidate_id: UUID, user: dict = get_auth_dependency(), db: Session = Depends(get_db),
) -> dict | None:
    from src.lib.curation_workspace import review_operations
    await provision_user_async(principal_from_claims(user))
    try:
        return review_operations.latest_for_candidate(db, str(candidate_id), owner_id=_require_current_user_id(user))
    except ValueError as error:
        _workspace_review_error(error)


@router.get('/review-operations/{operation_id}', dependencies=[Depends(owned_operation_in_path)])
async def get_workspace_review_operation(
    operation_id: UUID, user: dict = get_auth_dependency(), db: Session = Depends(get_db),
) -> dict:
    from src.lib.curation_workspace import review_operations
    await provision_user_async(principal_from_claims(user))
    try:
        return review_operations.response(review_operations.get(db, str(operation_id), owner_id=_require_current_user_id(user)))
    except ValueError as error:
        _workspace_review_error(error)


@router.post('/review-operations/{operation_id}/cancel', dependencies=[Depends(owned_operation_in_path)])
async def cancel_workspace_review_operation(operation_id: UUID, user: dict = get_auth_dependency()) -> dict:
    from src.lib.curation_workspace import review_operations
    import asyncio
    await provision_user_async(principal_from_claims(user))
    try:
        return await asyncio.to_thread(review_operations.cancel, str(operation_id), owner_id=_require_current_user_id(user))
    except ValueError as error:
        _workspace_review_error(error)


@router.post('/review-operations/{operation_id}/resume', dependencies=[Depends(owned_operation_in_path)])
async def resume_workspace_review_operation(
    operation_id: UUID, user: dict = get_auth_dependency(), db: Session = Depends(get_db),
) -> dict:
    from src.lib.curation_workspace import review_operations
    await provision_user_async(principal_from_claims(user))
    try:
        return _run_curation_mutation(db, lambda: review_operations.resume(db, str(operation_id),
            owner_id=_require_current_user_id(user), groups=_authenticated_active_groups(user)))
    except ValueError as error:
        _workspace_review_error(error)


@router.post('/candidates/{candidate_id}/validation-decisions', dependencies=[Depends(owned_candidate_in_path)])
async def post_workspace_validation_decision(
    candidate_id: UUID, request: WorkspaceReviewDecisionRequest,
    user: dict = get_auth_dependency(),
) -> dict:
    import asyncio
    from src.lib.curation_workspace.review_history_service import decide
    await provision_user_async(principal_from_claims(user))
    try:
        return await asyncio.to_thread(decide, candidate_id,
            owner_id=_require_current_user_id(user), request=request,
            groups=_authenticated_active_groups(user))
    except ValueError as error:
        _workspace_review_error(error)


@router.get('/sessions/{session_id}/review-operations', dependencies=[Depends(owned_session_in_path)])
async def get_active_workspace_review_operations(
    session_id: UUID, user: dict = get_auth_dependency(), db: Session = Depends(get_db),
) -> list[dict]:
    from src.lib.curation_workspace import review_operations
    try:
        return review_operations.active_for_session(db, str(session_id), owner_id=_require_current_user_id(user))
    except ValueError as error:
        _workspace_review_error(error)


@router.post('/envelopes/{envelope_id}/retire-record', dependencies=[Depends(visible_envelope_in_path)])
async def retire_workspace_record(envelope_id: str, request: WorkspaceRecordRetireRequest,
                                  user: dict = get_auth_dependency()) -> dict:
    import asyncio
    from src.lib.curation_workspace.record_retirement_service import retire
    from src.lib.domain_envelopes.persistence import StaleDomainEnvelopeRevisionError
    await provision_user_async(principal_from_claims(user))
    try:
        return await asyncio.to_thread(retire, envelope_id, owner_id=_require_current_user_id(user),
            request=request, groups=_authenticated_active_groups(user))
    except (ValueError, StaleDomainEnvelopeRevisionError) as error:
        _workspace_review_error(error)


@router.post('/envelopes/{envelope_id}/restore-record', dependencies=[Depends(visible_envelope_in_path)])
async def restore_workspace_record(envelope_id: str, request: WorkspaceRecordRestoreRequest,
                                   user: dict = get_auth_dependency()) -> dict:
    import asyncio
    from src.lib.curation_workspace.record_retirement_service import restore
    from src.lib.domain_envelopes.persistence import StaleDomainEnvelopeRevisionError
    await provision_user_async(principal_from_claims(user))
    try:
        return await asyncio.to_thread(restore, envelope_id, owner_id=_require_current_user_id(user),
            request=request, groups=_authenticated_active_groups(user))
    except (ValueError, StaleDomainEnvelopeRevisionError) as error:
        _workspace_review_error(error)


@router.get('/envelopes/{envelope_id}/record-history/{fact_id}', dependencies=[Depends(visible_envelope_in_path)])
async def read_workspace_record_history(envelope_id: str, fact_id: str, sha256: str, offset: int = 0,
        user: dict = get_auth_dependency(), db: Session = Depends(get_db)) -> dict:
    from src.lib.curation_workspace.record_retirement_service import detail
    try:
        return detail(db, envelope_id, owner_id=_require_current_user_id(user),
                      fact_id=fact_id, sha256=sha256, offset=offset)
    except ValueError as error:
        _workspace_review_error(error)
