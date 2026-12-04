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


def has_persisted_layout_hidden(candidate: Any) -> bool:
    """True when the candidate carries the persisted layout_hidden flag (even if retired)."""

    metadata = getattr(candidate, "candidate_metadata", None)
    if not isinstance(metadata, Mapping):
        return False
    return bool(metadata.get("layout_hidden", False))


def is_layout_hidden(candidate: Any) -> bool:
    """True when the candidate is actively hidden by layout (retired takes display precedence)."""

    if is_record_retired(candidate):
        return False
    return has_persisted_layout_hidden(candidate)


def is_visible_candidate(candidate: Any) -> bool:
    """True when the candidate is neither retired nor hidden by layout."""

    return not is_record_retired(candidate) and not has_persisted_layout_hidden(candidate)


def count_hidden_candidates(candidates: Sequence[Any]) -> int:
    """Count non-retired candidates hidden by the session's Curation window layout."""

    return sum(1 for candidate in candidates if is_layout_hidden(candidate))


def require_visible_candidate_for_curator_write(candidate: Any) -> None:
    """Curator-only guard rejecting mutations on layout-hidden candidates with HTTP 409.

    Checks the raw persisted ``layout_hidden`` flag so a supervisor-retired hidden
    record cannot be deleted or mutated by a curator and lose its hidden flag on
    subsequent restoration. Keep separate from ``require_active_candidate_for_write``
    so supervisor review, Revalidate all records, and explicit restore remain unaffected.
    """

    if has_persisted_layout_hidden(candidate):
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


def recompute_session_visibility_and_validation_snapshot(
    db: Session,
    session_row: ReviewSessionModel,
    ordered_candidates: Sequence[CandidateModel],
    *,
    validated_at: datetime | None = None,
) -> None:
    """Recount visible progress, hidden_candidates, starting candidate, and session snapshot."""

    from src.lib.curation_workspace.session_serializers import _validation_snapshot
    from src.lib.curation_workspace.session_validation_service import (
        _aggregate_session_validation_snapshot,
    )

    visible_candidates = [
        candidate for candidate in ordered_candidates if is_visible_candidate(candidate)
    ]
    _apply_candidate_progress_counts(session_row, visible_candidates)
    session_row.hidden_candidates = count_hidden_candidates(ordered_candidates)
    session_row.current_candidate_id = visible_candidates[0].id if visible_candidates else None

    visible_candidate_snapshots = []
    for candidate in visible_candidates:
        latest_snap = _latest_snapshot_record(candidate.validation_snapshots)
        if latest_snap is not None:
            visible_candidate_snapshots.append(_validation_snapshot(latest_snap))

    latest_session_snap = _latest_snapshot_record(
        [snap for snap in session_row.validation_snapshots if snap.candidate_id is None]
    )
    resolved_validated_at = validated_at or datetime.now(timezone.utc)
    if latest_session_snap is not None:
        prev_ts = latest_session_snap.completed_at or latest_session_snap.requested_at
        if prev_ts is not None and resolved_validated_at <= prev_ts:
            resolved_validated_at = prev_ts + timedelta(microseconds=1)

    session_snapshot_input = _aggregate_session_validation_snapshot(
        session_row=session_row,
        candidate_validations=visible_candidate_snapshots,
        validated_at=resolved_validated_at,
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
    *,
    strict: bool,
    step_id: str,
) -> tuple[bool, list[str], dict[str, str], dict[str, str]]:
    """Return (resolved, top_level_paths, field_paths_by_ref, field_labels_by_ref).

    When ``strict`` is True (for a source step configured in ``curation_layout``),
    missing or unresolvable pinned profiles raise ``RuntimeError`` rather than
    silently degrading.
    """

    if not isinstance(raw_receipt, Mapping):
        if strict:
            raise RuntimeError(
                f"Curation layout could not resolve the pinned profile for source step '{step_id}': "
                "missing execution receipt."
            )
        return False, [], {}, {}
    try:
        receipt = AgentExecutionReceipt.model_validate(raw_receipt)
    except Exception as exc:
        if strict:
            raise RuntimeError(
                f"Curation layout could not resolve the pinned profile for source step '{step_id}': "
                "invalid execution receipt."
            ) from exc
        return False, [], {}, {}
    if receipt.output_contract.generic_profile_ref is None:
        if strict:
            raise RuntimeError(
                f"Curation layout could not resolve the pinned profile for source step '{step_id}': "
                "source step has no pinned custom profile."
            )
        return False, [], {}, {}
    try:
        profile = resolve_receipt_profile(db, receipt)
    except ValueError as exc:
        if strict:
            raise RuntimeError(
                f"Curation layout could not resolve the pinned profile for source step '{step_id}'."
            ) from exc
        return False, [], {}, {}
    if profile is None:
        if strict:
            raise RuntimeError(
                f"Curation layout could not resolve the pinned profile for source step '{step_id}'."
            )
        return False, [], {}, {}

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
    return True, top_level_paths, field_paths_by_ref, field_labels_by_ref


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
    Raises ``RuntimeError`` (aborting the caller's transaction) if source-step linkage
    or a configured step's pinned profile cannot be resolved.
    """

    if curation_layout is None:
        return

    from src.lib.flows.curation_layout import evaluate_hide_rules_for_candidate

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
    layout_by_source_id = {source.source_node_id: source for source in layout.sources}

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
    receipt_by_step_id: dict[str, Mapping[str, Any] | None] = {}

    for result_id in needed_result_ids:
        db_row = db_results_by_id.get(result_id)
        mem_row = in_memory_records.get(result_id)
        step_id = _extract_step_id(db_row.extraction_metadata if db_row is not None else None)
        if step_id is None and mem_row is not None:
            step_id = _extract_step_id(mem_row.metadata)
        if step_id is None:
            continue
        step_id_by_result_id[result_id] = step_id
        if step_id not in receipt_by_step_id or receipt_by_step_id[step_id] is None:
            raw_receipt = db_row.execution_receipt if db_row is not None else None
            if raw_receipt is None and mem_row is not None and isinstance(mem_row.metadata, Mapping):
                raw_receipt = mem_row.metadata.get("execution_receipt")
            receipt_by_step_id[step_id] = raw_receipt

    candidate_step_id: dict[UUID, str | None] = {}
    for candidate in ordered_candidates:
        step_id = None
        if candidate.envelope_id is not None:
            source_result_id = source_result_id_by_envelope.get(candidate.envelope_id)
            if source_result_id is not None:
                step_id = step_id_by_result_id.get(source_result_id)
        if layout_by_source_id and not step_id:
            raise RuntimeError(
                f"Curation layout could not link candidate {candidate.id} to its source flow step."
            )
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

    # Resolve pinned profile maps; configured steps fail loudly if profile is unavailable.
    top_level_paths_by_step: dict[str, list[str]] = {}
    field_paths_by_ref_by_step: dict[str, dict[str, str]] = {}
    field_labels_by_ref_by_step: dict[str, dict[str, str]] = {}
    step_ids_for_columns = session_step_ids or [source.source_node_id for source in layout.sources]
    for step_id in dict.fromkeys((*session_step_ids, *step_ids_for_columns)):
        is_configured = step_id in layout_by_source_id
        resolved, top_paths, paths_by_ref, labels_by_ref = _profile_field_maps(
            db,
            receipt_by_step_id.get(step_id),
            strict=is_configured,
            step_id=step_id,
        )
        if resolved:
            top_level_paths_by_step[step_id] = top_paths
            field_paths_by_ref_by_step[step_id] = paths_by_ref
            field_labels_by_ref_by_step[step_id] = labels_by_ref

    # Validate every configured step's field references against its resolved pinned profile.
    for step_id in step_ids_for_columns:
        source_spec = layout_by_source_id.get(step_id)
        if source_spec is None:
            continue
        paths_by_ref = field_paths_by_ref_by_step.get(step_id, {})
        if source_spec.visible_fields is not None:
            for ref in source_spec.visible_fields:
                if ref not in paths_by_ref:
                    raise RuntimeError(
                        f"Curation layout field '{ref}' is not in the pinned profile for source step '{step_id}'."
                    )
        for rule in source_spec.hide_rules:
            if rule.field not in paths_by_ref:
                raise RuntimeError(
                    f"Curation layout hide rule field '{rule.field}' is not in the pinned profile for source step '{step_id}'."
                )

    # Resolve column layout if any source in this session specifies visible_fields.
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
                paths_by_ref = field_paths_by_ref_by_step[step_id]
                step_columns = [paths_by_ref[ref] for ref in source_spec.visible_fields]
            else:
                if step_id in top_level_paths_by_step:
                    step_columns = list(top_level_paths_by_step[step_id])
                else:
                    step_columns = []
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
        meta = dict(candidate.candidate_metadata or {})
        meta.pop("layout_hidden", None)
        meta.pop("layout_hidden_by", None)
        source_spec = layout_by_source_id.get(step_id) if step_id else None
        if source_spec is not None and source_spec.hide_rules:
            draft_fields = candidate.draft.fields if candidate.draft is not None else ()
            matched = evaluate_hide_rules_for_candidate(
                meta,
                draft_fields,
                source_spec.hide_rules,
                field_paths_by_ref=field_paths_by_ref_by_step.get(step_id),
                field_labels_by_ref=field_labels_by_ref_by_step.get(step_id),
            )
            if matched is not None:
                meta["layout_hidden"] = True
                meta["layout_hidden_by"] = matched
        if meta != (candidate.candidate_metadata or {}):
            candidate.candidate_metadata = meta
            db.add(candidate)

    recompute_session_visibility_and_validation_snapshot(db, session_row, ordered_candidates)
    db.flush()


def clear_flow_curation_layout_from_session(
    db: Session,
    *,
    session_id: str | UUID,
) -> None:
    """Clear any stale flow Curation layout and hidden flags from a handoff session."""

    normalized_session_id = _safe_uuid(session_id)
    if normalized_session_id is None or not hasattr(db, "scalars"):
        return
    session_row = db.scalars(
        select(ReviewSessionModel)
        .where(ReviewSessionModel.id == normalized_session_id)
        .options(
            selectinload(ReviewSessionModel.candidates).selectinload(
                CandidateModel.validation_snapshots
            ),
            selectinload(ReviewSessionModel.validation_snapshots),
        )
        .execution_options(populate_existing=True)
    ).first()
    if session_row is None:
        return

    ordered_candidates = sorted(session_row.candidates, key=lambda candidate: candidate.order)
    had_layout_state = (
        session_row.workspace_layout is not None
        or int(session_row.hidden_candidates or 0) > 0
        or any(has_persisted_layout_hidden(candidate) for candidate in ordered_candidates)
    )
    if not had_layout_state:
        return

    session_row.workspace_layout = None
    for candidate in ordered_candidates:
        meta = dict(candidate.candidate_metadata or {})
        if "layout_hidden" in meta or "layout_hidden_by" in meta:
            meta.pop("layout_hidden", None)
            meta.pop("layout_hidden_by", None)
            candidate.candidate_metadata = meta
            db.add(candidate)

    recompute_session_visibility_and_validation_snapshot(db, session_row, ordered_candidates)
    db.flush()


def require_visible_envelope_object_for_curator_write(
    db: Session,
    *,
    envelope_id: str,
    target_obj: Any,
    lock_envelope: bool = False,
) -> None:
    """Block curator writes/retirement on any session candidate hidden by layout."""

    object_ids = [
        value
        for value in (
            getattr(target_obj, "object_id", None),
            getattr(target_obj, "pending_ref_id", None),
        )
        if value is not None
    ]
    if not object_ids:
        return

    env_stmt = select(DomainEnvelopeModel).where(DomainEnvelopeModel.envelope_id == envelope_id)
    if lock_envelope:
        env_stmt = env_stmt.with_for_update()
    env_row = db.scalars(env_stmt).first()
    if env_row is None or env_row.session_id is None:
        return

    matching_candidates = list(
        db.scalars(
            select(CandidateModel).where(
                CandidateModel.session_id == env_row.session_id,
                CandidateModel.envelope_id == env_row.envelope_id,
                CandidateModel.object_id.in_(object_ids),
            )
        )
    )
    for candidate in matching_candidates:
        require_visible_candidate_for_curator_write(candidate)
