"""Write/mutation behavior for curation workspace sessions and candidates."""

from __future__ import annotations

import copy
import json
from hashlib import sha256
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session
from src.schemas.agent_execution_revision import AgentExecutionReceipt
from src.lib.curation_workspace.execution_contracts import resolve_manual_candidate_receipt, profiled_draft_payload, resolve_receipt_profile

from src.lib.domain_envelopes.patches import (
    EnvelopeFieldPatch,
    EnvelopeFieldPatchOperation,
    EnvelopeFieldPatchStatus,
    apply_curator_field_patch,
    set_payload_value,
    is_generic_attribute_path,
    resolvable_identity_field,
    resolvable_identity_keys,
)
from src.lib.domain_envelopes.persistence import (
    DomainEnvelopeCheckpointRequest,
    DomainEnvelopePersistenceError,
    lock_projection_artifact,
    write_domain_envelope_checkpoint,
)
from src.lib.domain_packs.materialization import validation_finding_projection_id
from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
from src.lib.curation_workspace.evidence_files import require_paper_file
from src.lib.curation_workspace.models import (
    CurationActionLogEntry as SessionActionLogModel,
    CurationCandidate,
    CurationDraft as DraftModel,
    DomainEnvelopeModel,
    CurationReviewSession as ReviewSessionModel,
)
from src.lib.curation_workspace.session_common import (
    _actor_claims_payload,
    _draft_values_equal,
    _metadata_allows_curator_override,
    _normalize_uuid,
    _normalized_optional_string,
    _normalized_required_string,
    active_groups_from_actor_claims,
    actor_user_id,
)
from src.lib.curation_workspace.session_persistence import (
    _apply_candidate_progress_counts,
    _delete_candidate_children,
    _delete_session_validation_snapshots,
    _draft_field_payload,
    _persist_candidate_evidence_records,
)
from src.lib.curation_workspace.session_ownership import owned_session_ids
from src.lib.curation_workspace.workspace_layout import (
    is_layout_hidden,
    is_visible_candidate,
    require_visible_candidate_for_curator_write,
)
from src.lib.curation_workspace.session_queries import (
    _load_sessions_by_ids,
    _session_context_maps,
    get_candidate_detail,
    get_session_detail,
    load_envelope_candidates_for_patch,
    load_domain_envelope_row_for_patch,
)
from src.lib.curation_workspace.session_serializers import (
    _action_log_entry,
    _candidate_payload,
    _entity_tag_payload,
    _draft_payload,
    _session_detail,
    build_action_log_entry,
    build_envelope_field_patch_response,
)
from src.lib.curation_workspace.session_types import (
    PreparedDraftFieldInput,
    PreparedEvidenceRecordInput,
)
from src.lib.curation_workspace.session_validation_service import (
    _apply_candidate_validation,
    _load_candidate_for_write,
    _lock_unlinked_manual_candidate,
    _validator_runtime_context_for_candidate,
)
from src.lib.domain_packs.registry import LoadedDomainPack
from src.lib.domain_packs.resolvable_values import is_curator_override
from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
from src.lib.curation_workspace.cv_lookup_service import (
    reject_manual_picker_edit, require_picker, resolve_selection,
)
from src.lib.curation_workspace.typeahead_service import is_typeahead_candidate_key
from src.schemas.curation_workspace import (
    CurationBulkAcceptRequest,
    CurationBulkAcceptResponse,
    CurationActionType,
    CurationActorType,
    CurationCandidateAction,
    CurationCandidateDeleteResponse,
    CurationCandidateDecisionRequest,
    CurationCandidateDecisionResponse,
    CurationCandidateDraftUpdateRequest,
    CurationCandidateDraftUpdateResponse,
    CurationCandidateSource,
    CurationCandidateStatus,
    CurationDraftField as CurationDraftFieldSchema,
    CurationEnvelopeFieldPatchRequest,
    CurationEnvelopeFieldPatchResponse,
    CurationEvidenceRecord as CurationEvidenceRecordPayload,
    CurationEvidenceSource,
    CurationManualCandidateCreateRequest,
    CurationManualCandidateCreateResponse,
    CurationReviewSession,
    CurationSessionStatus,
    CurationSessionUpdateRequest,
    CurationSessionUpdateResponse,
    CurationValidationFindingWaiveRequest,
    CurationValidationFindingWaiveResponse,
    CurationValidationSnapshot as CurationValidationSnapshotSchema,
)
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    DomainEnvelope,
    FieldRef,
    HistoryActorType,
    HistoryEvent,
    HistoryEventKind,
    ObjectRef,
    ValidationFinding,
    ValidationFindingStatus,
    parse_field_path,
)


_MISSING = object()


class RejectedEnvelopeFieldPatchError(HTTPException):
    """HTTP rejection whose audit checkpoint must be committed by the endpoint."""


def update_session(
    db: Session,
    session_id: str | UUID,
    request: CurationSessionUpdateRequest,
    actor_claims: dict[str, Any],
) -> CurationSessionUpdateResponse:
    """Apply a session mutation and flush without committing ``db``."""
    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
    request_session_id = _normalize_uuid(request.session_id, field_name="session_id")
    if normalized_session_id != request_session_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path session_id does not match request body session_id",
        )

    sessions = _load_sessions_by_ids(
        db, [normalized_session_id], detailed=True, owner_sub=actor_user_id(actor_claims)
    )
    if not sessions:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Curation review session {normalized_session_id} not found",
        )
    session = sessions[0]

    latest_candidate_intent = (
        request.intent_owner is not None
        and request.intent_generation is not None
        and "current_candidate_id" in request.model_fields_set
    )
    intent_generation = request.intent_generation
    if latest_candidate_intent:
        assert intent_generation is not None
    if request.expected_session_version is not None:
        db.refresh(session, with_for_update=True)
        if session.session_version != request.expected_session_version:
            newer_intent = (
                latest_candidate_intent
                and intent_generation > (session.current_candidate_intent_generation or 0)
            )
            intent_only_request = request.model_fields_set <= {
                "session_id",
                "expected_session_version",
                "intent_owner",
                "intent_generation",
                "current_candidate_id",
            }
            if not (newer_intent and intent_only_request):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "Session version mismatch: expected "
                        f"{request.expected_session_version}, found {session.session_version}"
                    ),
                )

    if (
        latest_candidate_intent
        and session.current_candidate_intent_generation is not None
        and intent_generation <= session.current_candidate_intent_generation
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Current candidate selection was superseded by a newer intent",
        )

    now = datetime.now(timezone.utc)
    action_log_row: SessionActionLogModel | None = None
    changed = False

    if "current_candidate_id" in request.model_fields_set:
        if request.current_candidate_id is None:
            if session.current_candidate_id is not None:
                session.current_candidate_id = None
                changed = True
        else:
            candidate_id = _normalize_uuid(request.current_candidate_id, field_name="current_candidate_id")
            target_candidate = next(
                (candidate for candidate in session.candidates if candidate.id == candidate_id),
                None,
            )
            if target_candidate is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="current_candidate_id does not belong to this session",
                )
            require_visible_candidate_for_curator_write(target_candidate)
            if session.current_candidate_id != candidate_id:
                session.current_candidate_id = candidate_id
                session.last_worked_at = now
                changed = True
            elif latest_candidate_intent:
                # A latest-intent selection is also a fencing write when it
                # reselects the persisted candidate while an older PATCH is in flight.
                session.last_worked_at = now
                changed = True
        if latest_candidate_intent:
            session.current_candidate_intent_owner = request.intent_owner
            session.current_candidate_intent_generation = intent_generation
            changed = True

    if "notes" in request.model_fields_set and request.notes != session.notes:
        session.notes = request.notes
        changed = True

    if "status" in request.model_fields_set and request.status != session.status:
        previous_status = session.status
        session.status = request.status
        if request.status == CurationSessionStatus.IN_PROGRESS:
            session.last_worked_at = now
        elif request.status == CurationSessionStatus.PAUSED:
            session.paused_at = now
        elif request.status == CurationSessionStatus.SUBMITTED:
            session.submitted_at = now
        changed = True
        action_log_row = SessionActionLogModel(
            session_id=session.id,
            action_type=CurationActionType.SESSION_STATUS_UPDATED,
            actor_type=CurationActorType.USER,
            actor=_actor_claims_payload(actor_claims),
            occurred_at=now,
            previous_session_status=previous_status,
            new_session_status=request.status,
            message=f"Session status updated from {previous_status.value} to {request.status.value}",
        )

    if changed:
        session.session_version += 1
        db.add(session)
        if action_log_row is not None:
            db.add(action_log_row)
        db.flush()

    updated_sessions = _load_sessions_by_ids(
        db, [normalized_session_id], detailed=True, owner_sub=actor_user_id(actor_claims)
    )
    updated_session = updated_sessions[0]
    document_map, user_map = _session_context_maps(db, [updated_session])
    return CurationSessionUpdateResponse(
        session=_session_detail(db, updated_session, document_map, user_map),
        action_log_entry=_action_log_entry(action_log_row),
    )


def _dedupe_non_empty_strings(values: Sequence[str], *, field_name: str) -> list[str]:
    normalized_values: list[str] = []
    seen: set[str] = set()

    for value in values:
        normalized = _normalized_optional_string(value, field_name=field_name)
        if normalized is None or normalized in seen:
            continue
        normalized_values.append(normalized)
        seen.add(normalized)

    return normalized_values


def _manual_candidate_field_inputs(
    fields: Sequence[CurationDraftFieldSchema],
) -> list[PreparedDraftFieldInput]:
    return [
        PreparedDraftFieldInput(
            field_key=_normalized_required_string(field.field_key, field_name="draft.fields.field_key"),
            label=_normalized_required_string(field.label, field_name="draft.fields.label"),
            value=field.value,
            seed_value=field.value,
            field_type=_normalized_optional_string(field.field_type, field_name="draft.fields.field_type"),
            group_key=_normalized_optional_string(field.group_key, field_name="draft.fields.group_key"),
            group_label=_normalized_optional_string(
                field.group_label,
                field_name="draft.fields.group_label",
            ),
            order=field.order,
            required=field.required,
            read_only=field.read_only,
            dirty=False,
            stale_validation=False,
            metadata=dict(field.metadata),
        )
        for field in fields
    ]


def _manual_candidate_evidence_inputs(
    db: Session,
    session_row: ReviewSessionModel,
    evidence_records: Sequence[CurationEvidenceRecordPayload],
) -> list[PreparedEvidenceRecordInput]:
    prepared_records: list[PreparedEvidenceRecordInput] = []

    for evidence_record in evidence_records:
        file_row = require_paper_file(
            db,
            document_id=session_row.document_id,
            file_id=evidence_record.file_id,
        )
        field_keys = _dedupe_non_empty_strings(
            evidence_record.field_keys,
            field_name="evidence_anchors.field_keys",
        )
        field_group_keys = _dedupe_non_empty_strings(
            evidence_record.field_group_keys,
            field_name="evidence_anchors.field_group_keys",
        )

        if not field_keys and not field_group_keys:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Manual candidate evidence must include at least one field_key "
                    "or field_group_key"
                ),
            )

        prepared_records.append(
            PreparedEvidenceRecordInput(
                source=evidence_record.source,
                source_file_id=file_row.id,
                field_keys=field_keys,
                field_group_keys=field_group_keys,
                is_primary=evidence_record.is_primary,
                anchor=evidence_record.anchor.model_dump(mode="json"),
                warnings=list(evidence_record.warnings or []),
            )
        )

    return prepared_records


def _manual_candidate_normalized_payload(
    fields: Sequence[PreparedDraftFieldInput],
) -> dict[str, Any]:
    return {
        field.field_key: field.value
        for field in sorted(fields, key=lambda item: (item.order, item.field_key))
    }


def create_manual_candidate(
    db: Session,
    session_id: str | UUID,
    request: CurationManualCandidateCreateRequest,
    *,
    actor_claims: dict[str, Any],
) -> CurationManualCandidateCreateResponse:
    """Create a candidate and flush without committing the caller's session."""
    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
    request_session_id = _normalize_uuid(request.session_id, field_name="session_id")
    if normalized_session_id != request_session_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path session_id does not match request body session_id",
        )

    if request.source != CurationCandidateSource.MANUAL:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Manual candidate creation only supports source=manual",
        )

    adapter_key = _normalized_required_string(request.adapter_key, field_name="adapter_key")
    display_label = _normalized_optional_string(request.display_label, field_name="display_label")
    draft_adapter_key = _normalized_required_string(
        request.draft.adapter_key,
        field_name="draft.adapter_key",
    )

    if draft_adapter_key != adapter_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="draft.adapter_key must match adapter_key",
        )

    sessions = _load_sessions_by_ids(
        db, [normalized_session_id], detailed=True, owner_sub=actor_user_id(actor_claims)
    )
    if not sessions:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Curation review session {normalized_session_id} not found",
        )
    session_row = sessions[0]

    if session_row.adapter_key != adapter_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="adapter_key must match the session adapter",
        )

    receipt = resolve_manual_candidate_receipt(session_row, request.agent_revision_id)
    field_inputs = _manual_candidate_field_inputs(request.draft.fields)
    normalized_payload = _manual_candidate_normalized_payload(field_inputs)
    if receipt is not None:
        profiled_payload = profiled_draft_payload(db, receipt, field_inputs)
        if profiled_payload is not None:
            normalized_payload = profiled_payload
    evidence_inputs = _manual_candidate_evidence_inputs(db, session_row, request.evidence_anchors)
    available_field_keys = {
        field_input.field_key
        for field_input in field_inputs
    }
    missing_evidence_field_keys = sorted(
        {
            field_key
            for evidence_input in evidence_inputs
            for field_key in evidence_input.field_keys
            if field_key not in available_field_keys
        }
    )
    if missing_evidence_field_keys:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Manual candidate evidence references unknown field(s): "
                f"{', '.join(missing_evidence_field_keys)}"
            ),
        )

    now = datetime.now(timezone.utc)
    next_order = max((candidate.order for candidate in session_row.candidates), default=-1) + 1
    resolved_display_label = (
        display_label
        or _normalized_optional_string(request.draft.title, field_name="draft.title")
        or f"Manual candidate {next_order + 1}"
    )

    candidate_row = CurationCandidate(
        session_id=session_row.id,
        source=CurationCandidateSource.MANUAL,
        status=CurationCandidateStatus.PENDING,
        order=next_order,
        adapter_key=adapter_key,
        display_label=resolved_display_label,
        secondary_label=None,
        conversation_summary=None,
        extraction_result_id=None,
        agent_revision_id=receipt.agent_revision_id if receipt else None,
        execution_receipt=receipt.model_dump(mode="json") if receipt else None,
        normalized_payload=normalized_payload,
        candidate_metadata={},
        created_at=now,
        updated_at=now,
    )
    db.add(candidate_row)
    db.flush()

    evidence_anchor_ids_by_field = _persist_candidate_evidence_records(
        db,
        candidate_row,
        evidence_inputs,
        created_at=now,
    )

    draft_row = DraftModel(
        candidate_id=candidate_row.id,
        adapter_key=adapter_key,
        version=1,
        title=resolved_display_label,
        summary=_normalized_optional_string(request.draft.summary, field_name="draft.summary"),
        fields=[
            _draft_field_payload(
                field_input,
                evidence_anchor_ids_by_field=evidence_anchor_ids_by_field,
                field_results={},
            )
            for field_input in field_inputs
        ],
        notes=_normalized_optional_string(request.draft.notes, field_name="draft.notes"),
        created_at=now,
        updated_at=now,
        last_saved_at=now,
        draft_metadata=dict(request.draft.metadata),
    )
    db.add(draft_row)
    db.flush()

    session_row.total_candidates += 1
    session_row.pending_candidates += 1
    session_row.manual_candidates += 1
    session_row.current_candidate_id = candidate_row.id
    session_row.session_version += 1
    session_row.updated_at = now
    session_row.last_worked_at = now
    db.add(session_row)

    evidence_anchor_ids = [
        anchor_id
        for anchor_ids in evidence_anchor_ids_by_field.values()
        for anchor_id in anchor_ids
    ]
    action_log_row = SessionActionLogModel(
        session_id=session_row.id,
        candidate_id=candidate_row.id,
        draft_id=draft_row.id,
        action_type=CurationActionType.CANDIDATE_CREATED,
        actor_type=CurationActorType.USER,
        actor=_actor_claims_payload(actor_claims),
        occurred_at=now,
        new_candidate_status=CurationCandidateStatus.PENDING,
        changed_field_keys=[field_input.field_key for field_input in field_inputs],
        evidence_anchor_ids=evidence_anchor_ids,
        message="Manual candidate created",
        action_metadata={
            "adapter_key": adapter_key,
            "source": CurationCandidateSource.MANUAL.value,
            "display_label": resolved_display_label,
            "evidence_count": len(request.evidence_anchors),
        },
    )
    db.add(action_log_row)
    db.flush()

    response = CurationManualCandidateCreateResponse(
        candidate=get_candidate_detail(
            db,
            candidate_row.id,
            session_id=session_row.id,
        ),
        session=get_session_detail(db, session_row.id, owner_sub=actor_user_id(actor_claims)),
        action_log_entry=build_action_log_entry(action_log_row),
    )
    db.flush()
    return response

def update_candidate_draft(
    db: Session,
    session_id: str | UUID,
    candidate_id: str | UUID,
    request: CurationCandidateDraftUpdateRequest,
    actor_claims: dict[str, Any],
) -> CurationCandidateDraftUpdateResponse:
    """Update a draft and flush without committing the caller's session."""
    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
    normalized_candidate_id = _normalize_uuid(candidate_id, field_name="candidate_id")
    request_session_id = _normalize_uuid(request.session_id, field_name="session_id")
    request_candidate_id = _normalize_uuid(request.candidate_id, field_name="candidate_id")
    if normalized_session_id != request_session_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path session_id does not match request body session_id",
        )
    if normalized_candidate_id != request_candidate_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path candidate_id does not match request body candidate_id",
        )

    candidate = _load_candidate_for_write(
        db,
        session_id=normalized_session_id,
        candidate_id=normalized_candidate_id,
        owner_sub=actor_user_id(actor_claims),
    )
    require_visible_candidate_for_curator_write(candidate)
    draft_row = candidate.draft
    if candidate.source == CurationCandidateSource.MANUAL and candidate.envelope_id is None:
        # First validation may link a source after this request loaded the draft.
        # Serialize that decision before taking the non-envelope save path. If
        # linkage won, return a conflict rather than saving only the stale draft.
        _lock_unlinked_manual_candidate(db, candidate.id)
        with db.no_autoflush:
            current = db.execute(select(DraftModel.version, DraftModel.fields).where(
                DraftModel.id == draft_row.id,
            ).with_for_update()).one()
        if current.version != draft_row.version or current.fields != draft_row.fields:
            raise HTTPException(status_code=409, detail="Curator draft changed; reload and retry")
    request_draft_id = _normalize_uuid(request.draft_id, field_name="draft_id")
    if draft_row.id != request_draft_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Request draft_id does not match the candidate draft",
        )
    if request.expected_version is not None and draft_row.version != request.expected_version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Draft version mismatch: expected {request.expected_version}, "
                f"found {draft_row.version}"
            ),
        )

    draft_fields = [
        CurationDraftFieldSchema.model_validate(field_payload)
        for field_payload in (draft_row.fields or [])
    ]
    field_index = {
        field.field_key: index
        for index, field in enumerate(draft_fields)
    }
    changed_field_keys: list[str] = []

    for field_change in request.field_changes:
        if field_change.confirm_unresolved and not _domain_envelope_candidate(candidate):
            raise HTTPException(status_code=400, detail="Confirmation requires an envelope-backed unresolved field")
        field_position = field_index.get(field_change.field_key)
        if field_position is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unknown draft field {field_change.field_key}",
            )

        current_field = draft_fields[field_position]
        next_value = (
            current_field.seed_value
            if field_change.revert_to_seed
            else field_change.value
        )
        if (
            _draft_field_protected(current_field)
            and not _draft_values_equal(next_value, current_field.value)
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=_protected_draft_field_detail(current_field),
            )
        next_dirty = not _draft_values_equal(next_value, current_field.seed_value)
        next_field = current_field.model_copy(
            update={
                "value": next_value,
                "dirty": next_dirty,
                "stale_validation": next_dirty,
            }
        )

        if current_field != next_field or field_change.confirm_unresolved:
            draft_fields[field_position] = next_field
            changed_field_keys.append(current_field.field_key)

    manual_profile_payload = None
    if candidate.source == CurationCandidateSource.MANUAL and candidate.execution_receipt is not None:
        manual_profile_payload = profiled_draft_payload(
            db, AgentExecutionReceipt.model_validate(candidate.execution_receipt), draft_fields,
        )

    notes_changed = (
        "notes" in request.model_fields_set
        and request.notes != draft_row.notes
    )
    if not changed_field_keys and not notes_changed:
        return CurationCandidateDraftUpdateResponse(
            candidate=_candidate_payload(candidate),
            draft=_draft_payload(candidate),
            validation_snapshot=None,
            action_log_entry=None,
        )

    now = datetime.now(timezone.utc)
    draft_materialized_to_envelope = False
    if changed_field_keys and _domain_envelope_candidate(candidate):
        _materialize_candidate_draft_changes_into_envelope(
            db,
            candidate,
            draft_fields=draft_fields,
            changed_field_keys=changed_field_keys,
            confirmed_field_keys={change.field_key for change in request.field_changes if change.confirm_unresolved},
            actor_claims=actor_claims,
            updated_at=now,
        )
        draft_materialized_to_envelope = True

    if not draft_materialized_to_envelope:
        if manual_profile_payload is not None:
            candidate.normalized_payload = manual_profile_payload
        draft_row.fields = [
            field.model_dump(mode="json")
            for field in draft_fields
        ]
    if notes_changed:
        draft_row.notes = request.notes
    if not draft_materialized_to_envelope or notes_changed:
        draft_row.version += 1
    draft_row.updated_at = now
    draft_row.last_saved_at = now
    candidate.updated_at = now
    candidate.session.updated_at = now
    candidate.session.last_worked_at = now

    validation_snapshot: CurationValidationSnapshotSchema | None = None
    if changed_field_keys:
        validation_snapshot, _ = _apply_candidate_validation(
            db,
            candidate,
            force=False,
            validated_at=now,
            runtime_context=_validator_runtime_context_for_candidate(
                candidate,
                user_id=actor_user_id(actor_claims),
                authenticated_groups=active_groups_from_actor_claims(actor_claims),
            ),
            field_keys=changed_field_keys,
        )

    action_log_row = SessionActionLogModel(
        session_id=candidate.session_id,
        candidate_id=candidate.id,
        draft_id=draft_row.id,
        action_type=CurationActionType.CANDIDATE_UPDATED,
        actor_type=CurationActorType.USER,
        actor=_actor_claims_payload(actor_claims),
        occurred_at=now,
        changed_field_keys=changed_field_keys,
        message=(
            "Autosaved candidate draft changes"
            if request.autosave
            else "Candidate draft updated"
        ),
    )
    db.add(action_log_row)
    db.add(candidate.session)
    db.add(candidate)
    db.add(draft_row)
    db.flush()

    updated_candidate = _load_candidate_for_write(
        db,
        session_id=normalized_session_id,
        candidate_id=normalized_candidate_id,
        owner_sub=actor_user_id(actor_claims),
    )
    return CurationCandidateDraftUpdateResponse(
        candidate=_candidate_payload(updated_candidate),
        draft=_draft_payload(updated_candidate),
        validation_snapshot=validation_snapshot,
        action_log_entry=_action_log_entry(action_log_row),
    )


def _draft_field_protected(field: CurationDraftFieldSchema) -> bool:
    # Pack-protected fields (for example the extractor's rationale) record what the
    # extraction wrote; curators cannot change them on any candidate, envelope-backed
    # or not. Agent builder tools write them before the draft exists.
    field_metadata = field.metadata.get("field_metadata")
    return isinstance(field_metadata, Mapping) and field_metadata.get("protected") is True


def _protected_draft_field_detail(field: CurationDraftFieldSchema) -> str:
    field_metadata = field.metadata.get("field_metadata")
    note = field_metadata.get("curator_action_note") if isinstance(field_metadata, Mapping) else None
    detail = f"Draft field {field.field_key} is protected"
    return f"{detail}: {note}" if isinstance(note, str) and note.strip() else detail


def _domain_envelope_candidate(candidate: CurationCandidate) -> bool:
    return (
        candidate.envelope_id is not None
        and candidate.object_id is not None
        and candidate.envelope_revision is not None
    )


def _materialize_candidate_draft_changes_into_envelope(
    db: Session,
    candidate: CurationCandidate,
    *,
    draft_fields: Sequence[CurationDraftFieldSchema],
    changed_field_keys: Sequence[str],
    confirmed_field_keys: set[str],
    actor_claims: dict[str, Any],
    updated_at: datetime,
) -> None:
    envelope_id = str(candidate.envelope_id)
    object_id = str(candidate.object_id)
    envelope_row = load_domain_envelope_row_for_patch(db, envelope_id)
    if envelope_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Domain envelope {envelope_id} not found",
        )
    if envelope_row.session_id != candidate.session_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Domain envelope does not belong to the candidate session",
        )

    envelope = DomainEnvelope.model_validate(envelope_row.envelope_json)
    receipt = (
        AgentExecutionReceipt.model_validate(envelope_row.execution_receipt)
        if envelope_row.execution_receipt is not None else None
    )
    profile = resolve_receipt_profile(db, receipt) if receipt is not None else None
    profile_bound = profile is not None
    domain_pack = resolve_curation_domain_pack_by_id(envelope.domain_pack_id)
    if domain_pack is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Domain pack {envelope.domain_pack_id} is not available for draft materialization",
        )

    domain_object = _envelope_object_by_stable_id(envelope, object_id)
    if domain_object is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Domain envelope object {object_id} not found",
        )

    actor = _actor_claims_payload(actor_claims)
    working_envelope = envelope
    field_by_key = {field.field_key: field for field in draft_fields}
    materialized_field_paths: list[str] = []
    current_revision = envelope_row.revision
    registry = DomainPackValidationRegistry.from_domain_pack(domain_pack)
    for key in changed_field_keys:
        field = field_by_key[key]
        for path in (_draft_field_projection_paths(field)[0], *_draft_field_materializes_to_paths(field)):
            reject_manual_picker_edit(
                registry,
                domain_object.object_type,
                path,
                envelope=working_envelope,
                obj=domain_object,
            )

    for step in _draft_patch_steps(
        changed_field_keys,
        field_by_key,
        domain_pack=domain_pack,
        object_type=domain_object.object_type,
        profile=profile,
    ):
        field_paths = {field_key: _draft_field_projection_paths(field_by_key[field_key])[0] for field_key, _ in step}
        materialized_values = {
            field_key: _draft_field_materialized_value(field_by_key[field_key], profile_bound=profile_bound)
            for field_key, _ in step
        }
        current_object = _envelope_object_by_stable_id(working_envelope, object_id)
        if current_object is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Draft materialization target disappeared from the envelope",
            )
        first_key, identity_key = step[0]
        if identity_key is None:
            # An ordinary field edit.
            before = _current_field_value(current_object.payload, field_paths[first_key])
            value = copy.deepcopy(materialized_values[first_key])
            operation = EnvelopeFieldPatchOperation.REPLACE
        else:
            # The edited identity fields of one resolvable value: one atomic curator override.
            # A first override names every identity key; the unchanged ones keep their stored value.
            value_path, _ = resolvable_identity_field(domain_pack, domain_object.object_type, field_paths[first_key])
            stored_value = (
                _current_field_value(current_object.payload, value_path) if value_path else current_object.payload
            )
            stored_value = stored_value if isinstance(stored_value, Mapping) else {}
            named = [key for _, key in step]
            if not is_curator_override(stored_value):
                named += [
                    key for key in resolvable_identity_keys(domain_pack, domain_object.object_type, value_path)
                    if key not in named
                ]
            value = {key: copy.deepcopy(stored_value.get(key)) for key in named} | {
                key: copy.deepcopy(materialized_values[field_key]) for field_key, key in step
            }
            before = {key: copy.deepcopy(stored_value.get(key)) for key in value}
            operation = EnvelopeFieldPatchOperation.REPLACE_IDENTITY
        from src.lib.validation_history.curator_authority import has_active_overlay
        patch_result = apply_curator_field_patch(
            working_envelope,
            domain_pack,
            EnvelopeFieldPatch(
                envelope_id=envelope_id,
                expected_revision=current_revision,
                object_id=object_id,
                field_path=field_paths[first_key],
                before=before,
                value=value,
                operation=operation,
                reason="draft_materialization",
                confirm_unresolved=first_key in confirmed_field_keys,
                preserve_curator_authority=has_active_overlay(db, working_envelope, object_id, field_paths[first_key]),
            ),
            current_revision=current_revision,
            registry=registry,
            actor_id=actor["actor_id"],
            actor_display_name=actor["display_name"],
            profile=profile,
        )
        if patch_result.status is EnvelopeFieldPatchStatus.STALE_REVISION:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=patch_result.errors[0],
            )
        if not patch_result.accepted:
            raise HTTPException(
                status_code=_rejected_patch_status_code(patch_result),
                detail="; ".join(patch_result.errors),
            )
        working_envelope = patch_result.envelope
        for field_key, _ in step:
            draft_field = field_by_key[field_key]
            field_path = field_paths[field_key]
            materialized_value = materialized_values[field_key]
            materialized_field_paths.append(field_path)
            for projected_field_path in _draft_field_materializes_to_paths(draft_field):
                if projected_field_path == field_path:
                    continue
                if profile is not None and is_generic_attribute_path(projected_field_path):
                    projected_object = _envelope_object_by_stable_id(working_envelope, object_id)
                    assert projected_object is not None
                    profile.patch_attributes(
                        projected_object.payload.get("attributes", {}),
                        [{"field_path": projected_field_path, "value": materialized_value}],
                        candidate_id=object_id,
                    )
                else:
                    _ensure_domain_pack_declares_field_path(
                        domain_pack,
                        object_type=domain_object.object_type,
                        field_path=projected_field_path,
                    )
                working_envelope = _replace_envelope_object_payload_value(
                    working_envelope,
                    object_id=object_id,
                    field_path=projected_field_path,
                    value=copy.deepcopy(materialized_value),
                )
                materialized_field_paths.append(projected_field_path)

    checkpoint_revision = _checkpoint_patch_result(
        db,
        envelope_row=envelope_row,
        patched_envelope=working_envelope,
        expected_revision=current_revision,
        authenticated_groups=active_groups_from_actor_claims(actor_claims),
    )
    updated_object = _envelope_object_by_stable_id(DomainEnvelope.model_validate(envelope_row.envelope_json), object_id)
    if updated_object is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Draft materialization target disappeared during projection refresh",
        )
    _refresh_candidate_projection_from_envelope(
        candidate,
        updated_object,
        envelope_revision=checkpoint_revision,
        changed_field_path=materialized_field_paths,
        updated_at=updated_at,
    )
    for linked_candidate in load_envelope_candidates_for_patch(
        db,
        session_id=candidate.session_id,
        envelope_id=envelope_id,
    ):
        if linked_candidate.id == candidate.id:
            continue
        if linked_candidate.object_id == object_id:
            _refresh_candidate_projection_from_envelope(
                linked_candidate,
                updated_object,
                envelope_revision=checkpoint_revision,
                changed_field_path=materialized_field_paths,
                updated_at=updated_at,
            )
        else:
            linked_candidate.envelope_revision = checkpoint_revision
            linked_candidate.updated_at = updated_at
        db.add(linked_candidate)


def patch_envelope_field(
    db: Session,
    session_id: str | UUID,
    request: CurationEnvelopeFieldPatchRequest,
    actor_claims: dict[str, Any],
    *,
    pre_resolved_picker: Mapping[str, Any] | None = None,
) -> CurationEnvelopeFieldPatchResponse:
    """Patch an envelope and projections without committing the supplied session."""

    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
    request_session_id = _normalize_uuid(request.session_id, field_name="session_id")
    if normalized_session_id != request_session_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path session_id does not match request body session_id",
        )

    sessions = _load_sessions_by_ids(
        db, [normalized_session_id], detailed=True, owner_sub=actor_user_id(actor_claims)
    )
    if not sessions:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Curation review session {normalized_session_id} not found",
        )
    session_row = sessions[0]

    envelope_row = load_domain_envelope_row_for_patch(db, request.envelope_id)
    # Another session's envelope reads as missing, so its existence is not revealed.
    if envelope_row is None or envelope_row.session_id != normalized_session_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Domain envelope {request.envelope_id} not found",
        )
    envelope_candidates = load_envelope_candidates_for_patch(
        db,
        session_id=normalized_session_id,
        envelope_id=request.envelope_id,
    )
    if not envelope_candidates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Domain envelope has no candidate linked to the requested session",
        )

    envelope = DomainEnvelope.model_validate(envelope_row.envelope_json)
    target_object = next(
        (
            obj
            for obj in envelope.extracted_objects
            if request.object_id in {obj.object_id, obj.pending_ref_id}
        ),
        None,
    )
    target_object_ids = {
        value
        for value in (
            request.object_id,
            target_object.object_id if target_object is not None else None,
            target_object.pending_ref_id if target_object is not None else None,
        )
        if value is not None
    }
    for envelope_candidate in envelope_candidates:
        if envelope_candidate.object_id in target_object_ids:
            require_visible_candidate_for_curator_write(envelope_candidate)
    previous_revision = envelope_row.revision
    receipt = AgentExecutionReceipt.model_validate(envelope_row.execution_receipt) if envelope_row.execution_receipt is not None else None
    profile = resolve_receipt_profile(db, receipt) if receipt is not None else None
    domain_pack = resolve_curation_domain_pack_by_id(envelope.domain_pack_id)
    if domain_pack is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Domain pack {envelope.domain_pack_id} is not available for patch validation",
        )

    patch_payload = {
        "envelope_id": request.envelope_id,
        "expected_revision": request.expected_revision,
        "object_id": request.object_id,
        "field_path": request.field_path,
        "before": request.before,
        "value": request.value,
        "operation": EnvelopeFieldPatchOperation(request.operation.value),
        "reason": request.reason,
        "confirm_unresolved": request.confirm_unresolved,
    }
    if request.patch_id is not None:
        patch_payload["patch_id"] = request.patch_id
    registry = DomainPackValidationRegistry.from_domain_pack(domain_pack)
    if request.candidate_key is not None:
        if request.expected_revision != previous_revision:
            raise HTTPException(409, "Envelope revision changed. Reload the vocabulary options.")
        if target_object is None or not any(c.object_id in target_object_ids for c in envelope_candidates):
            raise HTTPException(404, "Review object not found")
        if pre_resolved_picker is not None:
            patch_payload.update(pre_resolved_picker)
        elif is_typeahead_candidate_key(request.candidate_key):
            raise HTTPException(
                422,
                "Typeahead selections must be verified asynchronously before mutation.",
            )
        else:
            target = require_picker(registry, envelope, target_object, request.field_path)
            patch_payload.update(resolve_selection(target, request.candidate_key))
    elif (
        target_object is not None
        and request.selected_value_action is None
        and patch_payload["operation"] != EnvelopeFieldPatchOperation.REMOVE
    ):
        reject_manual_picker_edit(
            registry,
            target_object.object_type,
            request.field_path,
            envelope=envelope,
            obj=target_object,
        )
    if request.selected_value_action is not None:
        from src.lib.validation_history.curator_values import resolve_curator_identity
        from src.lib.validation_history.store import HistoryScope, HistoryConflict, HistoryAccessError
        from src.lib.domain_envelopes.patches import _resolvable_target
        from src.lib.domain_packs.resolvable_values import declared_resolvable_fields
        obj = next((obj for obj in envelope.extracted_objects
                    if request.object_id in {obj.object_id, obj.pending_ref_id}), None)
        if obj is None:
            raise HTTPException(status_code=404, detail="Selected identity object is unavailable")
        if profile is not None:
            from src.lib.agent_studio.profile_conformance import declared_value_path
            value_path = request.field_path
            keys = profile.resolvable_objects().get(declared_value_path(value_path))
            if keys is None:
                raise HTTPException(status_code=422, detail="Selection action requires the whole declared identity and its before value")
            patch_payload["operation"] = EnvelopeFieldPatchOperation.REPLACE
            patch_payload["field_path"] = value_path
        else:
            target = _resolvable_target(request.field_path, declared_resolvable_fields(domain_pack.metadata, obj.object_type))
            if target is None:
                raise HTTPException(status_code=422, detail="Selection action requires a declared identity")
            value_path, spec, _ = target
            keys = spec.identity_keys
            patch_payload["operation"] = EnvelopeFieldPatchOperation.REPLACE_IDENTITY
        history = envelope.metadata.get("validation_history")
        owner_id = actor_user_id(actor_claims)
        if not owner_id:
            raise HTTPException(status_code=403, detail="An authenticated curator is required")
        if not isinstance(history, dict) or not history.get("session_id"):
            raise HTTPException(status_code=409, detail="Selected history is unavailable for this envelope")
        companion_paths: list[str] = []
        if profile is None:
            from src.lib.domain_envelopes.patches import _bare_path, _concrete_mirror_path

            bare_vp = _bare_path(value_path)
            for binding in registry.bindings:
                if (
                    obj.object_type in binding.object_types
                    and binding.routes is not None
                    and binding.route_by_path
                    and any(
                        _bare_path(fp) == bare_vp or _bare_path(fp).startswith(f"{bare_vp}.")
                        for fp in binding.field_paths
                    )
                ):
                    concrete_route_path = _concrete_mirror_path(binding.route_by_path, value_path)
                    if concrete_route_path not in companion_paths:
                        companion_paths.append(concrete_route_path)
        companion_updates_out: dict[str, Any] = {}
        try:
            selected_state = resolve_curator_identity(
                HistoryScope(owner_id, str(envelope_row.document_id), history["session_id"]),
                envelope=envelope, object_id=request.object_id, value_path=value_path,
                identity_keys=keys, action=request.selected_value_action,
                reference=request.selection_reference, include_state=True,
                authenticated_groups=active_groups_from_actor_claims(actor_claims),
                companion_paths=tuple(companion_paths),
                companion_updates_out=companion_updates_out,
            )
            patch_payload["value"] = {key: selected_state.get(key) for key in keys}
            if companion_updates_out:
                patch_payload["companion_updates"] = companion_updates_out
            if request.selected_value_action == "withdraw_override":
                patch_payload["selected_state"] = selected_state
        except HistoryAccessError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except HistoryConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        patch_payload["selected_value_action"] = request.selected_value_action
        patch_payload["selection_reference"] = request.selection_reference
    elif request.selection_reference is not None:
        raise HTTPException(status_code=422, detail="A historical selection requires an explicit restore action")

    from src.lib.validation_history.curator_authority import has_active_overlay
    patch_payload["preserve_curator_authority"] = has_active_overlay(db, envelope, request.object_id, request.field_path)
    patch_result = apply_curator_field_patch(
        envelope,
        domain_pack,
        EnvelopeFieldPatch(**patch_payload),
        registry=registry,
        current_revision=previous_revision,
        actor_id=_actor_claims_payload(actor_claims)["actor_id"],
        actor_display_name=_actor_claims_payload(actor_claims)["display_name"],
        profile=profile,
    )

    if patch_result.status is EnvelopeFieldPatchStatus.STALE_REVISION:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=patch_result.errors[0],
        )

    if not patch_result.accepted:
        rejected_checkpoint_revision = _checkpoint_patch_result(
            db,
            envelope_row=envelope_row,
            patched_envelope=patch_result.envelope,
            expected_revision=previous_revision,
            authenticated_groups=active_groups_from_actor_claims(actor_claims),
        )
        _record_envelope_patch_action(
            db,
            session_row=session_row,
            candidate_id=None,
            draft_id=None,
            request=request,
            patch_result=patch_result,
            actor_claims=actor_claims,
            envelope_revision=rejected_checkpoint_revision,
        )
        now = datetime.now(timezone.utc)
        for candidate in envelope_candidates:
            candidate.envelope_revision = rejected_checkpoint_revision
            candidate.updated_at = now
            db.add(candidate)
        db.flush()
        raise RejectedEnvelopeFieldPatchError(
            status_code=_rejected_patch_status_code(patch_result),
            detail="; ".join(patch_result.errors),
        )

    checkpoint_revision = _checkpoint_patch_result(
        db,
        envelope_row=envelope_row,
        patched_envelope=patch_result.envelope,
        expected_revision=previous_revision,
        authenticated_groups=active_groups_from_actor_claims(actor_claims),
    )

    updated_object = _envelope_object_by_stable_id(
        DomainEnvelope.model_validate(envelope_row.envelope_json),
        request.object_id,
    )
    if updated_object is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Patched envelope object disappeared during projection regeneration",
        )

    now = datetime.now(timezone.utc)
    projection_candidates: list[CurationCandidate] = []
    for candidate in envelope_candidates:
        if candidate.object_id in target_object_ids:
            projection_candidates.append(candidate)
            _refresh_candidate_projection_from_envelope(
                candidate,
                updated_object,
                envelope_revision=checkpoint_revision,
                changed_field_path=request.field_path,
                updated_at=now,
            )
        else:
            candidate.envelope_revision = checkpoint_revision
            candidate.updated_at = now
        db.add(candidate)
        if candidate.draft is not None:
            db.add(candidate.draft)

    session_row.session_version += 1
    session_row.updated_at = now
    session_row.last_worked_at = now
    action_log_row = _record_envelope_patch_action(
        db,
        session_row=session_row,
        candidate_id=projection_candidates[0].id if projection_candidates else None,
        draft_id=(
            projection_candidates[0].draft.id
            if projection_candidates and projection_candidates[0].draft is not None
            else None
        ),
        request=request,
        patch_result=patch_result,
        actor_claims=actor_claims,
        envelope_revision=checkpoint_revision,
    )
    db.add(session_row)
    db.flush()

    refreshed_sessions = _load_sessions_by_ids(
        db, [normalized_session_id], detailed=True, owner_sub=actor_user_id(actor_claims)
    )
    refreshed_session = refreshed_sessions[0] if refreshed_sessions else None
    document_map, user_map = (
        _session_context_maps(db, [refreshed_session])
        if refreshed_session is not None
        else ({}, {})
    )

    return build_envelope_field_patch_response(
        db=db,
        accepted=True,
        envelope_id=request.envelope_id,
        previous_revision=previous_revision,
        envelope_revision=checkpoint_revision,
        object_id=request.object_id,
        object_type=patch_result.object_type,
        field_path=request.field_path,
        operation=request.operation,
        before=patch_result.before,
        value=patch_result.after,
        candidates=envelope_candidates,
        history_event_ids=patch_result.history_event_ids,
        session=refreshed_session,
        action_log_entry=action_log_row,
        document_map=document_map,
        user_map=user_map,
    )


def waive_validation_finding(
    db: Session,
    session_id: str | UUID,
    request: CurationValidationFindingWaiveRequest,
    actor_claims: dict[str, Any],
) -> CurationValidationFindingWaiveResponse:
    """Apply a curator waiver and flush without committing the supplied session."""

    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
    request_session_id = _normalize_uuid(request.session_id, field_name="session_id")
    if normalized_session_id != request_session_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path session_id does not match request body session_id",
        )

    sessions = _load_sessions_by_ids(
        db, [normalized_session_id], detailed=True, owner_sub=actor_user_id(actor_claims)
    )
    if not sessions:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Curation review session {normalized_session_id} not found",
        )
    session_row = sessions[0]

    envelope_row = load_domain_envelope_row_for_patch(db, request.envelope_id)
    # Another session's envelope reads as missing, so its existence is not revealed.
    if envelope_row is None or envelope_row.session_id != normalized_session_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Domain envelope {request.envelope_id} not found",
        )
    envelope_candidates = load_envelope_candidates_for_patch(
        db,
        session_id=normalized_session_id,
        envelope_id=request.envelope_id,
    )
    if not envelope_candidates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Domain envelope has no candidate linked to the requested session",
        )
    if envelope_row.revision != request.expected_revision:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Domain envelope {request.envelope_id} is at revision "
                f"{envelope_row.revision}, not expected revision {request.expected_revision}."
            ),
        )

    envelope = DomainEnvelope.model_validate(envelope_row.envelope_json)
    finding_index, finding = _validation_finding_by_id(
        envelope,
        envelope_revision=envelope_row.revision,
        finding_id=request.finding_id,
    )
    if finding.status is not ValidationFindingStatus.OPEN:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Validation finding {request.finding_id} cannot be waived from "
                f"status {finding.status.value}"
            ),
        )
    if not _finding_curator_override_allowed(finding):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Validation finding waiver requires "
                "validation_metadata.curator_override.allowed=true"
            ),
        )

    previous_revision = envelope_row.revision
    actor = _actor_claims_payload(actor_claims)
    target = _finding_review_target(envelope, finding)
    if target["object_id"] is not None:
        for envelope_candidate in envelope_candidates:
            if envelope_candidate.object_id == target["object_id"]:
                require_visible_candidate_for_curator_write(envelope_candidate)
    elif envelope_candidates and all(is_layout_hidden(c) for c in envelope_candidates):
        require_visible_candidate_for_curator_write(envelope_candidates[0])
    review_action = _curator_validation_override_payload(
        envelope=envelope,
        envelope_revision=previous_revision,
        finding=finding,
        target=target,
        actor=actor,
        comment=request.comment,
    )
    waived_finding = finding.model_copy(
        update={"status": ValidationFindingStatus.WAIVED}
    )
    findings = list(envelope.validation_findings)
    findings[finding_index] = waived_finding
    history_event = _curator_validation_override_history_event(
        envelope=envelope,
        finding=waived_finding,
        target=target,
        actor=actor,
        review_action=review_action,
    )
    patched_envelope = envelope.model_copy(
        update={
            "validation_findings": findings,
            "history": [*envelope.history, history_event],
        }
    )

    checkpoint_revision = _checkpoint_patch_result(
        db,
        envelope_row=envelope_row,
        patched_envelope=patched_envelope,
        expected_revision=previous_revision,
        authenticated_groups=active_groups_from_actor_claims(actor_claims),
    )

    now = datetime.now(timezone.utc)
    projection_candidate_ids: list[str] = []
    for candidate in envelope_candidates:
        projection_candidate_ids.append(str(candidate.id))
        candidate.envelope_revision = checkpoint_revision
        candidate.updated_at = now
        db.add(candidate)

    session_row.session_version += 1
    session_row.updated_at = now
    session_row.last_worked_at = now
    review_action["history_event_id"] = history_event.event_id
    review_action["checkpoint_envelope_revision"] = checkpoint_revision
    review_action["projection_candidate_ids"] = projection_candidate_ids
    action_log_row = SessionActionLogModel(
        session_id=session_row.id,
        candidate_id=(
            UUID(projection_candidate_ids[0])
            if projection_candidate_ids
            else None
        ),
        draft_id=None,
        action_type=CurationActionType.CURATOR_VALIDATION_OVERRIDE,
        actor_type=CurationActorType.USER,
        actor=actor,
        occurred_at=now,
        changed_field_keys=[target["field_path"]] if target["field_path"] else [],
        message="Curator waived validation finding",
        action_metadata={"curator_validation_override": review_action},
        reason=request.comment,
    )
    db.add(session_row)
    db.add(action_log_row)
    db.flush()

    refreshed_sessions = _load_sessions_by_ids(
        db, [normalized_session_id], detailed=True, owner_sub=actor_user_id(actor_claims)
    )
    refreshed_session = refreshed_sessions[0]
    document_map, user_map = _session_context_maps(db, [refreshed_session])
    action_log_entry = _action_log_entry(action_log_row)
    if action_log_entry is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Validation waiver action log could not be serialized",
        )
    return CurationValidationFindingWaiveResponse(
        envelope_id=request.envelope_id,
        previous_revision=previous_revision,
        envelope_revision=checkpoint_revision,
        finding_id=request.finding_id,
        previous_status=finding.status.value,
        new_status=ValidationFindingStatus.WAIVED.value,
        action_log_entry=action_log_entry,
        session=_session_detail(db, refreshed_session, document_map, user_map),
    )


def _validation_finding_by_id(
    envelope: DomainEnvelope,
    *,
    envelope_revision: int,
    finding_id: str,
) -> tuple[int, ValidationFinding]:
    for index, finding in enumerate(envelope.validation_findings):
        if validation_finding_projection_id(
            envelope=envelope,
            envelope_revision=envelope_revision,
            finding=finding,
            finding_index=index,
        ) == finding_id:
            return index, finding
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Validation finding {finding_id} not found in envelope {envelope.envelope_id}",
    )


def _finding_curator_override_allowed(finding: ValidationFinding) -> bool:
    details = finding.details or {}
    raw_validation_metadata = details.get("validation_metadata")
    return (
        isinstance(raw_validation_metadata, Mapping)
        and _metadata_allows_curator_override(raw_validation_metadata)
    )


def _object_id_by_ref(envelope: DomainEnvelope) -> dict[tuple[str, str], str]:
    object_ids: dict[tuple[str, str], str] = {}
    for domain_object in envelope.extracted_objects:
        stable_object_id = _stable_envelope_object_id(domain_object)
        if domain_object.object_id is not None:
            object_ids[("object_id", domain_object.object_id)] = stable_object_id
        if domain_object.pending_ref_id is not None:
            object_ids[("pending_ref_id", domain_object.pending_ref_id)] = stable_object_id
    return object_ids


def _stable_envelope_object_id(domain_object: CuratableObjectEnvelope) -> str:
    if domain_object.object_id is not None:
        return domain_object.object_id
    if domain_object.pending_ref_id is not None:
        return domain_object.pending_ref_id
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Domain envelope object is missing object_id and pending_ref_id",
    )


def _object_ref_payload(object_ref: ObjectRef | None) -> dict[str, str | None]:
    if object_ref is None:
        return {}
    return object_ref.model_dump(mode="json", exclude_none=True)


def _field_ref_payload(field_ref: FieldRef | None) -> dict[str, Any]:
    if field_ref is None:
        return {}
    return field_ref.model_dump(mode="json", exclude_none=True)


def _finding_review_target(
    envelope: DomainEnvelope,
    finding: ValidationFinding,
) -> dict[str, str | None]:
    object_ids = _object_id_by_ref(envelope)
    object_ref = None
    field_path = None
    if finding.field_ref is not None:
        object_ref = finding.field_ref.object_ref
        field_path = finding.field_ref.field_path
    elif finding.object_ref is not None:
        object_ref = finding.object_ref
    object_id = object_ids.get(object_ref.ref_key()) if object_ref is not None else None
    return {
        "object_id": object_id,
        "object_type": object_ref.object_type if object_ref is not None else None,
        "field_path": field_path,
    }


def _validator_metadata(finding: ValidationFinding) -> Mapping[str, Any]:
    raw_metadata = (finding.details or {}).get("validation_metadata")
    return raw_metadata if isinstance(raw_metadata, Mapping) else {}


def _validation_request(finding: ValidationFinding) -> Mapping[str, Any]:
    raw_request = (finding.details or {}).get("validation_request")
    return raw_request if isinstance(raw_request, Mapping) else {}


def _input_fingerprint(finding: ValidationFinding) -> str | None:
    request = _validation_request(finding)
    selected_inputs = request.get("selected_inputs")
    if selected_inputs is None:
        return None
    digest = sha256(
        json.dumps(selected_inputs, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return f"sha256:{digest}"


def _curator_validation_override_payload(
    *,
    envelope: DomainEnvelope,
    envelope_revision: int,
    finding: ValidationFinding,
    target: Mapping[str, str | None],
    actor: Mapping[str, str],
    comment: str | None,
) -> dict[str, Any]:
    metadata = _validator_metadata(finding)
    request = _validation_request(finding)
    # Finding metadata is the canonical materialized validator identity; request
    # fields are kept only as audit backfill when a validator omitted metadata.
    return {
        "action": "waive_validation_finding",
        "finding_id": finding.finding_id,
        "validator_binding_id": metadata.get("validator_binding_id")
        or request.get("validator_binding_id"),
        "validator_agent": metadata.get("validator_agent")
        or request.get("validator_agent"),
        "validator_run_id": request.get("request_id"),
        "envelope_id": envelope.envelope_id,
        "envelope_revision": envelope_revision,
        "input_fingerprint": _input_fingerprint(finding),
        "target": {
            "object_id": target.get("object_id"),
            "object_type": target.get("object_type"),
            "field_path": target.get("field_path"),
        },
        "previous_status": finding.status.value,
        "new_status": ValidationFindingStatus.WAIVED.value,
        "actor": {
            "actor_type": "human",
            "actor_id": actor.get("actor_id"),
        },
        "comment": comment,
    }


def _curator_validation_override_history_event(
    *,
    envelope: DomainEnvelope,
    finding: ValidationFinding,
    target: Mapping[str, str | None],
    actor: Mapping[str, str],
    review_action: Mapping[str, Any],
) -> HistoryEvent:
    seed_payload = {
        "envelope_id": envelope.envelope_id,
        "envelope_revision": review_action.get("envelope_revision"),
        "finding_id": finding.finding_id,
        "event_type": "curator_validation_override",
        "new_status": ValidationFindingStatus.WAIVED.value,
    }
    digest = sha256(
        json.dumps(seed_payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    object_ref = finding.object_ref
    field_ref = finding.field_ref
    return HistoryEvent(
        event_type=HistoryEventKind.STATUS_CHANGED,
        event_id=f"curator-validation-override:{digest}",
        actor_type=HistoryActorType.HUMAN,
        actor_id=actor.get("actor_id"),
        message="Curator waived validation finding",
        object_ref=None if field_ref is not None else object_ref,
        field_ref=field_ref,
        details={
            "curator_validation_override": dict(review_action),
            "finding_id": finding.finding_id,
            "target": dict(target),
            "previous_status": review_action.get("previous_status"),
            "new_status": review_action.get("new_status"),
            "object_ref": _object_ref_payload(object_ref),
            "field_ref": _field_ref_payload(field_ref),
        },
    )


def _checkpoint_patch_result(
    db: Session,
    *,
    envelope_row: Any,
    patched_envelope: DomainEnvelope,
    expected_revision: int,
    authenticated_groups=(),
) -> int:
    from src.lib.validation_history.store import HistoryAccessError, HistoryConflict
    from src.lib.validation_review.admission import (
        CURATOR_REVALIDATION_REQUIRED, CURATOR_REVALIDATION_WORDING, REVIEW_SYSTEM_ERROR_DETAIL,
        SOURCE_PROJECTION_INVALID, ReviewStopped,
    )
    try:
        checkpoint = write_domain_envelope_checkpoint(
            db,
            DomainEnvelopeCheckpointRequest(
                project_key=envelope_row.project_key,
                envelope=patched_envelope,
                curator_authority_groups=authenticated_groups,
                expected_revision=expected_revision,
                document_id=envelope_row.document_id,
                session_id=envelope_row.session_id,
                flow_run_id=envelope_row.flow_run_id,
                object_model_ref_json=dict(envelope_row.object_model_ref_json or {}),
                model_field_ref_json=dict(envelope_row.model_field_ref_json or {}),
            ),
        )
    except HistoryAccessError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ReviewStopped as exc:
        if exc.reason == SOURCE_PROJECTION_INVALID:
            # The republished projection broke the envelope contract: a system error,
            # logged and reported where it was raised, not a conflict to refresh.
            raise HTTPException(status_code=500, detail=REVIEW_SYSTEM_ERROR_DETAIL) from exc
        detail = CURATOR_REVALIDATION_WORDING if exc.reason == CURATOR_REVALIDATION_REQUIRED else str(exc)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc
    except (DomainEnvelopePersistenceError, HistoryConflict) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    return checkpoint.revision


def _record_envelope_patch_action(
    db: Session,
    *,
    session_row: ReviewSessionModel,
    candidate_id: UUID | None,
    draft_id: UUID | None,
    request: CurationEnvelopeFieldPatchRequest,
    patch_result: Any,
    actor_claims: dict[str, Any],
    envelope_revision: int,
) -> SessionActionLogModel:
    action_log_row = SessionActionLogModel(
        session_id=session_row.id,
        candidate_id=candidate_id,
        draft_id=draft_id,
        action_type=CurationActionType.ENVELOPE_FIELD_PATCHED,
        actor_type=CurationActorType.USER,
        actor=_actor_claims_payload(actor_claims),
        occurred_at=datetime.now(timezone.utc),
        changed_field_keys=[request.field_path],
        message=(
            "Curator envelope field patch accepted"
            if patch_result.accepted
            else "Curator envelope field patch rejected"
        ),
        action_metadata={
            "envelope_id": request.envelope_id,
            "object_id": request.object_id,
            "object_type": patch_result.object_type,
            "field_path": request.field_path,
            "operation": request.operation.value,
            "expected_revision": request.expected_revision,
            "envelope_revision": envelope_revision,
            "accepted": patch_result.accepted,
            "before": patch_result.before,
            "after": patch_result.after,
            "errors": list(patch_result.errors),
            "history_event_ids": list(patch_result.history_event_ids),
            "reason": request.reason,
        },
    )
    db.add(action_log_row)
    return action_log_row


def _rejected_patch_status_code(patch_result: Any) -> int:
    if any("before does not match" in error for error in patch_result.errors):
        return status.HTTP_409_CONFLICT
    return status.HTTP_400_BAD_REQUEST


def _envelope_object_by_stable_id(
    envelope: DomainEnvelope,
    object_id: str,
) -> CuratableObjectEnvelope | None:
    for domain_object in envelope.extracted_objects:
        if object_id in {
            value
            for value in (domain_object.object_id, domain_object.pending_ref_id)
            if value is not None
        }:
            return domain_object
    return None


def _refresh_candidate_projection_from_envelope(
    candidate: CurationCandidate,
    domain_object: CuratableObjectEnvelope,
    *,
    envelope_revision: int,
    changed_field_path: str | Sequence[str],
    updated_at: datetime,
) -> None:
    candidate.envelope_revision = envelope_revision
    # Envelope-backed candidates keep semantic truth in persisted envelopes.
    candidate.normalized_payload = {}
    candidate.updated_at = updated_at

    if candidate.draft is None:
        return

    draft_fields = [
        CurationDraftFieldSchema.model_validate(field_payload)
        for field_payload in (candidate.draft.fields or [])
    ]
    changed = False
    for index, draft_field in enumerate(draft_fields):
        projected_value = _projected_value_for_draft_field(
            domain_object.payload,
            draft_field,
        )
        if projected_value is _MISSING:
            continue
        next_field = draft_field.model_copy(
            update={
                "value": copy.deepcopy(projected_value),
                "seed_value": copy.deepcopy(projected_value),
                "dirty": False,
                "stale_validation": (
                    draft_field.stale_validation
                    or _draft_field_matches_any_path(draft_field, changed_field_path)
                ),
            }
        )
        if next_field != draft_field:
            draft_fields[index] = next_field
            changed = True

    if changed:
        candidate.draft.fields = [
            field.model_dump(mode="json")
            for field in draft_fields
        ]
        candidate.draft.version += 1
        candidate.draft.updated_at = updated_at
        candidate.draft.last_saved_at = updated_at


def _projected_value_for_draft_field(
    payload: dict[str, Any],
    draft_field: CurationDraftFieldSchema,
) -> Any:
    for field_path in _draft_field_projection_paths(draft_field):
        value = _payload_value(payload, field_path)
        if value is not _MISSING:
            return value
    return _MISSING


def _draft_field_matches_path(
    draft_field: CurationDraftFieldSchema,
    field_path: str,
) -> bool:
    return field_path in set(_draft_field_projection_paths(draft_field))


def _draft_field_matches_any_path(
    draft_field: CurationDraftFieldSchema,
    field_path: str | Sequence[str],
) -> bool:
    if isinstance(field_path, str):
        return _draft_field_matches_path(draft_field, field_path)
    return any(_draft_field_matches_path(draft_field, path) for path in field_path)


def _draft_patch_steps(
    changed_field_keys: Sequence[str],
    field_by_key: Mapping[str, CurationDraftFieldSchema],
    *,
    domain_pack: Any,
    object_type: str,
    profile: Any,
) -> list[list[tuple[str, str | None]]]:
    """Changed draft fields in order, as patch steps of (field key, identity key or None).

    The changed identity fields of one resolvable value form one step, so a
    curator override applies them together; every other field is its own step.
    """

    steps: list[list[tuple[str, str | None]]] = []
    by_value: dict[str, list[tuple[str, str | None]]] = {}
    for field_key in changed_field_keys:
        field_path = _draft_field_projection_paths(field_by_key[field_key])[0]
        identity = (
            None if profile is not None and is_generic_attribute_path(field_path)
            else resolvable_identity_field(domain_pack, object_type, field_path)
        )
        if identity is None:
            steps.append([(field_key, None)])
            continue
        value_path, identity_key = identity
        if value_path not in by_value:
            by_value[value_path] = []
            steps.append(by_value[value_path])
        by_value[value_path].append((field_key, identity_key))
    return steps


def _current_field_value(payload: Mapping[str, Any], field_path: str) -> Any:
    before = _payload_value(payload, field_path)
    return None if before is _MISSING else before


def _draft_field_projection_paths(
    draft_field: CurationDraftFieldSchema,
) -> tuple[str, ...]:
    paths: list[str] = []
    source_field_path = draft_field.metadata.get("source_field_path")
    if isinstance(source_field_path, str) and source_field_path.strip():
        paths.append(source_field_path.strip())
    paths.append(draft_field.field_key)

    expanded: list[str] = []
    for path in paths:
        if path not in expanded:
            expanded.append(path)
        bracket_path = _dot_numeric_path_to_brackets(path)
        if bracket_path not in expanded:
            expanded.append(bracket_path)
    return tuple(expanded)


def _draft_field_materializes_to_paths(
    draft_field: CurationDraftFieldSchema,
) -> tuple[str, ...]:
    raw_paths = draft_field.metadata.get("materializes_to_field_paths")
    if not isinstance(raw_paths, list):
        return ()
    return tuple(
        path.strip()
        for path in raw_paths
        if isinstance(path, str) and path.strip()
    )


def _draft_field_materialized_value(
    draft_field: CurationDraftFieldSchema, *, profile_bound: bool = False,
) -> Any:
    value = copy.deepcopy(draft_field.value)
    if profile_bound:
        # The saved closed profile validates the original JSON kind at the
        # checkpoint. Presentation metadata must not coerce it before that gate.
        return value
    field_type = (draft_field.field_type or "").strip().lower()
    if field_type == "integer":
        return _coerce_integer_draft_value(draft_field.field_key, value)
    return value


def _coerce_integer_draft_value(field_key: str, value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Draft field {field_key} must be an integer",
        )
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Draft field {field_key} must be an integer",
        )
    if isinstance(value, str):
        normalized = value.strip()
        if not normalized:
            return None
        try:
            return int(normalized, 10)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Draft field {field_key} must be an integer",
            ) from exc
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=f"Draft field {field_key} must be an integer",
    )


def _ensure_domain_pack_declares_field_path(
    domain_pack: LoadedDomainPack,
    *,
    object_type: str,
    field_path: str,
) -> None:
    for object_definition in domain_pack.metadata.object_definitions:
        if object_definition.object_type != object_type:
            continue
        if any(field.field_path == field_path for field in object_definition.fields):
            return
        break
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=(
            f"Materialized draft projection field_path '{field_path}' is not "
            f"declared for object_type '{object_type}'"
        ),
    )


def _replace_envelope_object_payload_value(
    envelope: DomainEnvelope,
    *,
    object_id: str,
    field_path: str,
    value: Any,
) -> DomainEnvelope:
    object_index = None
    domain_object = None
    for index, candidate_object in enumerate(envelope.extracted_objects):
        if object_id in {
            value
            for value in (candidate_object.object_id, candidate_object.pending_ref_id)
            if value is not None
        }:
            object_index = index
            domain_object = candidate_object
            break
    if domain_object is None or object_index is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Draft materialization target disappeared from the envelope",
        )

    payload = copy.deepcopy(domain_object.payload)
    try:
        set_payload_value(payload, field_path, value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    updated_objects = list(envelope.extracted_objects)
    updated_objects[object_index] = domain_object.model_copy(
        update={"payload": payload}
    )
    return envelope.model_copy(update={"extracted_objects": updated_objects})


def _dot_numeric_path_to_brackets(path: str) -> str:
    parts = path.split(".")
    if not parts:
        return path
    converted = parts[0]
    for part in parts[1:]:
        if part.isdigit():
            converted = f"{converted}[{part}]"
        else:
            converted = f"{converted}.{part}"
    return converted


def _payload_value(payload: dict[str, Any], field_path: str) -> Any:
    try:
        parts = parse_field_path(field_path)
    except ValueError:
        return _MISSING
    current: Any = payload
    for part in parts:
        if isinstance(part, str):
            if not isinstance(current, dict) or part not in current:
                return _MISSING
            current = current[part]
            continue
        if (
            not isinstance(current, list)
            or isinstance(current, (str, bytes, bytearray))
            or part >= len(current)
        ):
            return _MISSING
        current = current[part]
    return current


def delete_candidate(
    db: Session,
    session_id: str | UUID,
    candidate_id: str | UUID,
    *,
    actor_claims: dict[str, Any],
) -> CurationCandidateDeleteResponse:
    """Delete a candidate and flush without committing the supplied session."""
    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
    normalized_candidate_id = _normalize_uuid(candidate_id, field_name="candidate_id")
    session = _lock_candidate_mutation_session(
        db, normalized_session_id, [normalized_candidate_id], actor_user_id(actor_claims),
    )
    candidate = next(
        (
            session_candidate
            for session_candidate in session.candidates
            if session_candidate.id == normalized_candidate_id
        ),
        None,
    )
    if candidate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Curation candidate {normalized_candidate_id} not found in session "
                f"{normalized_session_id}"
            ),
        )
    require_visible_candidate_for_curator_write(candidate)
    if candidate.draft is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Curation candidate {normalized_candidate_id} is missing its draft payload",
        )

    now = datetime.now(timezone.utc)
    remaining_candidates = [
        session_candidate
        for session_candidate in session.candidates
        if session_candidate.id != normalized_candidate_id
    ]
    next_candidate_uuid = _current_candidate_id_after_delete(
        session=session,
        deleted_candidate=candidate,
        remaining_candidates=remaining_candidates,
    )

    _delete_session_validation_snapshots(db, session_id=session.id)
    _delete_candidate_children(
        db,
        session_id=session.id,
        candidate_ids=[candidate.id],
    )

    session.candidates = list(remaining_candidates)
    session.validation_snapshots = []
    session.action_log_entries = [
        action_log_entry
        for action_log_entry in session.action_log_entries
        if action_log_entry.candidate_id != candidate.id
    ]
    session.current_candidate_id = next_candidate_uuid
    session.last_worked_at = now
    session.updated_at = now
    session.session_version += 1
    _apply_candidate_progress_counts(
        session,
        [item for item in remaining_candidates if is_visible_candidate(item)],
    )

    action_log_row = SessionActionLogModel(
        session_id=session.id,
        action_type=CurationActionType.CANDIDATE_DELETED,
        actor_type=CurationActorType.USER,
        actor=_actor_claims_payload(actor_claims),
        occurred_at=now,
        previous_candidate_status=candidate.status,
        message="Candidate deleted from session",
        evidence_anchor_ids=[str(evidence_row.id) for evidence_row in candidate.evidence_anchors],
        action_metadata={
            "deleted_candidate_id": str(candidate.id),
            "deleted_draft_id": str(candidate.draft.id),
            "deleted_display_label": candidate.display_label,
            "deleted_evidence_anchor_count": len(candidate.evidence_anchors),
            "deleted_validation_snapshot_count": len(candidate.validation_snapshots),
            "next_candidate_id": str(next_candidate_uuid) if next_candidate_uuid else None,
            "session_validation_cleared": True,
        },
    )

    db.add(action_log_row)
    db.flush()

    action_log_entry = build_action_log_entry(action_log_row)
    db.expire_all()

    return CurationCandidateDeleteResponse(
        deleted_candidate_id=str(candidate.id),
        session=get_session_detail(db, session.id, owner_sub=actor_user_id(actor_claims)),
        action_log_entry=action_log_entry,
    )


def _lock_candidate_mutation_session(
    db: Session, session_id: UUID, candidate_ids: Sequence[UUID], owner_sub: str | None,
) -> ReviewSessionModel:
    # Follow publication lock order: history artifacts, candidate rows, then the
    # session whose progress we recount. Only hydrate the graph after locking.
    targets = select(CurationCandidate.id).where(
        CurationCandidate.session_id == session_id,
        CurationCandidate.session_id.in_(owned_session_ids(owner_sub)),
        CurationCandidate.id.in_(candidate_ids),
    )
    history_id = DomainEnvelopeModel.envelope_json["metadata"]["validation_history"]["artifact_id"].as_string()
    artifact_ids = set(db.scalars(
        select(history_id)
        .join(CurationCandidate, CurationCandidate.envelope_id == DomainEnvelopeModel.envelope_id)
        .where(CurationCandidate.id.in_(targets), history_id.is_not(None))
        .distinct()
    ))
    for artifact_id in sorted(artifact_ids):
        lock_projection_artifact(db, artifact_id)
    db.execute(targets.order_by(CurationCandidate.id).with_for_update()).all()
    sessions = _load_sessions_by_ids(db, [session_id], detailed=True, owner_sub=owner_sub, for_update=True)
    if not sessions:
        raise HTTPException(status_code=404, detail=f"Curation review session {session_id} not found")
    session = sessions[0]
    targets_by_id = set(candidate_ids)
    for candidate in session.candidates:
        if candidate.id not in targets_by_id or candidate.envelope_id is None:
            continue
        envelope = candidate.domain_envelope
        if envelope is None:
            raise HTTPException(status_code=409, detail=f"Record {candidate.id} envelope is unavailable")
        history = envelope.envelope_json.get("metadata", {}).get("validation_history")
        if history is not None and history["artifact_id"] not in artifact_ids:
            # A formerly unlinked draft acquired a history while waiting. Taking
            # its artifact lock now would invert publication lock order.
            raise HTTPException(status_code=409, detail=f"Record {candidate.id} changed. Refresh the workspace and try again.")
    return session


def decide_candidate(
    db: Session,
    candidate_id: str | UUID,
    request: CurationCandidateDecisionRequest,
    actor_claims: dict[str, Any],
) -> CurationCandidateDecisionResponse:
    candidate_id = _normalize_uuid(candidate_id, field_name="candidate_id")
    session_id = _normalize_uuid(request.session_id, field_name="session_id")
    session = _lock_candidate_mutation_session(db, session_id, [candidate_id], actor_user_id(actor_claims))
    candidate = next((item for item in session.candidates if item.id == candidate_id), None)
    if candidate is None:
        raise HTTPException(status_code=404, detail=f"Curation candidate {candidate_id} not found in session {session_id}")
    if candidate.candidate_metadata.get("record_retired", False):
        raise HTTPException(status_code=409, detail="This record is retired. Restore it from history before editing or validating.")
    require_visible_candidate_for_curator_write(candidate)

    entry, next_candidate_id = _record_decision(
        db, session, candidate, request.action, actor_claims,
        advance_queue=request.advance_queue, reason=_normalize_optional_reason(request.reason),
    )
    session.current_candidate_id = next_candidate_id or candidate.id
    detail = _finish_decisions(db, session)
    payload = _candidate_payload(candidate)
    return CurationCandidateDecisionResponse(
        candidate=payload,
        session=detail,
        entity_tag=_entity_tag_payload(payload),
        next_candidate_id=str(next_candidate_id) if next_candidate_id else None,
        action_log_entry=build_action_log_entry(entry),
    )


def bulk_accept_candidates(
    db: Session, session_id: UUID, request: CurationBulkAcceptRequest, actor_claims: dict[str, Any],
) -> CurationBulkAcceptResponse:
    expected = request.expected_updated_at
    session = _lock_candidate_mutation_session(db, session_id, list(expected), actor_user_id(actor_claims))
    by_id = {candidate.id: candidate for candidate in session.candidates}
    for candidate_id in expected:
        candidate = by_id.get(candidate_id)
        if candidate is not None:
            require_visible_candidate_for_curator_write(candidate)
    selected = []
    entries = []
    for candidate_id, timestamp in expected.items():
        candidate = by_id.get(candidate_id)
        if (
            candidate is None
            or candidate.candidate_metadata.get("record_retired", False)
            or candidate.status != CurationCandidateStatus.PENDING
            or candidate.updated_at != timestamp
        ):
            raise HTTPException(status_code=409, detail=f"Record {candidate_id} changed. Refresh the workspace and try again.")
        selected.append(candidate)
        entry, _ = _record_decision(db, session, candidate, CurationCandidateAction.ACCEPT, actor_claims)
        entries.append(entry)
    detail = _finish_decisions(db, session)
    candidates = [_candidate_payload(candidate) for candidate in selected]
    return CurationBulkAcceptResponse(
        session=detail, candidates=candidates,
        entity_tags=[tag for item in candidates if (tag := _entity_tag_payload(item)) is not None],
        action_log=[build_action_log_entry(entry) for entry in entries],
    )


def _finish_decisions(db: Session, session: ReviewSessionModel) -> CurationReviewSession:
    session.session_version += 1
    _apply_candidate_progress_counts(
        session,
        [item for item in session.candidates if is_visible_candidate(item)],
    )
    db.flush()
    return _session_detail(db, session, *_session_context_maps(db, [session]))


def _record_decision(
    db: Session, session: ReviewSessionModel, candidate: CurationCandidate, action: CurationCandidateAction,
    actor_claims: dict[str, Any], *, advance_queue: bool = False, reason: str | None = None,
) -> tuple[SessionActionLogModel, UUID | None]:
    now = datetime.now(timezone.utc)
    previous_candidate_status = candidate.status
    previous_session_status = session.status
    changed_field_keys: list[str] = []
    removed_manual_evidence_ids: list[str] = []
    notes_reset = False

    if action == CurationCandidateAction.RESET:
        (
            changed_field_keys,
            removed_manual_evidence_ids,
            notes_reset,
        ) = _reset_candidate_state(candidate, db, occurred_at=now)
        candidate.status = CurationCandidateStatus.PENDING
    else:
        candidate.status = _decision_candidate_status(action)

    if session.status == CurationSessionStatus.NEW:
        session.status = CurationSessionStatus.IN_PROGRESS

    next_candidate_uuid = (
        _next_pending_candidate_id(session, candidate.id)
        if advance_queue and action != CurationCandidateAction.RESET
        else None
    )

    session.last_worked_at = now
    session.updated_at = now

    candidate.last_reviewed_at = now
    candidate.updated_at = now

    action_log_row = SessionActionLogModel(
        session_id=session.id,
        candidate_id=candidate.id,
        draft_id=candidate.draft.id if candidate.draft is not None else None,
        action_type=_decision_action_type(action),
        actor_type=CurationActorType.USER,
        actor=_actor_claims_payload(actor_claims),
        occurred_at=now,
        previous_session_status=(
            previous_session_status if previous_session_status != session.status else None
        ),
        new_session_status=(
            session.status if previous_session_status != session.status else None
        ),
        previous_candidate_status=previous_candidate_status,
        new_candidate_status=candidate.status,
        changed_field_keys=changed_field_keys,
        evidence_anchor_ids=removed_manual_evidence_ids,
        reason=reason,
        message=_decision_action_message(action, candidate.status),
        action_metadata={
            "advance_queue": advance_queue,
            "next_candidate_id": str(next_candidate_uuid) if next_candidate_uuid else None,
            "manual_evidence_removed_count": len(removed_manual_evidence_ids),
            "notes_reset": notes_reset,
        },
    )

    db.add(action_log_row)
    return action_log_row, next_candidate_uuid


def _decision_candidate_status(action: CurationCandidateAction) -> CurationCandidateStatus:
    if action == CurationCandidateAction.ACCEPT:
        return CurationCandidateStatus.ACCEPTED
    if action == CurationCandidateAction.REJECT:
        return CurationCandidateStatus.REJECTED
    return CurationCandidateStatus.PENDING


def _decision_action_type(action: CurationCandidateAction) -> CurationActionType:
    if action == CurationCandidateAction.ACCEPT:
        return CurationActionType.CANDIDATE_ACCEPTED
    if action == CurationCandidateAction.REJECT:
        return CurationActionType.CANDIDATE_REJECTED
    return CurationActionType.CANDIDATE_RESET


def _decision_action_message(
    action: CurationCandidateAction,
    new_status: CurationCandidateStatus,
) -> str:
    if action == CurationCandidateAction.RESET:
        return "Candidate reset to pending"
    return f"Candidate marked as {new_status.value}"


def _normalize_optional_reason(reason: str | None) -> str | None:
    if reason is None:
        return None
    normalized = reason.strip()
    return normalized or None


def _current_candidate_id_after_delete(
    *,
    session: ReviewSessionModel,
    deleted_candidate: CurationCandidate,
    remaining_candidates: Sequence[CurationCandidate],
) -> UUID | None:
    visible_remaining = [
        candidate for candidate in remaining_candidates if is_visible_candidate(candidate)
    ]
    if not visible_remaining:
        return None

    if (
        session.current_candidate_id is not None
        and session.current_candidate_id != deleted_candidate.id
        and any(candidate.id == session.current_candidate_id for candidate in visible_remaining)
    ):
        return session.current_candidate_id

    following_candidates = [
        candidate
        for candidate in visible_remaining
        if candidate.order > deleted_candidate.order
    ]
    if following_candidates:
        return min(following_candidates, key=lambda candidate: candidate.order).id

    preceding_candidates = [
        candidate
        for candidate in visible_remaining
        if candidate.order < deleted_candidate.order
    ]
    if preceding_candidates:
        return max(preceding_candidates, key=lambda candidate: candidate.order).id

    return visible_remaining[0].id


def _reset_candidate_state(
    candidate: CurationCandidate,
    db: Session,
    *,
    occurred_at: datetime,
) -> tuple[list[str], list[str], bool]:
    draft = candidate.draft
    changed_field_keys: list[str] = []
    notes_reset = False
    draft_fields_changed = False
    manual_evidence_rows = [
        evidence_row
        for evidence_row in candidate.evidence_anchors
        if evidence_row.source == CurationEvidenceSource.MANUAL
    ]
    manual_evidence_ids = {str(evidence_row.id) for evidence_row in manual_evidence_rows}

    if draft is not None:
        updated_fields: list[dict[str, Any]] = []
        for field_payload in draft.fields or []:
            next_field_payload = dict(field_payload)
            seed_value = field_payload.get("seed_value")
            field_changed = (
                field_payload.get("value") != seed_value
                or bool(field_payload.get("dirty"))
                or bool(field_payload.get("stale_validation"))
            )
            if field_changed:
                changed_field_keys.append(str(field_payload.get("field_key")))

            next_field_payload["value"] = seed_value
            next_field_payload["dirty"] = False
            next_field_payload["stale_validation"] = False
            existing_anchor_ids = [
                str(anchor_id) for anchor_id in field_payload.get("evidence_anchor_ids") or []
            ]
            remaining_anchor_ids = [
                anchor_id
                for anchor_id in existing_anchor_ids
                if anchor_id not in manual_evidence_ids
            ]
            if field_changed or remaining_anchor_ids != existing_anchor_ids:
                next_field_payload["evidence_anchor_ids"] = remaining_anchor_ids
                draft_fields_changed = True
            updated_fields.append(next_field_payload)

        if candidate.source == CurationCandidateSource.MANUAL and candidate.execution_receipt is not None:
            reset_payload = profiled_draft_payload(
                db, AgentExecutionReceipt.model_validate(candidate.execution_receipt),
                [CurationDraftFieldSchema.model_validate(field) for field in updated_fields],
            )
            if reset_payload is not None:
                candidate.normalized_payload = reset_payload

        if draft.notes is not None:
            draft.notes = None
            notes_reset = True

        if draft_fields_changed or notes_reset:
            draft.fields = updated_fields
            draft.version += 1
            draft.updated_at = occurred_at
            draft.last_saved_at = occurred_at

    if manual_evidence_ids:
        candidate.evidence_anchors = [
            evidence_row
            for evidence_row in candidate.evidence_anchors
            if str(evidence_row.id) not in manual_evidence_ids
        ]
        for evidence_row in manual_evidence_rows:
            db.delete(evidence_row)

    return changed_field_keys, sorted(manual_evidence_ids), notes_reset


def _next_pending_candidate_id(
    session: ReviewSessionModel,
    current_candidate_id: UUID,
) -> UUID | None:
    ordered_candidates = sorted(session.candidates, key=lambda candidate_row: candidate_row.order)
    current_index = next(
        (
            index
            for index, candidate_row in enumerate(ordered_candidates)
            if candidate_row.id == current_candidate_id
        ),
        None,
    )
    if current_index is None or len(ordered_candidates) <= 1:
        return None

    candidate_count = len(ordered_candidates)
    for offset in range(1, candidate_count):
        next_index = (current_index + offset) % candidate_count
        candidate_row = ordered_candidates[next_index]
        if (
            candidate_row.status == CurationCandidateStatus.PENDING
            and is_visible_candidate(candidate_row)
        ):
            return candidate_row.id

    return None

__all__ = [
    "create_manual_candidate",
    "bulk_accept_candidates",
    "decide_candidate",
    "delete_candidate",
    "update_candidate_draft",
    "update_session",
]
