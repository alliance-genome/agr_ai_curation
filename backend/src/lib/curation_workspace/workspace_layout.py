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
SUPPORTING_HIDDEN_WRITE_ERROR_DETAIL = (
    "This supporting reference record is kept out of the main review table and is read-only. "
    "It remains linked to visible records for submission checks."
)


LAYOUT_HIDDEN_REASON_HIDE_RULE = "hide_rule"
LAYOUT_HIDDEN_REASON_SUPPORTING = "supporting_reference"
LAYOUT_SUPPORTING_MANAGED_KEY = "layout_supporting_managed"
LAYOUT_SUPPORTING_DISPLAY_NAME_KEY = "layout_supporting_display_name"
LAYOUT_SUPPORTING_VALIDATION_SUMMARY_KEY = "layout_supporting_validation_summary"
BLOCKING_VALIDATION_STATUSES = frozenset(
    {"ambiguous", "not_found", "invalid_format", "conflict", "unresolved"}
)
BLOCKING_OBJECT_VALIDATION_STATES = frozenset({"blocked", "error"})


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


def is_supporting_layout_hidden(candidate: Any) -> bool:
    """True when the candidate was hidden solely as a clean supporting reference row.

    Clean supporting reference rows are excluded from visible progress and direct
    submission, but remain eligible to supply reference links when visible primary
    annotations are submitted.
    """

    metadata = getattr(candidate, "candidate_metadata", None)
    if not isinstance(metadata, Mapping):
        return False
    return (
        bool(metadata.get("layout_hidden", False))
        and metadata.get("layout_hidden_reason") == LAYOUT_HIDDEN_REASON_SUPPORTING
    )


def is_supporting_layout_managed(candidate: Any) -> bool:
    """True when this supporting candidate is managed by supporting-row layout visibility."""

    metadata = getattr(candidate, "candidate_metadata", None)
    if not isinstance(metadata, Mapping):
        return False
    return bool(metadata.get(LAYOUT_SUPPORTING_MANAGED_KEY, False))


def has_custom_flow_layout_state(
    session_row: ReviewSessionModel,
    candidates: Sequence[Any] | None = None,
) -> bool:
    """True when a session carries custom flow layout columns or non-supporting hidden rows.

    Default supporting-reference separation on built-in domain packs (``supporting_reference``
    hidden rows and ``layout_supporting_managed`` markers) is NOT custom flow layout state,
    so plain-flow session reuse and layout clearing do not mistake it for a custom
    ``curation_layout``.
    """

    if getattr(session_row, "workspace_layout", None) is not None:
        return True
    session_candidates = (
        list(getattr(session_row, "candidates", ()) or ())
        if candidates is None
        else candidates
    )
    is_generic_or_unknown = getattr(session_row, "adapter_key", None) in {None, "generic"}
    for candidate in session_candidates:
        if has_persisted_layout_hidden(candidate):
            if is_generic_or_unknown or not is_supporting_layout_hidden(candidate):
                return True
        elif is_generic_or_unknown and is_supporting_layout_managed(candidate):
            return True
    return False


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
        detail = (
            SUPPORTING_HIDDEN_WRITE_ERROR_DETAIL
            if is_supporting_layout_hidden(candidate)
            else LAYOUT_HIDDEN_WRITE_ERROR_DETAIL
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=detail,
        )


def hidden_records_payload(candidates: Sequence[CandidateModel]) -> list[CurationHiddenRecord]:
    """Serialize read-only hidden records for the workspace payload in candidate order."""

    ordered = sorted(candidates, key=lambda candidate: candidate.order)
    records: list[CurationHiddenRecord] = []
    for candidate in ordered:
        if not is_layout_hidden(candidate):
            continue
        meta = candidate.candidate_metadata if isinstance(candidate.candidate_metadata, Mapping) else {}
        raw_hidden_by = meta.get("layout_hidden_by")
        hidden_by = None
        if isinstance(raw_hidden_by, Mapping):
            field_label = str(raw_hidden_by.get("field_label") or "").strip()
            value = str(raw_hidden_by.get("value") or "").strip()
            if field_label and value:
                hidden_by = CurationLayoutHiddenBy(field_label=field_label, value=value)
        raw_validation_state = meta.get("validation_state")
        validation_state = (
            raw_validation_state.strip()
            if isinstance(raw_validation_state, str) and raw_validation_state.strip()
            else None
        )
        raw_validation_summary = meta.get(LAYOUT_SUPPORTING_VALIDATION_SUMMARY_KEY)
        validation_summary = (
            raw_validation_summary.strip()
            if isinstance(raw_validation_summary, str) and raw_validation_summary.strip()
            else None
        )
        records.append(
            CurationHiddenRecord(
                candidate_id=str(candidate.id),
                display_label=candidate.display_label,
                layout_hidden_by=hidden_by,
                envelope_id=candidate.envelope_id,
                envelope_revision=candidate.envelope_revision,
                validation_state=validation_state,
                validation_summary=validation_summary,
            )
        )
    return records


def recompute_session_visibility_and_validation_snapshot(
    db: Session,
    session_row: ReviewSessionModel,
    ordered_candidates: Sequence[CandidateModel],
    *,
    validated_at: datetime | None = None,
    preserve_current_candidate_if_visible: bool = False,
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
    if not (
        preserve_current_candidate_if_visible
        and session_row.current_candidate_id is not None
        and any(candidate.id == session_row.current_candidate_id for candidate in visible_candidates)
    ):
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


def _domain_pack_field_maps(
    domain_pack_id: str | None,
) -> tuple[
    Any | None,
    list[str],
    dict[str, str],
    dict[str, str],
    dict[str, Mapping[str, str]],
]:
    """Return (spec, top_level_paths, field_paths_by_ref, field_labels_by_ref, bool_labels_by_ref)."""

    if not domain_pack_id or domain_pack_id == "generic":
        return None, [], {}, {}, {}
    from src.lib.flows.curation_layout import domain_pack_curation_layout_spec
    from src.lib.flows.validation_attachments import domain_pack_validation_registries

    registry = domain_pack_validation_registries().get(domain_pack_id)
    if registry is None or registry.domain_pack is None:
        return None, [], {}, {}, {}
    spec = domain_pack_curation_layout_spec(registry.domain_pack)
    top_level_paths = [col.field_path for col in spec.columns]
    field_paths_by_ref = {col.ref: col.field_path for col in spec.columns}
    field_labels_by_ref = {col.ref: col.label for col in spec.columns}
    bool_labels_by_ref = {
        col.ref: col.boolean_value_labels
        for col in spec.columns
        if col.boolean_value_labels
    }
    return spec, top_level_paths, field_paths_by_ref, field_labels_by_ref, bool_labels_by_ref


def _candidate_object_type_and_role(candidate: CandidateModel) -> tuple[str | None, str | None]:
    meta = candidate.candidate_metadata if isinstance(candidate.candidate_metadata, Mapping) else {}
    row_meta = meta.get("review_row_metadata")
    obj_type = None
    obj_role = None
    raw_top_type = meta.get("object_type")
    if isinstance(raw_top_type, str) and raw_top_type.strip():
        obj_type = raw_top_type.strip()
    raw_top_role = meta.get("object_role")
    if isinstance(raw_top_role, str) and raw_top_role.strip():
        obj_role = raw_top_role.strip()
    if isinstance(row_meta, Mapping):
        if obj_type is None:
            raw_type = row_meta.get("object_type")
            if isinstance(raw_type, str) and raw_type.strip():
                obj_type = raw_type.strip()
        if obj_role is None:
            raw_role = row_meta.get("object_role")
            if isinstance(raw_role, str) and raw_role.strip():
                obj_role = raw_role.strip()
    return obj_type, obj_role


def _object_finding_summaries_for_envelope(envelope: Any) -> dict[str, str]:
    """Summarize open blocker/error/warning findings per stable object ID."""

    from src.lib.domain_packs.materialization import _object_id_by_ref
    from src.schemas.domain_envelope import ValidationFindingSeverity, ValidationFindingStatus

    object_id_by_ref = _object_id_by_ref(envelope)
    messages_by_object: dict[str, list[str]] = {}
    for finding in envelope.validation_findings:
        if finding.status is not ValidationFindingStatus.OPEN:
            continue
        if finding.severity not in {
            ValidationFindingSeverity.BLOCKER,
            ValidationFindingSeverity.ERROR,
            ValidationFindingSeverity.WARNING,
        }:
            continue
        object_ref = (
            finding.field_ref.object_ref
            if finding.field_ref is not None
            else finding.object_ref
        )
        if object_ref is None:
            continue
        object_id = object_id_by_ref.get(object_ref.ref_key())
        if not object_id:
            continue
        message = str(finding.message or "").strip()
        if message:
            bucket = messages_by_object.setdefault(object_id, [])
            if message not in bucket:
                bucket.append(message)
    return {obj_id: " ".join(messages) for obj_id, messages in messages_by_object.items()}


def _is_open_structural_finding(finding: Any) -> bool:
    from src.schemas.domain_envelope import ValidationFindingStatus

    if finding.status is not ValidationFindingStatus.OPEN:
        return False
    if finding.code == "domain_pack.required_field_missing":
        return True
    details = finding.details if isinstance(finding.details, Mapping) else {}
    validation_meta = details.get("validation_metadata")
    return (
        isinstance(validation_meta, Mapping)
        and validation_meta.get("validator_id") == "domain_pack.required_field_policy"
    )


def _merge_persisted_structural_findings(
    *,
    published_envelope: Any,
    persisted_envelope: Any,
) -> Any:
    """Preserve open structural findings from ``persisted_envelope`` onto ``published_envelope``."""

    from src.lib.domain_packs.materialization import _object_id_by_ref

    persisted_structural = [
        finding
        for finding in persisted_envelope.validation_findings
        if _is_open_structural_finding(finding)
    ]
    if not persisted_structural:
        return published_envelope

    published_id_by_ref = _object_id_by_ref(published_envelope)

    def _finding_dedupe_key(finding: Any) -> tuple[Any, ...] | None:
        object_ref = (
            finding.field_ref.object_ref
            if finding.field_ref is not None
            else finding.object_ref
        )
        if object_ref is None:
            return None
        object_id = published_id_by_ref.get(object_ref.ref_key())
        if not object_id:
            return None
        field_path = finding.field_ref.field_path if finding.field_ref is not None else None
        return (
            finding.code,
            object_id,
            field_path,
            finding.severity,
            str(finding.message or "").strip(),
        )

    existing_keys = {
        key
        for finding in published_envelope.validation_findings
        if (key := _finding_dedupe_key(finding)) is not None
    }
    extra_findings = []
    for finding in persisted_structural:
        key = _finding_dedupe_key(finding)
        if key is None or key in existing_keys:
            continue
        existing_keys.add(key)
        extra_findings.append(finding)

    if not extra_findings:
        return published_envelope
    return published_envelope.model_copy(
        update={
            "validation_findings": [
                *published_envelope.validation_findings,
                *extra_findings,
            ]
        }
    )


def _envelope_validation_details_for_json(
    db: Session,
    *,
    envelope_json: Any,
    document_id: Any = None,
    user_id: str | None = None,
) -> tuple[dict[str, str], dict[str, str], bool]:
    """Return ``(states_by_object, finding_summaries_by_object, authoritative_verified)``.

    When ``authoritative_verified`` is False (e.g., malformed envelope JSON, missing
    scope for a ``selected_projection``, or ``HistoryConflict``), callers must treat
    supporting references in that envelope as unverified and keep them visible in
    flow layouts rather than risking hiding a row with stale or unverified state.
    """

    from pydantic import ValidationError
    from src.lib.domain_packs.materialization import _validation_state_by_object
    from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
    from src.schemas.domain_envelope import DomainEnvelope

    try:
        envelope = DomainEnvelope.model_validate(envelope_json)
    except ValidationError:
        report_runtime_exception(
            sanitized_runtime_error(
                "Persisted domain envelope failed schema validation during supporting-row layout check."
            ),
            component="curation_workspace",
            operation="supporting_row_envelope_validation",
            fingerprint=("curation_workspace", "supporting_row_envelope_validation"),
            include_request=False,
        )
        return {}, {}, False

    persisted_envelope = envelope
    reference = envelope.metadata.get("selected_projection")
    if isinstance(reference, Mapping):
        history = envelope.metadata.get("validation_history") or {}
        history_session_id = history.get("session_id") if isinstance(history, Mapping) else None
        if not (user_id and document_id is not None and history_session_id):
            return {}, {}, False
        from src.lib.validation_history.projection import (
            read_published_projection_in_transaction,
        )
        from src.lib.validation_history.store import HistoryConflict, HistoryScope

        try:
            published_envelope, _ = read_published_projection_in_transaction(
                db,
                HistoryScope(str(user_id), str(document_id), str(history_session_id)),
                reference,
                current=True,
            )
        except HistoryConflict:
            return {}, {}, False
        envelope = _merge_persisted_structural_findings(
            published_envelope=published_envelope,
            persisted_envelope=persisted_envelope,
        )

    return (
        _validation_state_by_object(envelope),
        _object_finding_summaries_for_envelope(envelope),
        True,
    )


def _object_validation_states_for_envelope_json(
    db: Session,
    *,
    envelope_json: Any,
    document_id: Any = None,
    user_id: str | None = None,
) -> tuple[dict[str, str], bool]:
    """Return ``(states_by_object, authoritative_verified)`` for a DomainEnvelope."""

    states, _, verified = _envelope_validation_details_for_json(
        db,
        envelope_json=envelope_json,
        document_id=document_id,
        user_id=user_id,
    )
    return states, verified


def _candidate_has_blocking_validation_issue(
    candidate: CandidateModel,
    *,
    object_validation_states: Mapping[tuple[str, str], str] | None = None,
    verified_envelope_ids: frozenset[str] | set[str] = frozenset(),
    unverified_envelope_ids: frozenset[str] | set[str] = frozenset(),
) -> bool:
    """True when a candidate has a blocking finding or unverified authoritative state."""

    env_id = getattr(candidate, "envelope_id", None)
    if env_id is not None and str(env_id) in unverified_envelope_ids:
        return True

    latest_snap = _latest_snapshot_record(getattr(candidate, "validation_snapshots", None) or ())
    if latest_snap is not None:
        state_val = getattr(latest_snap.state, "value", latest_snap.state)
        if str(state_val or "").lower() == "failed":
            return True
        field_results = getattr(latest_snap, "field_results", None)
        if isinstance(field_results, Mapping):
            for entry in field_results.values():
                if not isinstance(entry, Mapping):
                    continue
                st = str(entry.get("status") or "").lower()
                if st in BLOCKING_VALIDATION_STATUSES:
                    return True
        summary = getattr(latest_snap, "summary", None)
        if isinstance(summary, Mapping):
            counts = summary.get("counts")
            if isinstance(counts, Mapping):
                for status_key in BLOCKING_VALIDATION_STATUSES:
                    raw_count = counts.get(status_key)
                    if isinstance(raw_count, int) and raw_count > 0:
                        return True

    obj_id = getattr(candidate, "object_id", None)
    if env_id is not None and str(env_id) in verified_envelope_ids:
        if (
            object_validation_states is None
            or obj_id is None
            or (str(env_id), str(obj_id)) not in object_validation_states
        ):
            # Candidate object is absent from its verified authoritative envelope:
            # treat as blocking (matching submission readiness) and never hide it.
            return True
        state = str(object_validation_states[(str(env_id), str(obj_id))] or "").lower()
        return state in BLOCKING_OBJECT_VALIDATION_STATES

    meta = candidate.candidate_metadata if isinstance(candidate.candidate_metadata, Mapping) else {}
    top_state = str(meta.get("validation_state") or "").lower()
    return top_state in BLOCKING_OBJECT_VALIDATION_STATES


def _is_supporting_candidate_for_spec(
    candidate: CandidateModel,
    spec: Any | None,
) -> tuple[bool, str | None]:
    if spec is None or not spec.has_supporting_rows:
        return False, None
    obj_type, obj_role = _candidate_object_type_and_role(candidate)
    if obj_type and obj_type in spec.supporting_object_types:
        return True, spec.supporting_display_names.get(obj_type, obj_type)
    if obj_role in {"validated_reference", "supporting_reference"}:
        return True, (
            spec.supporting_display_names.get(obj_type, obj_type)
            if obj_type
            else "Supporting reference"
        )
    return False, None


def sync_supporting_row_layout_visibility(
    db: Session,
    session_row: ReviewSessionModel,
    *,
    validated_at: datetime | None = None,
    write_session_snapshot: bool = True,
    always_recompute_session_snapshot: bool = False,
    user_id: str | None = None,
) -> bool:
    """Re-evaluate visibility for layout-managed supporting rows after revalidation.

    Never re-evaluates primary hide rules (which remain decided once at handoff) and
    never touches supporting rows from unconfigured source steps. Reveals a previously
    hidden supporting row if it gains a blocking validation issue, and re-hides a
    managed supporting row once its blocking issues clear.
    """

    if getattr(session_row, "adapter_key", None) in {None, "generic"}:
        return False
    candidates = list(getattr(session_row, "candidates", ()) or ())
    managed_supporting = [
        candidate
        for candidate in candidates
        if not is_record_retired(candidate)
        and (is_supporting_layout_managed(candidate) or is_supporting_layout_hidden(candidate))
    ]
    if not managed_supporting:
        return False

    ordered_candidates = sorted(candidates, key=lambda candidate: getattr(candidate, "order", 0))
    effective_user_id = user_id or getattr(session_row, "created_by_id", None)
    default_document_id = getattr(session_row, "document_id", None)

    envelope_rows_by_id: dict[str, Any] = {}
    missing_envelope_ids: set[str] = set()
    for candidate in managed_supporting:
        env_id = getattr(candidate, "envelope_id", None)
        if not env_id:
            continue
        env_key = str(env_id)
        if env_key in envelope_rows_by_id:
            continue
        loaded_env = getattr(candidate, "domain_envelope", None)
        if loaded_env is not None and hasattr(loaded_env, "envelope_json"):
            envelope_rows_by_id[env_key] = loaded_env
        else:
            missing_envelope_ids.add(env_key)

    if missing_envelope_ids and hasattr(db, "scalars"):
        fetched_rows = db.scalars(
            select(DomainEnvelopeModel).where(
                DomainEnvelopeModel.envelope_id.in_(sorted(missing_envelope_ids))
            )
        ).all()
        if isinstance(fetched_rows, Sequence):
            for env_row in fetched_rows:
                if getattr(env_row, "envelope_id", None) is not None and hasattr(
                    env_row, "envelope_json"
                ):
                    envelope_rows_by_id[str(env_row.envelope_id)] = env_row

    object_validation_states: dict[tuple[str, str], str] = {}
    object_finding_summaries: dict[tuple[str, str], str] = {}
    verified_envelope_ids: set[str] = set()
    unverified_envelope_ids: set[str] = set()
    for env_key, env_row in envelope_rows_by_id.items():
        states, summaries, verified = _envelope_validation_details_for_json(
            db,
            envelope_json=env_row.envelope_json,
            document_id=getattr(env_row, "document_id", None) or default_document_id,
            user_id=effective_user_id,
        )
        if not verified:
            unverified_envelope_ids.add(env_key)
            continue
        verified_envelope_ids.add(env_key)
        for obj_id, state in states.items():
            object_validation_states[(env_key, obj_id)] = state
        for obj_id, summary in summaries.items():
            object_finding_summaries[(env_key, obj_id)] = summary

    keep_supporting_separated = getattr(session_row, "flow_run_id", None) is None
    changed = False
    for candidate in managed_supporting:
        meta = dict(candidate.candidate_metadata or {})
        meta_updated = False
        env_id = getattr(candidate, "envelope_id", None)
        obj_id = getattr(candidate, "object_id", None)
        if (
            env_id is not None
            and obj_id is not None
            and (str(env_id), str(obj_id)) in object_validation_states
        ):
            fresh_state = object_validation_states[(str(env_id), str(obj_id))]
            if meta.get("validation_state") != fresh_state:
                meta["validation_state"] = fresh_state
                meta_updated = True
            fresh_summary = object_finding_summaries.get((str(env_id), str(obj_id)))
            if fresh_summary:
                if meta.get(LAYOUT_SUPPORTING_VALIDATION_SUMMARY_KEY) != fresh_summary:
                    meta[LAYOUT_SUPPORTING_VALIDATION_SUMMARY_KEY] = fresh_summary
                    meta_updated = True
            elif LAYOUT_SUPPORTING_VALIDATION_SUMMARY_KEY in meta:
                meta.pop(LAYOUT_SUPPORTING_VALIDATION_SUMMARY_KEY, None)
                meta_updated = True
        if not meta.get(LAYOUT_SUPPORTING_MANAGED_KEY):
            meta[LAYOUT_SUPPORTING_MANAGED_KEY] = True
            meta_updated = True

        if keep_supporting_separated:
            if not has_persisted_layout_hidden(candidate):
                display_name = (
                    meta.get(LAYOUT_SUPPORTING_DISPLAY_NAME_KEY)
                    or meta.get("object_type")
                    or "Supporting reference"
                )
                meta["layout_hidden"] = True
                meta["layout_hidden_reason"] = LAYOUT_HIDDEN_REASON_SUPPORTING
                meta["layout_hidden_by"] = {
                    "field_label": "Supporting reference",
                    "value": str(display_name),
                }
                candidate.candidate_metadata = meta
                db.add(candidate)
                changed = True
            elif meta_updated:
                candidate.candidate_metadata = meta
                db.add(candidate)
            continue

        has_blocker = _candidate_has_blocking_validation_issue(
            candidate,
            object_validation_states=object_validation_states,
            verified_envelope_ids=verified_envelope_ids,
            unverified_envelope_ids=unverified_envelope_ids,
        )
        was_supporting_hidden = is_supporting_layout_hidden(candidate)
        if has_blocker and was_supporting_hidden:
            meta.pop("layout_hidden", None)
            meta.pop("layout_hidden_reason", None)
            meta.pop("layout_hidden_by", None)
            candidate.candidate_metadata = meta
            db.add(candidate)
            changed = True
        elif not has_blocker and not has_persisted_layout_hidden(candidate):
            display_name = (
                meta.get(LAYOUT_SUPPORTING_DISPLAY_NAME_KEY)
                or meta.get("object_type")
                or "Supporting reference"
            )
            meta["layout_hidden"] = True
            meta["layout_hidden_reason"] = LAYOUT_HIDDEN_REASON_SUPPORTING
            meta["layout_hidden_by"] = {
                "field_label": "Supporting reference",
                "value": str(display_name),
            }
            candidate.candidate_metadata = meta
            db.add(candidate)
            changed = True
        elif meta_updated:
            candidate.candidate_metadata = meta
            db.add(candidate)

    if changed or (always_recompute_session_snapshot and write_session_snapshot):
        if write_session_snapshot:
            recompute_session_visibility_and_validation_snapshot(
                db,
                session_row,
                ordered_candidates,
                validated_at=validated_at,
                preserve_current_candidate_if_visible=True,
            )
            return True
        else:
            visible_candidates = [
                candidate for candidate in ordered_candidates if is_visible_candidate(candidate)
            ]
            _apply_candidate_progress_counts(session_row, visible_candidates)
            session_row.hidden_candidates = count_hidden_candidates(ordered_candidates)
            if session_row.current_candidate_id is None or not any(
                candidate.id == session_row.current_candidate_id for candidate in visible_candidates
            ):
                session_row.current_candidate_id = (
                    visible_candidates[0].id if visible_candidates else None
                )
            db.add(session_row)
    return changed


def apply_flow_curation_layout_to_session(
    db: Session,
    *,
    session_id: str | UUID,
    curation_layout: FlowCurationLayout | Mapping[str, Any] | None,
    extraction_results: Sequence[CurationExtractionResultRecord] = (),
) -> None:
    """Apply a Curation Handoff layout to one newly bootstrapped session in-transaction.

    Supports both ``generic`` (custom-profile) sessions and built-in domain-pack
    sessions (including custom clones using built-in schemas). Persists
    ``workspace_layout`` (when any source restricts or orders columns), hides clean
    supporting reference rows (keeping blocking supporting rows visible and preserving
    reference links on submit), marks hide-rule-matched primary rows with
    ``candidate_metadata["layout_hidden"] = True`` and ``layout_hidden_by``, shifts
    ``current_candidate_id`` to the first visible record, recounts progress and
    ``hidden_candidates``, and writes a visible-only session validation snapshot.
    Raises ``RuntimeError`` (aborting the caller's transaction) if source-step linkage
    or a configured step's pinned profile/pack cannot be resolved.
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
    if session_row is None:
        return

    is_generic_session = session_row.adapter_key == "generic"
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
    domain_pack_id_by_envelope: dict[str, str] = {}
    object_validation_states: dict[tuple[str, str], str] = {}
    verified_envelope_ids: set[str] = set()
    unverified_envelope_ids: set[str] = set()
    if envelope_ids:
        if is_generic_session:
            for env_id, source_extraction_result_id in db.execute(
                select(
                    DomainEnvelopeModel.envelope_id,
                    DomainEnvelopeModel.source_extraction_result_id,
                ).where(DomainEnvelopeModel.envelope_id.in_(envelope_ids))
            ).all():
                if source_extraction_result_id is not None:
                    source_result_id_by_envelope[str(env_id)] = str(source_extraction_result_id)
        else:
            session_owner = getattr(session_row, "created_by_id", None)
            session_doc_id = getattr(session_row, "document_id", None)
            for env_id, source_extraction_result_id, env_pack_key, env_json in db.execute(
                select(
                    DomainEnvelopeModel.envelope_id,
                    DomainEnvelopeModel.source_extraction_result_id,
                    DomainEnvelopeModel.domain_pack_key,
                    DomainEnvelopeModel.envelope_json,
                ).where(DomainEnvelopeModel.envelope_id.in_(envelope_ids))
            ).all():
                if source_extraction_result_id is not None:
                    source_result_id_by_envelope[str(env_id)] = str(source_extraction_result_id)
                if env_pack_key is not None:
                    domain_pack_id_by_envelope[str(env_id)] = str(env_pack_key)
                states, verified = _object_validation_states_for_envelope_json(
                    db,
                    envelope_json=env_json,
                    document_id=session_doc_id,
                    user_id=session_owner,
                )
                if not verified:
                    unverified_envelope_ids.add(str(env_id))
                else:
                    verified_envelope_ids.add(str(env_id))
                    for obj_id, state in states.items():
                        object_validation_states[(str(env_id), obj_id)] = state

    in_memory_records: dict[str, CurationExtractionResultRecord] = {
        str(record.extraction_result_id): record for record in extraction_results
    }
    needed_result_ids = {
        *source_result_id_by_envelope.values(),
        *(
            str(record.extraction_result_id)
            for record in extraction_results
            if record.adapter_key == session_row.adapter_key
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
    pack_id_by_step_id: dict[str, str] = {}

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
        if not is_generic_session and step_id not in pack_id_by_step_id:
            mem_meta = mem_row.metadata if mem_row is not None and isinstance(mem_row.metadata, Mapping) else {}
            db_meta = db_row.extraction_metadata if db_row is not None and isinstance(db_row.extraction_metadata, Mapping) else {}
            candidate_pack_id = db_meta.get("domain_pack_id") or mem_meta.get("domain_pack_id")
            if not candidate_pack_id:
                raw_receipt = receipt_by_step_id.get(step_id)
                if isinstance(raw_receipt, Mapping):
                    output_contract = raw_receipt.get("output_contract")
                    if isinstance(output_contract, Mapping):
                        domain_ref = output_contract.get("domain_extraction_ref")
                        if isinstance(domain_ref, Mapping):
                            candidate_pack_id = domain_ref.get("domain_pack_id")
            if isinstance(candidate_pack_id, str) and candidate_pack_id.strip():
                pack_id_by_step_id[step_id] = candidate_pack_id.strip()

    candidate_step_id: dict[UUID, str | None] = {}
    for candidate in ordered_candidates:
        step_id = None
        if candidate.envelope_id is not None:
            source_result_id = source_result_id_by_envelope.get(candidate.envelope_id)
            if source_result_id is not None:
                step_id = step_id_by_result_id.get(source_result_id)
            env_pack_id = domain_pack_id_by_envelope.get(candidate.envelope_id)
            if step_id and env_pack_id and step_id not in pack_id_by_step_id:
                pack_id_by_step_id[step_id] = env_pack_id
        if not is_generic_session and step_id and step_id not in pack_id_by_step_id:
            cand_meta = candidate.candidate_metadata if isinstance(candidate.candidate_metadata, Mapping) else {}
            cand_pack_id = cand_meta.get("domain_pack_id")
            if isinstance(cand_pack_id, str) and cand_pack_id.strip():
                pack_id_by_step_id[step_id] = cand_pack_id.strip()
        if layout_by_source_id and not step_id:
            raise RuntimeError(
                f"Curation layout could not link candidate {candidate.id} to its source flow step."
            )
        candidate_step_id[candidate.id] = step_id

    # Step order: extraction_results order first, then candidate order.
    session_step_ids: list[str] = []
    seen_step_ids: set[str] = set()
    for record in extraction_results:
        if record.adapter_key != session_row.adapter_key:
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

    # Resolve field maps per step; configured steps fail loudly if profile/pack is unavailable.
    top_level_paths_by_step: dict[str, list[str]] = {}
    field_paths_by_ref_by_step: dict[str, dict[str, str]] = {}
    field_labels_by_ref_by_step: dict[str, dict[str, str]] = {}
    bool_labels_by_ref_by_step: dict[str, dict[str, Mapping[str, str]]] = {}
    domain_spec_by_step: dict[str, Any | None] = {}
    step_ids_for_columns = session_step_ids or [source.source_node_id for source in layout.sources]
    for step_id in dict.fromkeys((*session_step_ids, *step_ids_for_columns)):
        is_configured = step_id in layout_by_source_id
        if is_generic_session:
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
        else:
            pack_id = pack_id_by_step_id.get(step_id)
            spec, top_paths, paths_by_ref, labels_by_ref, bool_labels_by_ref = _domain_pack_field_maps(
                pack_id
            )
            if spec is None:
                if is_configured:
                    raise RuntimeError(
                        f"Curation layout could not resolve the domain pack for source step '{step_id}'."
                    )
                continue
            domain_spec_by_step[step_id] = spec
            top_level_paths_by_step[step_id] = top_paths
            field_paths_by_ref_by_step[step_id] = paths_by_ref
            field_labels_by_ref_by_step[step_id] = labels_by_ref
            bool_labels_by_ref_by_step[step_id] = bool_labels_by_ref

    # Validate every configured step's field references against its resolved profile or pack.
    for step_id in step_ids_for_columns:
        source_spec = layout_by_source_id.get(step_id)
        if source_spec is None:
            continue
        paths_by_ref = field_paths_by_ref_by_step.get(step_id, {})
        if source_spec.visible_fields is not None:
            for ref in source_spec.visible_fields:
                if ref not in paths_by_ref:
                    raise RuntimeError(
                        f"Curation layout field '{ref}' is not in the schema for source step '{step_id}'."
                    )
        for rule in source_spec.hide_rules:
            if rule.field not in paths_by_ref:
                raise RuntimeError(
                    f"Curation layout hide rule field '{rule.field}' is not in the schema for source step '{step_id}'."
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
                step_columns = list(top_level_paths_by_step.get(step_id, ()))
                # For unconfigured built-in steps sharing this adapter, preserve any
                # supporting-row draft columns alongside primary pack columns.
                if not is_generic_session or step_id not in top_level_paths_by_step:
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

    # Evaluate supporting-row hiding & hide rules per source step.
    for candidate in ordered_candidates:
        step_id = candidate_step_id.get(candidate.id)
        meta = dict(candidate.candidate_metadata or {})
        meta.pop("layout_hidden", None)
        meta.pop("layout_hidden_reason", None)
        meta.pop("layout_hidden_by", None)
        meta.pop(LAYOUT_SUPPORTING_MANAGED_KEY, None)
        meta.pop(LAYOUT_SUPPORTING_DISPLAY_NAME_KEY, None)
        meta.pop(LAYOUT_SUPPORTING_VALIDATION_SUMMARY_KEY, None)
        source_spec = layout_by_source_id.get(step_id) if step_id else None
        if source_spec is not None:
            spec = domain_spec_by_step.get(step_id) if step_id else None
            is_supporting, supp_display = _is_supporting_candidate_for_spec(candidate, spec)
            if is_supporting:
                display_label = supp_display or "Supporting reference"
                meta[LAYOUT_SUPPORTING_MANAGED_KEY] = True
                meta[LAYOUT_SUPPORTING_DISPLAY_NAME_KEY] = display_label
                if not _candidate_has_blocking_validation_issue(
                    candidate,
                    object_validation_states=object_validation_states,
                    verified_envelope_ids=verified_envelope_ids,
                    unverified_envelope_ids=unverified_envelope_ids,
                ):
                    meta["layout_hidden"] = True
                    meta["layout_hidden_reason"] = LAYOUT_HIDDEN_REASON_SUPPORTING
                    meta["layout_hidden_by"] = {
                        "field_label": "Supporting reference",
                        "value": display_label,
                    }
            elif source_spec.hide_rules:
                draft_fields = candidate.draft.fields if candidate.draft is not None else ()
                matched = evaluate_hide_rules_for_candidate(
                    meta,
                    draft_fields,
                    source_spec.hide_rules,
                    field_paths_by_ref=field_paths_by_ref_by_step.get(step_id),
                    field_labels_by_ref=field_labels_by_ref_by_step.get(step_id),
                    boolean_value_labels_by_ref=bool_labels_by_ref_by_step.get(step_id),
                )
                if matched is not None:
                    meta["layout_hidden"] = True
                    meta["layout_hidden_reason"] = LAYOUT_HIDDEN_REASON_HIDE_RULE
                    meta["layout_hidden_by"] = matched
        if meta != (candidate.candidate_metadata or {}):
            candidate.candidate_metadata = meta
            db.add(candidate)

    recompute_session_visibility_and_validation_snapshot(db, session_row, ordered_candidates)
    db.flush()


def apply_default_supporting_row_layout_to_session(
    db: Session,
    *,
    session_id: str | UUID,
    preserve_partial_supporting_layout: bool = False,
) -> bool:
    """Apply default supporting-reference separation to a built-in pack session.

    Uses the domain pack's own object-role metadata (``domain_pack_curation_layout_spec``)
    so packs with explicit ``curatable_unit`` definitions separate supporting
    ``validated_reference`` / ``supporting_reference`` rows into supporting records,
    while packs without ``curatable_unit`` definitions (e.g. ``gene``) keep all primary
    rows visible.

    - Chat sessions (``flow_run_id is None``) always keep supporting rows separated into
      ``HiddenRecordsPanel`` and surface any unresolved validation status/summary there.
    - Flow/batch sessions (``flow_run_id is not None``) hide clean supporting rows and
      keep blocking/unverified supporting rows visible, matching
      ``apply_flow_curation_layout_to_session`` and ``sync_supporting_row_layout_visibility``.
    - Existing sessions carrying custom flow layout state (or, when
      ``preserve_partial_supporting_layout`` is True on replay, a mix of managed and
      unmanaged supporting rows from a mixed configured/unconfigured custom flow) are
      left untouched so direct document bootstrap never overwrites saved custom layout
      visibility decisions.
    """

    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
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
        return False
    if session_row.adapter_key in {None, "generic"}:
        return False

    ordered_candidates = sorted(session_row.candidates, key=lambda candidate: candidate.order)
    if not ordered_candidates:
        return False
    if has_custom_flow_layout_state(session_row, ordered_candidates):
        return False

    envelope_ids = sorted(
        {
            candidate.envelope_id
            for candidate in ordered_candidates
            if candidate.envelope_id is not None
        }
    )
    domain_pack_id_by_envelope: dict[str, str] = {}
    object_validation_states: dict[tuple[str, str], str] = {}
    object_finding_summaries: dict[tuple[str, str], str] = {}
    verified_envelope_ids: set[str] = set()
    unverified_envelope_ids: set[str] = set()
    if envelope_ids:
        session_owner = getattr(session_row, "created_by_id", None)
        session_doc_id = getattr(session_row, "document_id", None)
        for env_id, env_pack_key, env_json in db.execute(
            select(
                DomainEnvelopeModel.envelope_id,
                DomainEnvelopeModel.domain_pack_key,
                DomainEnvelopeModel.envelope_json,
            ).where(DomainEnvelopeModel.envelope_id.in_(envelope_ids))
        ).all():
            env_key = str(env_id)
            if env_pack_key is not None:
                domain_pack_id_by_envelope[env_key] = str(env_pack_key)
            states, summaries, verified = _envelope_validation_details_for_json(
                db,
                envelope_json=env_json,
                document_id=session_doc_id,
                user_id=session_owner,
            )
            if not verified:
                unverified_envelope_ids.add(env_key)
                continue
            verified_envelope_ids.add(env_key)
            for obj_id, state in states.items():
                object_validation_states[(env_key, obj_id)] = state
            for obj_id, summary in summaries.items():
                object_finding_summaries[(env_key, obj_id)] = summary

    spec_by_pack_id: dict[str, Any | None] = {}

    def _spec_for_candidate(candidate: CandidateModel) -> Any | None:
        if candidate.envelope_id is None:
            return None
        pack_id = domain_pack_id_by_envelope.get(str(candidate.envelope_id))
        if not pack_id:
            return None
        if pack_id not in spec_by_pack_id:
            spec, _, _, _, _ = _domain_pack_field_maps(pack_id)
            spec_by_pack_id[pack_id] = spec
        return spec_by_pack_id[pack_id]

    keep_supporting_separated = getattr(session_row, "flow_run_id", None) is None
    classified_candidates: list[tuple[CandidateModel, bool, str | None]] = []
    for candidate in ordered_candidates:
        if is_record_retired(candidate):
            continue
        spec = _spec_for_candidate(candidate)
        is_supporting, supp_display = _is_supporting_candidate_for_spec(candidate, spec)
        classified_candidates.append((candidate, is_supporting, supp_display))

    if not keep_supporting_separated and preserve_partial_supporting_layout:
        supporting_rows = [
            candidate
            for candidate, is_supporting, _ in classified_candidates
            if is_supporting
        ]
        if any(is_supporting_layout_managed(candidate) for candidate in supporting_rows) and any(
            not is_supporting_layout_managed(candidate) for candidate in supporting_rows
        ):
            return False

    changed = False
    for candidate, is_supporting, supp_display in classified_candidates:
        meta = dict(candidate.candidate_metadata or {})
        if is_supporting:
            display_label = supp_display or "Supporting reference"
            meta[LAYOUT_SUPPORTING_MANAGED_KEY] = True
            meta[LAYOUT_SUPPORTING_DISPLAY_NAME_KEY] = display_label
            env_id = getattr(candidate, "envelope_id", None)
            obj_id = getattr(candidate, "object_id", None)
            if (
                env_id is not None
                and obj_id is not None
                and (str(env_id), str(obj_id)) in object_validation_states
            ):
                meta["validation_state"] = object_validation_states[(str(env_id), str(obj_id))]
                summary = object_finding_summaries.get((str(env_id), str(obj_id)))
                if summary:
                    meta[LAYOUT_SUPPORTING_VALIDATION_SUMMARY_KEY] = summary
                else:
                    meta.pop(LAYOUT_SUPPORTING_VALIDATION_SUMMARY_KEY, None)
            should_hide = keep_supporting_separated or not _candidate_has_blocking_validation_issue(
                candidate,
                object_validation_states=object_validation_states,
                verified_envelope_ids=verified_envelope_ids,
                unverified_envelope_ids=unverified_envelope_ids,
            )
            if should_hide:
                meta["layout_hidden"] = True
                meta["layout_hidden_reason"] = LAYOUT_HIDDEN_REASON_SUPPORTING
                meta["layout_hidden_by"] = {
                    "field_label": "Supporting reference",
                    "value": display_label,
                }
            else:
                meta.pop("layout_hidden", None)
                meta.pop("layout_hidden_reason", None)
                meta.pop("layout_hidden_by", None)
        elif is_supporting_layout_managed(candidate) or is_supporting_layout_hidden(candidate):
            if is_supporting_layout_hidden(candidate):
                meta.pop("layout_hidden", None)
                meta.pop("layout_hidden_reason", None)
                meta.pop("layout_hidden_by", None)
            meta.pop(LAYOUT_SUPPORTING_MANAGED_KEY, None)
            meta.pop(LAYOUT_SUPPORTING_DISPLAY_NAME_KEY, None)
            meta.pop(LAYOUT_SUPPORTING_VALIDATION_SUMMARY_KEY, None)
        if meta != (candidate.candidate_metadata or {}):
            candidate.candidate_metadata = meta
            db.add(candidate)
            changed = True

    expected_hidden = count_hidden_candidates(ordered_candidates)
    if changed or int(session_row.hidden_candidates or 0) != expected_hidden:
        recompute_session_visibility_and_validation_snapshot(
            db,
            session_row,
            ordered_candidates,
            preserve_current_candidate_if_visible=True,
        )
        db.flush()
        return True
    return False


def clear_flow_curation_layout_from_session(
    db: Session,
    *,
    session_id: str | UUID,
    clear_supporting: bool = False,
) -> bool:
    """Clear stale custom flow Curation layout columns and hide-rule flags from a session.

    Preserves default supporting-reference separation on built-in domain-pack sessions
    unless ``clear_supporting`` is explicitly requested (e.g. an unconfigured built-in
    adapter group inside a flow with a custom ``curation_layout``). Returns ``True``
    when any layout state was cleared.
    """

    normalized_session_id = _safe_uuid(session_id)
    if normalized_session_id is None or not hasattr(db, "scalars"):
        return False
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
        return False

    ordered_candidates = sorted(session_row.candidates, key=lambda candidate: candidate.order)
    had_layout_state = has_custom_flow_layout_state(session_row, ordered_candidates) or (
        clear_supporting
        and any(
            has_persisted_layout_hidden(candidate) or is_supporting_layout_managed(candidate)
            for candidate in ordered_candidates
        )
    )
    if not had_layout_state:
        return False

    clear_all_layout_keys = clear_supporting or getattr(session_row, "adapter_key", None) in {
        None,
        "generic",
    }
    session_row.workspace_layout = None
    for candidate in ordered_candidates:
        meta = dict(candidate.candidate_metadata or {})
        if clear_all_layout_keys:
            keys_to_pop: tuple[str, ...] = (
                "layout_hidden",
                "layout_hidden_reason",
                "layout_hidden_by",
                LAYOUT_SUPPORTING_MANAGED_KEY,
                LAYOUT_SUPPORTING_DISPLAY_NAME_KEY,
                LAYOUT_SUPPORTING_VALIDATION_SUMMARY_KEY,
            )
        elif is_supporting_layout_hidden(candidate):
            keys_to_pop = ()
        else:
            keys_to_pop = (
                "layout_hidden",
                "layout_hidden_reason",
                "layout_hidden_by",
            )
        if any(key in meta for key in keys_to_pop):
            for key in keys_to_pop:
                meta.pop(key, None)
            candidate.candidate_metadata = meta
            db.add(candidate)

    recompute_session_visibility_and_validation_snapshot(db, session_row, ordered_candidates)
    db.flush()
    return True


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
