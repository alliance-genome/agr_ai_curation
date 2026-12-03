"""Shared visibility helpers, curator-only write guard, and handoff layout application."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from src.lib.curation_workspace.execution_contracts import resolve_receipt_profile
from src.lib.curation_workspace.models import (
    CurationCandidate as CandidateModel,
    CurationExtractionResultRecord as ExtractionResultModel,
    CurationReviewSession as ReviewSessionModel,
    DomainEnvelopeModel,
)
from src.lib.curation_workspace.session_common import _latest_snapshot_record, _normalize_uuid
from src.lib.curation_workspace.session_persistence import (
    _apply_candidate_progress_counts,
    _validation_snapshot_row,
)
from src.schemas.agent_execution_revision import AgentExecutionReceipt
from src.schemas.curation_workspace import (
    CurationExtractionResultRecord,
    CurationHiddenRecord,
    CurationLayoutHiddenBy,
)
from src.schemas.flows import FlowCurationLayout

LAYOUT_HIDDEN_WRITE_ERROR_DETAIL = (
    "This record is hidden by the flow's Curation window layout and is read-only. "
    "Update the layout on the Curation Handoff step to change what appears in future runs."
)


def is_record_retired(candidate: Any) -> bool:
    """True when the candidate has been retired from active review."""

    metadata = getattr(candidate, "candidate_metadata", None)
    if not isinstance(metadata, Mapping):
        return False
    return bool(metadata.get("record_retired", False))


def is_layout_hidden(candidate: Any) -> bool:
    """True when the candidate is hidden by layout (retired takes precedence)."""

    metadata = getattr(candidate, "candidate_metadata", None)
    if not isinstance(metadata, Mapping):
        return False
    if metadata.get("record_retired", False):
        return False
    return bool(metadata.get("layout_hidden", False))


def is_visible_candidate(candidate: Any) -> bool:
    """True when the candidate is neither retired nor hidden by layout."""

    return not is_record_retired(candidate) and not is_layout_hidden(candidate)


def count_hidden_candidates(candidates: Sequence[Any]) -> int:
    """Count non-retired candidates hidden by the session's Curation window layout."""

    return sum(1 for candidate in candidates if is_layout_hidden(candidate))


def require_visible_candidate_for_curator_write(candidate: Any) -> None:
    """Curator-only guard rejecting mutations on layout-hidden candidates with HTTP 409.

    Keep separate from ``require_active_candidate_for_write`` so supervisor review
    and "Revalidate all records" continue operating on hidden records unimpeded.
    """

    if is_layout_hidden(candidate):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=LAYOUT_HIDDEN_WRITE_ERROR_DETAIL,
        )


def hidden_records_payload(candidates: Sequence[CandidateModel]) -> list[CurationHiddenRecord]:
    """Serialize read-only hidden records for the workspace payload in candidate order."""

    ordered = sorted(candidates, key=lambda candidate: candidate.order)
    records: list[CurationHiddenRecord] = []
    for candidate in ordered:
        if not is_layout_hidden(candidate):
            continue
        raw_hidden_by = (candidate.candidate_metadata or {}).get("layout_hidden_by")
        hidden_by = None
        if isinstance(raw_hidden_by, Mapping):
            field_label = str(raw_hidden_by.get("field_label") or "").strip()
            value = str(raw_hidden_by.get("value") or "").strip()
            if field_label and value:
                hidden_by = CurationLayoutHiddenBy(field_label=field_label, value=value)
        records.append(
            CurationHiddenRecord(
                candidate_id=str(candidate.id),
                display_label=candidate.display_label,
                layout_hidden_by=hidden_by,
                envelope_id=candidate.envelope_id,
                envelope_revision=candidate.envelope_revision,
            )
        )
    return records


def _extract_step_id(metadata: Mapping[str, Any] | None) -> str | None:
    if not isinstance(metadata, Mapping):
        return None
    execution_context = metadata.get("execution_context")
    if not isinstance(execution_context, Mapping):
        return None
    step_id = execution_context.get("step_id")
    if isinstance(step_id, str) and step_id.strip():
        return step_id.strip()
    return None


def _safe_uuid(value: str | UUID | None) -> UUID | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (ValueError, TypeError):
        return None


def _profile_field_maps(
    db: Session,
    raw_receipt: Mapping[str, Any] | None,
) -> tuple[list[str], dict[str, str], dict[str, str]]:
    """Return (top_level_paths, field_paths_by_ref, field_labels_by_ref) for a profile receipt."""

    if not isinstance(raw_receipt, Mapping):
        return [], {}, {}
    try:
        receipt = AgentExecutionReceipt.model_validate(raw_receipt)
    except Exception:
        return [], {}, {}
    if receipt.output_contract.generic_profile_ref is None:
        return [], {}, {}
    try:
        profile = resolve_receipt_profile(db, receipt)
    except ValueError:
        return [], {}, {}
    if profile is None:
        return [], {}, {}

    from src.lib.flows.curation_layout import is_top_level_profile_path
    from src.lib.flows.profile_projection import profile_projection_fields

    top_level_paths: list[str] = []
    field_paths_by_ref: dict[str, str] = {}
    field_labels_by_ref: dict[str, str] = {}
    for field in profile_projection_fields(profile.contract):
        if not is_top_level_profile_path(field.profile_path):
            continue
        top_level_paths.append(field.profile_path)
        field_paths_by_ref[field.row_ref] = field.profile_path
        field_labels_by_ref[field.row_ref] = field.label
    return top_level_paths, field_paths_by_ref, field_labels_by_ref


def _candidate_draft_field_paths(candidate: CandidateModel) -> list[str]:
    if candidate.draft is None or not isinstance(candidate.draft.fields, list):
        return []
    ordered_fields = sorted(
        (field for field in candidate.draft.fields if isinstance(field, Mapping)),
        key=lambda field: int(field.get("order", 0)),
    )
    return [
        str(field["field_key"])
        for field in ordered_fields
        if isinstance(field.get("field_key"), str) and field["field_key"].strip()
    ]


def apply_flow_curation_layout_to_session(
    db: Session,
    *,
    session_id: str | UUID,
    curation_layout: FlowCurationLayout | Mapping[str, Any] | None,
    extraction_results: Sequence[CurationExtractionResultRecord] = (),
) -> None:
    """Apply a Curation Handoff layout to one newly bootstrapped session in-transaction.

    Only applies to ``generic`` (custom-profile) sessions. Persists ``workspace_layout``
    (when any source restricts or orders columns), marks matching candidates with
    ``candidate_metadata["layout_hidden"] = True`` and ``layout_hidden_by``, shifts
    ``current_candidate_id`` to the first visible record, recounts progress and
    ``hidden_candidates``, and writes a visible-only session validation snapshot.
    """

    if curation_layout is None:
        return

    from src.lib.flows.curation_layout import (
        evaluate_hide_rules_for_candidate,
        profile_path_from_field_ref,
    )

    layout = (
        curation_layout
        if isinstance(curation_layout, FlowCurationLayout)
        else FlowCurationLayout.model_validate(curation_layout)
    )
    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
    session_row = db.scalars(
        select(ReviewSessionModel)
        .where(ReviewSessionModel.id == normalized_session_id)
        .options(
            selectinload(ReviewSessionModel.candidates).selectinload(CandidateModel.draft),
            selectinload(ReviewSessionModel.candidates).selectinload(
                CandidateModel.validation_snapshots
            ),
            selectinload(ReviewSessionModel.validation_snapshots),
        )
        .execution_options(populate_existing=True)
    ).first()
    if session_row is None or session_row.adapter_key != "generic":
        return

    ordered_candidates = sorted(session_row.candidates, key=lambda candidate: candidate.order)

    # Canonical source-step link:
    # candidate.envelope_id -> DomainEnvelopeModel.source_extraction_result_id
    # -> ExtractionResultModel.extraction_metadata["execution_context"]["step_id"]
    envelope_ids = sorted(
        {
            candidate.envelope_id
            for candidate in ordered_candidates
            if candidate.envelope_id is not None
        }
    )
    source_result_id_by_envelope: dict[str, str] = {}
    if envelope_ids:
        for env_id, source_extraction_result_id in db.execute(
            select(
                DomainEnvelopeModel.envelope_id,
                DomainEnvelopeModel.source_extraction_result_id,
            ).where(DomainEnvelopeModel.envelope_id.in_(envelope_ids))
        ).all():
            if source_extraction_result_id is not None:
                source_result_id_by_envelope[str(env_id)] = str(source_extraction_result_id)

    in_memory_records: dict[str, CurationExtractionResultRecord] = {
        str(record.extraction_result_id): record for record in extraction_results
    }
    needed_result_ids = {
        *source_result_id_by_envelope.values(),
        *(
            str(record.extraction_result_id)
            for record in extraction_results
            if record.adapter_key == "generic"
        ),
    }
    needed_uuids = [uid for uid in (_safe_uuid(value) for value in needed_result_ids) if uid is not None]
    db_results_by_id: dict[str, ExtractionResultModel] = {}
    if needed_uuids:
        for row in db.scalars(
            select(ExtractionResultModel).where(ExtractionResultModel.id.in_(needed_uuids))
        ).all():
            db_results_by_id[str(row.id)] = row

    step_id_by_result_id: dict[str, str] = {}
    top_level_paths_by_step: dict[str, list[str]] = {}
    field_paths_by_ref_by_step: dict[str, dict[str, str]] = {}
    field_labels_by_ref_by_step: dict[str, dict[str, str]] = {}

    for result_id in needed_result_ids:
        db_row = db_results_by_id.get(result_id)
        mem_row = in_memory_records.get(result_id)
        step_id = _extract_step_id(db_row.extraction_metadata if db_row is not None else None)
        if step_id is None and mem_row is not None:
            step_id = _extract_step_id(mem_row.metadata)
        if step_id is None:
            continue
        step_id_by_result_id[result_id] = step_id
        if step_id not in top_level_paths_by_step:
            raw_receipt = db_row.execution_receipt if db_row is not None else None
            if raw_receipt is None and mem_row is not None and isinstance(mem_row.metadata, Mapping):
                raw_receipt = mem_row.metadata.get("execution_receipt")
            top_paths, paths_by_ref, labels_by_ref = _profile_field_maps(db, raw_receipt)
            if top_paths:
                top_level_paths_by_step[step_id] = top_paths
                field_paths_by_ref_by_step[step_id] = paths_by_ref
                field_labels_by_ref_by_step[step_id] = labels_by_ref

    candidate_step_id: dict[UUID, str | None] = {}
    for candidate in ordered_candidates:
        step_id = None
        if candidate.envelope_id is not None:
            source_result_id = source_result_id_by_envelope.get(candidate.envelope_id)
            if source_result_id is not None:
                step_id = step_id_by_result_id.get(source_result_id)
        candidate_step_id[candidate.id] = step_id

    # Step order: extraction_results order first, then candidate order.
    session_step_ids: list[str] = []
    seen_step_ids: set[str] = set()
    for record in extraction_results:
        if record.adapter_key != "generic":
            continue
        step_id = step_id_by_result_id.get(str(record.extraction_result_id))
        if step_id and step_id not in seen_step_ids:
            seen_step_ids.add(step_id)
            session_step_ids.append(step_id)
    for candidate in ordered_candidates:
        step_id = candidate_step_id.get(candidate.id)
        if step_id and step_id not in seen_step_ids:
            seen_step_ids.add(step_id)
            session_step_ids.append(step_id)

    layout_by_source_id = {source.source_node_id: source for source in layout.sources}

    # Resolve column layout if any source in this session specifies visible_fields.
    step_ids_for_columns = session_step_ids or [source.source_node_id for source in layout.sources]
    has_column_selection = any(
        step_id in layout_by_source_id and layout_by_source_id[step_id].visible_fields is not None
        for step_id in step_ids_for_columns
    )
    if has_column_selection:
        resolved_columns: list[str] = []
        seen_columns: set[str] = set()
        for step_id in step_ids_for_columns:
            source_spec = layout_by_source_id.get(step_id)
            if source_spec is not None and source_spec.visible_fields is not None:
                paths_by_ref = field_paths_by_ref_by_step.get(step_id, {})
                step_columns = [
                    path
                    for ref in source_spec.visible_fields
                    if (path := paths_by_ref.get(ref) or profile_path_from_field_ref(ref))
                ]
            else:
                step_columns = list(top_level_paths_by_step.get(step_id, ()))
                if not step_columns:
                    for candidate in ordered_candidates:
                        if candidate_step_id.get(candidate.id) == step_id:
                            step_columns.extend(_candidate_draft_field_paths(candidate))
            for col in step_columns:
                if col not in seen_columns:
                    seen_columns.add(col)
                    resolved_columns.append(col)
        session_row.workspace_layout = {"columns": resolved_columns}
    else:
        session_row.workspace_layout = None

    # Evaluate hide rules per source step (decided once at handoff, never re-evaluated).
    for candidate in ordered_candidates:
        step_id = candidate_step_id.get(candidate.id)
        if not step_id:
            continue
        source_spec = layout_by_source_id.get(step_id)
        if source_spec is None or not source_spec.hide_rules:
            continue
        draft_fields = candidate.draft.fields if candidate.draft is not None else ()
        matched = evaluate_hide_rules_for_candidate(
            candidate.candidate_metadata,
            draft_fields,
            source_spec.hide_rules,
            field_paths_by_ref=field_paths_by_ref_by_step.get(step_id),
            field_labels_by_ref=field_labels_by_ref_by_step.get(step_id),
        )
        if matched is not None:
            candidate.candidate_metadata = {
                **dict(candidate.candidate_metadata or {}),
                "layout_hidden": True,
                "layout_hidden_by": matched,
            }
            db.add(candidate)

    # Recount visible progress, hidden_candidates, and move current_candidate_id to first visible.
    visible_candidates = [
        candidate for candidate in ordered_candidates if is_visible_candidate(candidate)
    ]
    _apply_candidate_progress_counts(session_row, visible_candidates)
    session_row.hidden_candidates = count_hidden_candidates(ordered_candidates)
    session_row.current_candidate_id = visible_candidates[0].id if visible_candidates else None

    # Write a visible-only session validation snapshot so session inventory counts exclude hidden records.
    from src.lib.curation_workspace.session_serializers import _validation_snapshot
    from src.lib.curation_workspace.session_validation_service import (
        _aggregate_session_validation_snapshot,
    )

    visible_candidate_snapshots = []
    for candidate in visible_candidates:
        latest_snap = _latest_snapshot_record(candidate.validation_snapshots)
        if latest_snap is not None:
            visible_candidate_snapshots.append(_validation_snapshot(latest_snap))

    latest_session_snap = _latest_snapshot_record(
        [snap for snap in session_row.validation_snapshots if snap.candidate_id is None]
    )
    validated_at = datetime.now(timezone.utc)
    if latest_session_snap is not None:
        prev_ts = latest_session_snap.completed_at or latest_session_snap.requested_at
        if prev_ts is not None and validated_at <= prev_ts:
            validated_at = prev_ts + timedelta(microseconds=1)

    session_snapshot_input = _aggregate_session_validation_snapshot(
        session_row=session_row,
        candidate_validations=visible_candidate_snapshots,
        validated_at=validated_at,
    )
    session_snapshot_row = _validation_snapshot_row(
        session_row=session_row,
        candidate_id=None,
        snapshot=session_snapshot_input,
    )
    if isinstance(session_row.validation_snapshots, list):
        session_row.validation_snapshots.append(session_snapshot_row)
    db.add(session_snapshot_row)
    db.add(session_row)
    db.flush()
