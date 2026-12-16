"""Prepared-session reuse and persistence service."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.orm import Session, selectinload

from src.lib.curation_workspace.models import (
    CurationActionLogEntry as SessionActionLogModel,
    CurationCandidate as CandidateModel,
    CurationReviewSession as ReviewSessionModel,
    DomainEnvelopeModel,
)
from src.lib.curation_workspace.session_common import _normalize_uuid
from src.lib.curation_workspace.session_loading import PREPARED_SESSION_LOAD_OPTIONS
from src.lib.curation_workspace.session_ownership import owned_by
from src.lib.curation_workspace.session_persistence import (
    _apply_progress_counts,
    _delete_candidate_children,
    _delete_session_validation_snapshots,
    _persist_prepared_candidates,
    _persist_session_validation_snapshot,
)
from src.lib.curation_workspace.session_types import (
    PreparedSessionUpsertRequest,
    PreparedSessionUpsertResult,
    ReusablePreparedSessionContext,
)
from src.schemas.curation_workspace import (
    CurationActionType,
    CurationActorType,
    CurationSessionStatus,
)

def find_reusable_prepared_session(
    db: Session,
    *,
    document_id: str,
    adapter_key: str,
    flow_run_id: str | None,
    prep_extraction_result_id: str | UUID,
    owner_id: str,
    exclude_session_ids: Sequence[str | UUID] = (),
    expected_source_extraction_result_ids: Sequence[str] | None = None,
    preferred_envelope_ids: Sequence[str] = (),
) -> ReusablePreparedSessionContext | None:
    """Return the caller's newest untouched NEW session that can be refreshed in place."""

    excluded_uuids = {
        _normalize_uuid(session_id, field_name="exclude_session_id")
        for session_id in exclude_session_ids
    }
    target_extraction_result_id = _normalize_uuid(
        prep_extraction_result_id,
        field_name="prep_extraction_result_id",
    )
    statement = (
        select(ReviewSessionModel)
        .where(ReviewSessionModel.document_id == _normalize_uuid(document_id, field_name="document_id"))
        .where(ReviewSessionModel.adapter_key == adapter_key)
        .where(ReviewSessionModel.status == CurationSessionStatus.NEW)
        .where(owned_by(owner_id))
        .options(*PREPARED_SESSION_LOAD_OPTIONS)
        .order_by(
            ReviewSessionModel.prepared_at.desc(),
            ReviewSessionModel.created_at.desc(),
            ReviewSessionModel.id.desc(),
        )
    )

    if flow_run_id is None:
        statement = statement.where(ReviewSessionModel.flow_run_id.is_(None))
    else:
        statement = statement.where(ReviewSessionModel.flow_run_id == flow_run_id)

    eligible_sessions: list[ReviewSessionModel] = []
    for session_row in db.scalars(statement).all():
        if session_row.id in excluded_uuids:
            continue
        if session_row.reviewed_candidates > 0 or session_row.submissions:
            continue
        if any(
            action_log_entry.candidate_id is not None or action_log_entry.draft_id is not None
            for action_log_entry in session_row.action_log_entries
        ):
            continue
        candidate_extraction_result_ids = {
            candidate.extraction_result_id
            for candidate in session_row.candidates
        }
        # Flow handoff reruns write a fresh prep extraction row, then refresh the
        # same untouched session keyed by document + adapter + flow_run_id.
        if flow_run_id is None and candidate_extraction_result_ids != {
            target_extraction_result_id
        }:
            continue
        eligible_sessions.append(session_row)

    if not eligible_sessions:
        return None

    expected_sources = (
        {str(source_id) for source_id in expected_source_extraction_result_ids if str(source_id).strip()}
        if expected_source_extraction_result_ids is not None
        else None
    )
    if expected_sources:
        all_envelope_ids = sorted(
            {
                candidate.envelope_id
                for session_row in eligible_sessions
                for candidate in session_row.candidates
                if candidate.envelope_id is not None
            }
        )
        source_by_envelope: dict[str, str] = {}
        if all_envelope_ids:
            for env_id, source_extraction_result_id in db.execute(
                select(
                    DomainEnvelopeModel.envelope_id,
                    DomainEnvelopeModel.source_extraction_result_id,
                ).where(DomainEnvelopeModel.envelope_id.in_(all_envelope_ids))
            ).all():
                if source_extraction_result_id is not None:
                    source_by_envelope[str(env_id)] = str(source_extraction_result_id)

        for session_row in eligible_sessions:
            session_sources = {
                source_by_envelope[candidate.envelope_id]
                for candidate in session_row.candidates
                if candidate.envelope_id is not None and candidate.envelope_id in source_by_envelope
            }
            if session_sources == expected_sources:
                return ReusablePreparedSessionContext(
                    session_id=str(session_row.id),
                    notes=session_row.notes,
                    tags=list(session_row.tags or []),
                )
        return None

    preferred_envelopes = {str(env_id) for env_id in preferred_envelope_ids if str(env_id).strip()}
    if preferred_envelopes and len(eligible_sessions) > 1:
        for session_row in eligible_sessions:
            session_envelopes = {
                candidate.envelope_id
                for candidate in session_row.candidates
                if candidate.envelope_id is not None
            }
            if session_envelopes & preferred_envelopes:
                return ReusablePreparedSessionContext(
                    session_id=str(session_row.id),
                    notes=session_row.notes,
                    tags=list(session_row.tags or []),
                )

    session_row = eligible_sessions[0]
    return ReusablePreparedSessionContext(
        session_id=str(session_row.id),
        notes=session_row.notes,
        tags=list(session_row.tags or []),
    )

def upsert_prepared_session(
    db: Session,
    request: PreparedSessionUpsertRequest,
    *,
    manage_transaction: bool = True,
) -> PreparedSessionUpsertResult:
    """Create or refresh an unreviewed session with deterministic pipeline output."""

    try:
        session_row, created = _load_or_initialize_prepared_session(db, request)
        _apply_prepared_session_metadata(session_row, request)

        preserved_hidden_by_object: dict[tuple[str, str], dict[str, Any]] = {}
        retained_retired_candidate_ids: set[UUID] = set()
        if not created and request.replace_existing_candidates:
            incoming_object_keys = {
                (candidate_input.envelope_id, candidate_input.object_id)
                for candidate_input in request.candidates
                if candidate_input.envelope_id is not None and candidate_input.object_id is not None
            }
            for existing_candidate in session_row.candidates:
                meta = existing_candidate.candidate_metadata or {}
                if (
                    existing_candidate.envelope_id is not None
                    and existing_candidate.object_id is not None
                    and (
                        meta.get("layout_hidden", False)
                        or meta.get("layout_supporting_managed", False)
                    )
                ):
                    preserved_entry: dict[str, Any] = {}
                    if meta.get("layout_hidden", False):
                        preserved_entry["layout_hidden"] = True
                    for layout_key in (
                        "layout_hidden_reason",
                        "layout_hidden_by",
                        "layout_supporting_managed",
                        "layout_supporting_display_name",
                        "layout_supporting_validation_summary",
                    ):
                        if layout_key in meta:
                            preserved_entry[layout_key] = copy.deepcopy(meta[layout_key])
                    preserved_hidden_by_object[
                        (existing_candidate.envelope_id, existing_candidate.object_id)
                    ] = preserved_entry
                if (
                    meta.get("record_retired", False)
                    and existing_candidate.envelope_id is not None
                    and existing_candidate.object_id is not None
                    and (existing_candidate.envelope_id, existing_candidate.object_id)
                    not in incoming_object_keys
                ):
                    retained_retired_candidate_ids.add(existing_candidate.id)
            _clear_prepared_session_children(
                db,
                session_row,
                retain_candidate_ids=retained_retired_candidate_ids,
            )

        candidate_ids = _persist_prepared_candidates(
            db,
            session_row,
            request.candidates,
            prepared_at=request.prepared_at,
        )

        if preserved_hidden_by_object or retained_retired_candidate_ids:
            from src.lib.curation_workspace.workspace_layout import (
                recompute_session_visibility_and_validation_snapshot,
            )

            db.flush()
            recreated_candidates = list(
                db.scalars(
                    select(CandidateModel)
                    .where(CandidateModel.session_id == session_row.id)
                    .options(selectinload(CandidateModel.validation_snapshots))
                    .order_by(CandidateModel.order)
                    .execution_options(populate_existing=True)
                ).all()
            )
            for candidate in recreated_candidates:
                if candidate.envelope_id is None or candidate.object_id is None:
                    continue
                preserved = preserved_hidden_by_object.get(
                    (candidate.envelope_id, candidate.object_id)
                )
                if preserved is not None:
                    candidate.candidate_metadata = {
                        **dict(candidate.candidate_metadata or {}),
                        **copy.deepcopy(preserved),
                    }
                    db.add(candidate)

            recompute_session_visibility_and_validation_snapshot(
                db,
                session_row,
                recreated_candidates,
                validated_at=(
                    request.session_validation_snapshot.completed_at
                    or request.session_validation_snapshot.requested_at
                    if request.session_validation_snapshot is not None
                    else request.prepared_at
                ),
            )
            validation_log_row = (
                SessionActionLogModel(
                    session_id=session_row.id,
                    action_type=CurationActionType.VALIDATION_COMPLETED,
                    actor_type=CurationActorType.SYSTEM,
                    occurred_at=(
                        request.session_validation_snapshot.completed_at
                        or request.session_validation_snapshot.requested_at
                        or session_row.prepared_at
                    ),
                    message="Deterministic post-agent validation completed",
                    action_metadata={
                        "validation_state": request.session_validation_snapshot.state.value,
                        "validation_scope": request.session_validation_snapshot.scope.value,
                    },
                )
                if request.session_validation_snapshot is not None
                else None
            )
        else:
            session_row.hidden_candidates = 0
            session_row.current_candidate_id = (
                _normalize_uuid(candidate_ids[0], field_name="candidate_id")
                if candidate_ids
                else None
            )
            _apply_progress_counts(session_row, request.candidates)

            validation_log_row = _persist_session_validation_snapshot(
                db,
                session_row,
                request.session_validation_snapshot,
            )

        if created:
            created_actor = dict(request.session_created_actor) or None
            db.add(
                SessionActionLogModel(
                    session_id=session_row.id,
                    action_type=CurationActionType.SESSION_CREATED,
                    actor_type=request.session_created_actor_type,
                    actor=created_actor,
                    occurred_at=request.prepared_at,
                    new_session_status=session_row.status,
                    message=request.session_created_message,
                )
            )

        if not created:
            session_row.session_version += 1

        db.add(session_row)
        if validation_log_row is not None:
            db.add(validation_log_row)
        if manage_transaction:
            db.commit()
        else:
            db.flush()

        row_state = sa_inspect(session_row, raiseerr=False)
        if row_state is not None and row_state.session is db and hasattr(db, "expire"):
            db.expire(session_row, ["candidates", "validation_snapshots"])

        return PreparedSessionUpsertResult(
            session_id=str(session_row.id),
            created=created,
            candidate_ids=candidate_ids,
        )
    except Exception:
        if manage_transaction:
            db.rollback()
        raise


def _load_or_initialize_prepared_session(
    db: Session,
    request: PreparedSessionUpsertRequest,
) -> tuple[ReviewSessionModel, bool]:
    if request.review_session_id is None:
        session_row = ReviewSessionModel(
            document_id=_normalize_uuid(request.document_id, field_name="document_id"),
            adapter_key=request.adapter_key,
            prepared_at=request.prepared_at,
            created_at=request.prepared_at,
            updated_at=request.prepared_at,
        )
        db.add(session_row)
        db.flush()
        return session_row, True

    session_id = _normalize_uuid(request.review_session_id, field_name="review_session_id")
    session_row = db.scalars(
        select(ReviewSessionModel)
        .where(ReviewSessionModel.id == session_id)
        .options(*PREPARED_SESSION_LOAD_OPTIONS)
        .execution_options(populate_existing=True)
    ).first()

    if session_row is None:
        raise LookupError(f"Curation review session {session_id} not found")

    if session_row.reviewed_candidates > 0 or session_row.submissions:
        raise ValueError(
            "Prepared-session updates require an unreviewed session without submissions"
        )

    if any(
        action_log_entry.candidate_id is not None or action_log_entry.draft_id is not None
        for action_log_entry in session_row.action_log_entries
    ):
        raise ValueError(
            "Prepared-session updates cannot replace candidate data after candidate-level activity"
        )

    return session_row, False


def _apply_prepared_session_metadata(
    session_row: ReviewSessionModel,
    request: PreparedSessionUpsertRequest,
) -> None:
    session_row.status = request.status
    session_row.adapter_key = request.adapter_key
    session_row.profile_key = None
    session_row.document_id = _normalize_uuid(request.document_id, field_name="document_id")
    session_row.flow_run_id = request.flow_run_id
    session_row.created_by_id = request.created_by_id
    session_row.notes = request.notes
    session_row.tags = list(request.tags)
    session_row.warnings = list(request.warnings)
    session_row.prepared_at = request.prepared_at
    session_row.last_worked_at = None
    session_row.paused_at = None
    session_row.rejection_reason = None
    session_row.updated_at = request.prepared_at
    if request.status != CurationSessionStatus.SUBMITTED:
        session_row.submitted_at = None


def _clear_prepared_session_children(
    db: Session,
    session_row: ReviewSessionModel,
    *,
    retain_candidate_ids: set[UUID] | frozenset[UUID] = frozenset(),
) -> None:
    candidate_ids = [
        candidate.id
        for candidate in session_row.candidates
        if candidate.id not in retain_candidate_ids
    ]

    _delete_session_validation_snapshots(db, session_id=session_row.id)

    if candidate_ids:
        _delete_candidate_children(
            db,
            session_id=session_row.id,
            candidate_ids=candidate_ids,
        )

    session_row.candidates = [
        candidate
        for candidate in session_row.candidates
        if candidate.id in retain_candidate_ids
    ]
    session_row.validation_snapshots = []
    session_row.current_candidate_id = None

__all__ = [
    "find_reusable_prepared_session",
    "upsert_prepared_session",
]
