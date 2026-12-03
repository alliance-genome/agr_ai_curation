"""Curator history, explicit retirement, and explicit restoration for extraction records."""
from sqlalchemy import select
from src.lib.validation_history import store
from src.lib.validation_history.episodes import latest_effective_episode
from src.lib.validation_history.record_lifecycle import active_records, retired_records
from src.models.sql.validation_history import ValidationArtifact, ValidationFact
from src.schemas.domain_envelope import DomainEnvelope
from .models import DomainEnvelopeModel
from .session_ownership import envelope_visible_to, load_session_for_system


def binding(db, envelope_id, owner_id):
    row = db.get(DomainEnvelopeModel, envelope_id)
    if row is None or not envelope_visible_to(db, envelope_id, owner_id):
        raise store.HistoryAccessError("Workspace envelope unavailable")
    envelope = DomainEnvelope.model_validate(row.envelope_json)
    ref = envelope.metadata.get("validation_history")
    if ref is None:
        raise store.HistoryConflict("Envelope has no review history")
    scope = store.HistoryScope(owner_id, str(row.document_id) if row.document_id else None, ref["session_id"])
    store._artifact(db, ref["artifact_id"], scope)
    return row, envelope, scope, ref["artifact_id"]


def listing(db, session_id):
    result = []
    for row in db.scalars(select(DomainEnvelopeModel).where(DomainEnvelopeModel.session_id == session_id)):
        ref = row.envelope_json.get("metadata", {}).get("validation_history")
        if ref is not None:
            result.extend({**record, "envelope_id": row.envelope_id}
                          for record in retired_records(db, ref["artifact_id"]))
    return result


def retirable_listing(db, session_id):
    """Active extracted records in this session that have a saved review plan and can be retired."""
    result = []
    for row in db.scalars(select(DomainEnvelopeModel).where(DomainEnvelopeModel.session_id == session_id)):
        ref = row.envelope_json.get("metadata", {}).get("validation_history")
        if ref is None:
            continue
        artifact_id = ref["artifact_id"]
        artifact = db.get(ValidationArtifact, artifact_id)
        if artifact is None or artifact.subject_kind == "curator_authored":
            continue
        episode = latest_effective_episode(db, artifact_id)
        if episode is None:
            continue
        plan_id = db.scalar(select(ValidationFact.id).where(
            ValidationFact.artifact_id == artifact_id,
            ValidationFact.parent_id == episode.id,
            ValidationFact.kind == "review_chat_plan"))
        if plan_id is None:
            continue
        for record in active_records(db, artifact_id):
            result.append({
                "envelope_id": row.envelope_id,
                "object_id": record["object_id"],
                "target_id": record["target_id"],
                "version": record["version"],
                "review": record["review"],
            })
    return result


def _display_label_for_object(domain_pack_id, obj):
    from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
    from src.lib.domain_packs.materialization import object_display_label, stable_object_id

    pack = resolve_curation_domain_pack_by_id(domain_pack_id)
    if pack is not None:
        try:
            label = object_display_label(pack.metadata, obj)
            if label:
                return label
        except Exception:
            pass
    return stable_object_id(obj) or obj.object_id or obj.pending_ref_id or "Record"


def pre_prep_records_for_extraction_results(db, extraction_results, *, owner_id):
    """Collect pending retirable records and retired records for chat_review results before prep."""
    from uuid import UUID
    from src.lib.validation_history import projection, selections

    pending_records = []
    retired_items = []
    seen_envelopes = set()
    for extraction_result in extraction_results:
        chat_review = (extraction_result.metadata or {}).get("chat_review")
        if not isinstance(chat_review, dict):
            continue
        artifact_id = chat_review.get("artifact_id")
        history_scope_id = chat_review.get("history_scope_id")
        if not artifact_id or not history_scope_id:
            continue

        row = None
        try:
            doc_uuid = UUID(str(extraction_result.document_id)) if extraction_result.document_id else None
        except ValueError:
            doc_uuid = None
        if doc_uuid is not None:
            row = db.scalar(
                select(DomainEnvelopeModel).where(
                    DomainEnvelopeModel.document_id == doc_uuid,
                    DomainEnvelopeModel.source_extraction_result_id == str(extraction_result.extraction_result_id),
                )
            )
        if row is None:
            payload_envelope_id = (extraction_result.payload_json or {}).get("envelope_id")
            if isinstance(payload_envelope_id, str) and payload_envelope_id:
                row = db.get(DomainEnvelopeModel, payload_envelope_id)
        if row is None or row.envelope_id in seen_envelopes:
            continue
        if not envelope_visible_to(db, row.envelope_id, owner_id):
            continue
        seen_envelopes.add(row.envelope_id)

        artifact = db.get(ValidationArtifact, artifact_id)
        if artifact is None or artifact.subject_kind == "curator_authored":
            continue
        scope = store.HistoryScope(
            owner_id,
            str(row.document_id) if row.document_id else None,
            history_scope_id,
        )
        try:
            store._artifact(db, artifact_id, scope)
        except store.HistoryAccessError:
            continue
        episode = latest_effective_episode(db, artifact_id)
        if episode is None:
            continue
        plan_id = db.scalar(select(ValidationFact.id).where(
            ValidationFact.artifact_id == artifact_id,
            ValidationFact.parent_id == episode.id,
            ValidationFact.kind == "review_chat_plan"))
        if plan_id is None:
            continue

        envelope = DomainEnvelope.model_validate(row.envelope_json)
        manifest = selections.manifest_in_transaction(db, scope, artifact_id, episode_id=episode.id)
        objects_by_target = {
            obj.metadata["validation_history"]["target_id"]: obj
            for obj in envelope.extracted_objects
            if "validation_history" in obj.metadata and "target_id" in obj.metadata["validation_history"]
        }
        pending_target_ids = projection.pending_records_in_transaction(
            db, artifact_id, manifest, objects_by_target,
        )
        for record in active_records(db, artifact_id):
            target_id = record["target_id"]
            if target_id not in pending_target_ids:
                continue
            obj = objects_by_target.get(target_id)
            label = _display_label_for_object(envelope.domain_pack_id, obj) if obj is not None else record["object_id"]
            reason = record.get("reason")
            if not reason:
                for blocker in manifest["blockers"]:
                    blocker_target = blocker.get("target_id")
                    if blocker_target is not None and target_id in store._target_lineage(db, artifact_id, blocker_target):
                        unit_reason = store._current(db, artifact_id, blocker_target).get("reason")
                        if unit_reason:
                            reason = unit_reason
                            break
            pending_records.append({
                "envelope_id": row.envelope_id,
                "object_id": record["object_id"],
                "target_id": target_id,
                "version": record["version"],
                "label": label,
                "review": record["review"],
                "reason": reason,
                "adapter_key": extraction_result.adapter_key or row.adapter_key,
            })

        for record in retired_records(db, artifact_id):
            retired_items.append({**record, "envelope_id": row.envelope_id})

    return pending_records, retired_items


def detail(db, envelope_id, *, owner_id, fact_id, sha256, offset):
    from src.lib.validation_review.reads import exact_fact_page
    from src.lib.validation_review.policy import ReviewLimits
    _, _, _, artifact_id = binding(db, envelope_id, owner_id)
    fact = store._fact(db, artifact_id, fact_id)
    return exact_fact_page(db, fact, sha256=sha256, offset=offset, limit=ReviewLimits.configured().packet_bytes)


def _run_curator_lifecycle(envelope_id, *, owner_id, groups, arguments, missing_episode_detail):
    from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest
    from src.lib.validation_review.decisions import ReviewContext
    from src.lib.validation_review.validator_adapter import ValidatorAdapter
    with store.SessionLocal() as db:
        _, _, scope, artifact_id = binding(db, envelope_id, owner_id)
        episode = latest_effective_episode(db, artifact_id)
        if episode is None:
            raise store.HistoryConflict(missing_episode_detail)
        plan = db.scalar(select(ValidationFact).where(ValidationFact.artifact_id == artifact_id,
            ValidationFact.parent_id == episode.id, ValidationFact.kind == "review_chat_plan"))
        if plan is None:
            raise store.HistoryConflict("Review plan unavailable")
        episode_id, plan_id = episode.id, plan.id

    def checkpoint():
        with store.SessionLocal() as db:
            row, envelope, _, _ = binding(db, envelope_id, owner_id)
            envelope.metadata["review_episode_id"] = episode_id
            return DomainEnvelopeCheckpointRequest(project_key=row.project_key, envelope=envelope,
                expected_revision=row.revision, document_id=row.document_id, session_id=row.session_id,
                flow_run_id=row.flow_run_id, authenticated_groups=groups, curator_authority_groups=groups,
                object_model_ref_json=dict(row.object_model_ref_json), model_field_ref_json=dict(row.model_field_ref_json))
    adapter = ValidatorAdapter(scope, artifact_id, episode_id, plan_id, authenticated_groups=groups)
    return adapter._select_source(ReviewContext(scope, episode_id, owner_id, actor_type="curator"), checkpoint, arguments)


def restore(envelope_id, *, owner_id, request, groups):
    return _run_curator_lifecycle(
        envelope_id,
        owner_id=owner_id,
        groups=groups,
        missing_episode_detail="Restoration requires a saved review plan",
        arguments={"operation_id": str(request.request_id), "restore_target_id": str(request.target_id),
                   "expected_version": request.expected_version, "reason": request.reason},
    )


def retire(envelope_id, *, owner_id, request, groups):
    return _run_curator_lifecycle(
        envelope_id,
        owner_id=owner_id,
        groups=groups,
        missing_episode_detail="Removing a record requires a saved review plan",
        arguments={"operation_id": str(request.request_id), "retire_target_id": str(request.target_id),
                   "expected_version": request.expected_version, "reason": request.reason},
    )


def materialize_restored_candidate(db, envelope, revision, target_id, *, groups):
    """First-open-after-retirement workspaces may not have a draft cache yet.

    A restored record the pack gives no review row (``metadata_only``, such as an
    allele mention or evidence quote) needs no candidate; any other record must
    have exactly one row.
    """
    from datetime import datetime, timezone
    from src.lib.domain_packs.materialization import has_no_review_row, materialize_persisted_envelope_review_rows
    from .models import CurationCandidate
    from .pipeline import _prepared_candidate_input_from_review_row
    from .session_persistence import _persist_prepared_candidates
    row = db.get(DomainEnvelopeModel, envelope.envelope_id)
    if row.session_id is None:
        return
    obj = next(obj for obj in envelope.extracted_objects if obj.metadata["validation_history"]["target_id"] == target_id)
    object_id = obj.object_id or obj.pending_ref_id
    if db.scalar(select(CurationCandidate.id).where(CurationCandidate.envelope_id == envelope.envelope_id,
                                                   CurationCandidate.object_id == object_id)) is not None:
        return
    # Called by the validator adapter while it publishes a recorded
    # restoration fact for the history scope's owner; no curator request
    # reaches this load directly.
    session = load_session_for_system(db, row.session_id)
    if has_no_review_row(db, envelope, obj, active_group_ids=groups, user_id=session.created_by_id):
        return
    materialized = materialize_persisted_envelope_review_rows(db, envelope.envelope_id, revision=revision,
        active_group_ids=groups, user_id=session.created_by_id)
    rows = [item for item in materialized.rows if item.object_id == object_id]
    if len(rows) != 1:
        raise store.HistoryConflict("Restored record has no unique workspace projection")
    review = rows[0]
    orders = list(db.scalars(select(CurationCandidate.order).where(CurationCandidate.session_id == session.id)))
    prepared = _prepared_candidate_input_from_review_row(review, adapter_key=session.adapter_key,
        prep_extraction_result_id=None, prep_output=None, candidate_index=max(orders, default=-1) + 1)
    _persist_prepared_candidates(db, session, [prepared], prepared_at=datetime.now(timezone.utc))


def require_active_candidate_for_write(db, candidate):
    """Serialize curator cache mutations with lifecycle publication, then re-read."""
    from fastapi import HTTPException
    from src.lib.domain_envelopes.persistence import lock_projection_artifact
    if candidate.envelope_id is not None:
        row = db.get(DomainEnvelopeModel, candidate.envelope_id)
        if row is None:
            raise HTTPException(status_code=409, detail="Candidate envelope is unavailable")
        history = row.envelope_json.get("metadata", {}).get("validation_history")
        if history is not None:
            lock_projection_artifact(db, history["artifact_id"])
            db.refresh(row)
            db.refresh(candidate)
    if candidate.candidate_metadata.get("record_retired", False):
        raise HTTPException(status_code=409, detail="This record is retired. Restore it from history before editing or validating.")
