"""Rebuild source values from immutable targets and publish selected projections.

The live envelope supplies stable identity/order and presentation metadata, never
the scientific source values used to rebuild a projection.
"""
from __future__ import annotations

from copy import deepcopy

from sqlalchemy import select

from src.lib.persistence_sanitization import sanitize_persisted_json_value
from src.models.sql.validation_history import ValidationBody, ValidationFact
from src.schemas.domain_envelope import DomainEnvelope
from . import selections, store
from .checkpoints import read_checkpoint_body, write_checkpoint_body


def derived_finding(finding):
    """A finding derived from a validator answer or a review assessment, not owned by the source.

    ``rebuild_selected_envelope`` derives such findings again from immutable
    history only for the selected answers and the current assessments, including
    the findings anchored on validated reference objects a selected answer
    contributes. The findings of an answer still pending review are dropped until
    it is selected. Read from structural markers only: the saved answer
    reference, the pending review marker and the assessment code.
    """
    from .assessments import FINDING_CODE
    from src.lib.domain_envelopes.patches import DEPENDENT_SCOPE_CHANGED_CODE

    return (bool(finding.details.get("validation_result_ref"))
            or finding.details.get("machine_review") == "pending"
            or finding.code in (FINDING_CODE, DEPENDENT_SCOPE_CHANGED_CODE))


def with_resolvable_history(envelope, absent):
    """Leave out the history events about objects that left this envelope by design.

    absent holds the object identities that may leave: retired records and
    validator-contributed references (see ``absent_by_design``). An event naming
    any other object the envelope lacks is kept, so the integrity check stops on
    it rather than hiding a lost object. The append-only envelope history table
    keeps every event, and a curator's edit itself lives on as a curator value fact.
    """
    keys = {key for obj in envelope.extracted_objects for key in obj.ref_keys()}

    def kept(event):
        refs = (event.object_ref, event.field_ref.object_ref if event.field_ref is not None else None)
        missing = [ref.ref_key() for ref in refs if ref is not None and ref.ref_key() not in keys]
        return not missing or not all(value in absent for _, value in missing)

    return envelope.model_copy(update={"history": [event for event in envelope.history if kept(event)]})


def absent_by_design(db, artifact_id):
    """Objects a source or rebuild may leave out: retired records and validator contributions.

    Read from the object-level targets only (children of the artifact's root
    target), never field or element targets. A record whose root was replaced by
    a curator source edit stays present under its active successor, so its
    identity is not absent. Any validator-contributed reference counts as absent
    by design, so a contributed reference lost by a bug also loses its history
    events from the envelope; the history table keeps them.
    """
    roots = select(ValidationFact.id).where(
        ValidationFact.artifact_id == artifact_id, ValidationFact.kind == "target",
        ValidationFact.parent_id.is_(None))
    absent, present = set(), set()
    for target in db.scalars(select(ValidationFact).where(
            ValidationFact.artifact_id == artifact_id, ValidationFact.kind == "target",
            ValidationFact.parent_id.in_(roots))):
        body = store._shared_content(db, target)
        if "object_ref" not in body:
            continue
        if body.get("origin", {}).get("kind") == "validator_contribution":
            absent.add(body["object_ref"])
        elif store._current(db, artifact_id, target.id)["active"]:
            present.add(body["object_ref"])
        else:
            absent.add(body["object_ref"])
    return absent - present


def without_records(envelope, target_ids):
    """Remove whole records and the findings and history events that belong to them.

    A finding belongs to the record its object or field reference names, by the
    envelope's own reference keys, so it leaves with that record.
    """
    removed = {key for obj in envelope.extracted_objects
               if obj.metadata["validation_history"]["target_id"] in target_ids
               for key in obj.ref_keys()}

    def owned(finding):
        refs = (finding.object_ref, finding.field_ref.object_ref if finding.field_ref is not None else None)
        return any(ref is not None and ref.ref_key() in removed for ref in refs)

    return with_resolvable_history(envelope.model_copy(update={
        "extracted_objects": [obj for obj in envelope.extracted_objects
                              if obj.metadata["validation_history"]["target_id"] not in target_ids],
        "validation_findings": [finding for finding in envelope.validation_findings if not owned(finding)],
    }), {value for _, value in removed})


def source_envelope_in_transaction(db, scope, artifact_id, envelope):
    """Recover source/curator values by stable IDs, including reordered lists.

    The source holds source values and the findings it owns. Validator-contributed
    objects and every derived finding (see ``derived_finding``) are left out; the
    selected rebuild derives the selected answers' objects and findings again.
    History events about the objects left out leave with them (see
    ``with_resolvable_history``).
    """
    artifact = store._artifact(db, artifact_id, scope)
    store.prime_artifact(db, artifact_id)
    ref = envelope.metadata.get("validation_history")
    if not isinstance(ref, dict) or ref.get("artifact_id") != artifact_id:
        raise store.HistoryConflict("Projection does not identify this artifact")
    baseline = db.get(ValidationBody, artifact.baseline_sha).content["normalized"]
    if baseline["envelope_id"] != envelope.envelope_id:
        raise store.HistoryConflict("Projection envelope does not match baseline")
    target_rows = db.scalars(select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id, ValidationFact.kind == "target",
    ))
    targets = {row.id: (row, store._content(db, row)) for row in target_rows}

    def original(tid):
        if tid not in targets:
            raise store.HistoryConflict("Projection references an unknown source target")
        return targets[tid][1]

    from src.lib.validation_review.source_selection import selection_facts
    from src.schemas.domain_envelope import CuratableObjectEnvelope, ObjectRef

    all_selections = selection_facts(db, artifact_id)
    latest_selected: dict[str, dict] = {}
    added_objects_by_target: dict[str, dict] = {}
    selection_evidence: list[dict] = []
    for fact, body in all_selections:
        latest_selected[fact.target_id] = body["entry"]
        for synced_target_id, synced_entry in (body.get("synced_entries") or {}).items():
            latest_selected[synced_target_id] = synced_entry
        for added_obj in body.get("added_objects") or ():
            added_tid = added_obj.get("metadata", {}).get("validation_history", {}).get("target_id")
            if added_tid:
                added_objects_by_target[added_tid] = added_obj
        selection_evidence.extend(body.get("evidence") or ())

    input_objects = list(envelope.extracted_objects)
    supplied_roots = {
        obj.metadata.get("validation_history", {}).get("target_id")
        for obj in input_objects
    }
    for target_id, added_obj in added_objects_by_target.items():
        if target_id in supplied_roots or target_id not in targets:
            continue
        try:
            store._require_active_target(db, artifact_id, target_id)
        except store.HistoryConflict:
            continue
        input_objects.append(CuratableObjectEnvelope.model_validate(added_obj))
        supplied_roots.add(target_id)

    for target_id, (_, body) in targets.items():
        if "object_ref" not in body or body.get("origin", {}).get("kind") == "validator_contribution":
            continue
        try:
            store._require_active_target(db, artifact_id, target_id)
        except store.HistoryConflict:
            continue
        if target_id not in supplied_roots:
            raise store.HistoryConflict("Projection omits an active source object")
    baseline_objects = {
        obj.get("object_id") or obj.get("pending_ref_id"): obj for obj in baseline["extracted_objects"]
    }
    objects = []
    for obj in input_objects:
        refs = obj.metadata.get("validation_history")
        if not isinstance(refs, dict):
            raise store.HistoryConflict("Projection object has no immutable source")
        root = original(refs["target_id"])
        if root.get("origin", {}).get("kind") == "validator_contribution":
            # Selected contributions are rebuilt from their exact completion below.
            continue
        try:
            store._require_active_target(db, artifact_id, refs["target_id"])
        except store.HistoryConflict:
            continue
        if root.get("object_ref") not in {obj.object_id, obj.pending_ref_id}:
            raise store.HistoryConflict("Projection object identity mismatch")

        selected_values = {}
        selected = latest_selected.get(refs["target_id"])
        if selected is not None:
            from src.lib.validation_review.item_relationships import value_at as selected_value_at
            selected_refs = selected["metadata"]["validation_history"]
            selected_marker = (
                selected["metadata"].get("selected_extractor_contribution"),
                selected["metadata"].get("synced_extractor_contribution"),
            )
            current_marker = (
                obj.metadata.get("selected_extractor_contribution"),
                obj.metadata.get("synced_extractor_contribution"),
            )
            if current_marker != selected_marker:
                refs = selected_refs
            for path, target in selected_refs["fields"].items():
                selected_values[target] = selected_value_at(selected["payload"], path)
            for path, ids in selected_refs["elements"].items():
                values = selected_value_at(selected["payload"], path)
                selected_values.update(zip(ids, values, strict=True))
            updated_metadata = {**obj.metadata, "validation_history": deepcopy(refs)}
            if "selected_extractor_contribution" in selected["metadata"]:
                updated_metadata["selected_extractor_contribution"] = selected["metadata"]["selected_extractor_contribution"]
            if "synced_extractor_contribution" in selected["metadata"]:
                updated_metadata["synced_extractor_contribution"] = selected["metadata"]["synced_extractor_contribution"]
            if "synced_followup_request_id" in selected["metadata"]:
                updated_metadata["synced_followup_request_id"] = selected["metadata"]["synced_followup_request_id"]
            if "synced_child_evidence_by_request" in selected["metadata"]:
                updated_metadata["synced_child_evidence_by_request"] = deepcopy(
                    selected["metadata"]["synced_child_evidence_by_request"]
                )
            obj_updates = {
                "metadata": updated_metadata,
                "evidence_record_ids": list(selected["evidence_record_ids"]),
            }
            if "metadata_refs" in selected:
                from src.schemas.domain_envelope import EnvelopeMetadataRef
                obj_updates["metadata_refs"] = [
                    EnvelopeMetadataRef.model_validate(ref) for ref in selected["metadata_refs"]
                ]
            obj = obj.model_copy(update=obj_updates)

        def source_value(tid, body):
            # A later curator source replacement has its own ID and immutable
            # value. Existing IDs may have explicitly selected extractor values.
            return selected_values.get(tid, body["value"])

        def value_at(value, path, parent):
            if isinstance(value, dict):
                # Current fields may include an explicit curator-added field.
                names = set(value)
                prefix = path + "." if path else ""
                for candidate in refs["fields"]:
                    if candidate.startswith(prefix):
                        suffix = candidate[len(prefix):]
                        if suffix and "." not in suffix and "[" not in suffix:
                            names.add(suffix)
                result = {}
                for key in sorted(names):
                    child_path = prefix + key
                    tid = refs["fields"].get(child_path)
                    if tid is None:
                        raise store.HistoryConflict("Source field lacks stable identity")
                    row, body = targets[tid]
                    if row.parent_id != parent:
                        raise store.HistoryConflict("Source field belongs to another parent")
                    store._require_active_target(db, artifact_id, tid)
                    result[key] = value_at(source_value(tid, body), child_path, tid)
                return result
            if isinstance(value, list):
                if path not in refs["elements"]:
                    raise store.HistoryConflict("Source list lacks stable element order")
                result = []
                for index, tid in enumerate(refs["elements"][path]):
                    row, body = targets[tid]
                    if row.parent_id != parent:
                        raise store.HistoryConflict("Source element belongs to another list")
                    store._require_active_target(db, artifact_id, tid)
                    result.append(value_at(source_value(tid, body), f"{path}[{index}]", tid))
                return result
            return deepcopy(value)

        payload = value_at(selected["payload"] if selected is not None else root["payload"], "", refs["target_id"])
        if selected is not None and "object_refs" in selected:
            source_refs = [ObjectRef.model_validate(ref) for ref in selected["object_refs"]]
        else:
            source_record = baseline_objects.get(root["object_ref"], root)
            source_refs = [ObjectRef.model_validate(ref) for ref in source_record.get("object_refs", [])]
        objects.append(obj.model_copy(update={"payload": payload, "object_refs": source_refs}))
    metadata = deepcopy(envelope.metadata)
    if selection_evidence:
        from src.lib.domain_packs.evidence_snapshot import EvidenceSnapshot
        records = metadata.setdefault("evidence_records", [])
        extraction_meta = metadata.get("extraction_metadata")
        extraction_records = (
            extraction_meta.get("evidence_records")
            if isinstance(extraction_meta, dict) and isinstance(extraction_meta.get("evidence_records"), list)
            else None
        )
        for record in selection_evidence:
            existing_all = [*records, *(extraction_records or ())]
            snapshot = EvidenceSnapshot([*existing_all, record])
            resolved, error = snapshot.resolve(record["evidence_record_id"])
            if error:
                raise store.HistoryConflict("Selected extractor evidence has conflicting provenance")
            if not any(item.get("evidence_record_id") == record["evidence_record_id"] for item in records):
                records.append(deepcopy(resolved))
            if extraction_records is not None and not any(
                item.get("evidence_record_id") == record["evidence_record_id"] for item in extraction_records
            ):
                extraction_records.append(deepcopy(resolved))
    findings = [finding for finding in envelope.validation_findings if not derived_finding(finding)]
    return with_resolvable_history(envelope.model_copy(update={
        "extracted_objects": objects, "validation_findings": findings, "metadata": metadata}),
        absent_by_design(db, artifact_id))


def read_dispatch_source(binding, envelope):
    """Resolve validator inputs from immutable extraction/curator source targets.

    Selected output remains a separate projection. A reconsideration must not
    silently feed the preceding validator's correction back as extracted text.
    Explicit selected prerequisites are supplied separately by the supervisor.
    """
    with store.SessionLocal.begin() as db:
        selections._lock_artifact(db, binding.scope, binding.artifact_id)
        return source_envelope_in_transaction(db, binding.scope, binding.artifact_id, envelope)


def publication_payload(db, body):
    """Resolve the stored fact body to its immutable envelope, manifest and revision."""
    # ALL-1600: publications from before v0.13 stored the same payload inline.
    return body if "projection" in body else read_checkpoint_body(db, body["checkpoint_sha256"])


def _latest_publication(db, artifact_id):
    return db.scalar(select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id,
        ValidationFact.kind == "selected_projection",
    ).order_by(ValidationFact.sequence.desc()).limit(1))


def pin_publication_in_transaction(
    db, scope, artifact_id, *, operation_id, manifest, envelope, envelope_revision=None,
):
    """Retain exact approved meaning; call in the same transaction as its checkpoint."""
    selections._lock_artifact(db, scope, artifact_id, write=True)
    current = selections.manifest_in_transaction(
        db, scope, artifact_id, episode_id=manifest["episode_id"],
    )
    if current != manifest:
        raise store.HistoryConflict("Selection changed before projection publication")
    ref = envelope.metadata.get("validation_history", {})
    if ref.get("artifact_id") != artifact_id:
        raise store.HistoryConflict("Published projection has a different artifact")
    # Every publication (review decisions, a source save, a curator checkpoint)
    # passes here before anything is written: a projection that breaks the
    # envelope contract is the review system stop, never a stored checkpoint.
    from src.lib.validation_review.validator_adapter import require_source_integrity

    def validated_projection():
        payload = envelope.model_dump(mode="json")
        DomainEnvelope.model_validate(payload)
        return payload

    projection = require_source_integrity(validated_projection, artifact_id=artifact_id,
                                          episode_id=manifest["episode_id"], stage="published_projection")
    from .record_lifecycle import counts
    record_counts = counts(db, artifact_id, manifest["blockers"])
    projection["metadata"]["record_counts"] = record_counts
    payload = {"manifest": manifest, "envelope_revision": envelope_revision, "projection": projection}
    operation = "selected-projection:" + operation_id
    fact = db.scalar(select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id, ValidationFact.operation_id == operation,
    ))
    if fact is not None:
        # An identical retry keeps its original predecessor even after a later publication.
        if fact.kind != "selected_projection" or (
            store.snapshot_sha256(publication_payload(db, store._shared_content(db, fact)))
            != store.snapshot_sha256(sanitize_persisted_json_value(payload, jsonb_numbers=True))
        ):
            raise store.HistoryConflict("History operation was reused with different immutable content")
    else:
        previous = _latest_publication(db, artifact_id)
        previous_sha = None
        if previous is not None:
            previous_body = store._shared_content(db, previous)
            previous_sha = (previous.body_sha if "projection" in previous_body
                            else previous_body["checkpoint_sha256"])
        checkpoint_sha = write_checkpoint_body(db, payload, previous_sha=previous_sha)
        fact = store._append(db, artifact_id, operation_id=operation, kind="selected_projection", body={
            "checkpoint_sha256": checkpoint_sha, "envelope_revision": envelope_revision,
            "manifest": {"sha256": manifest["sha256"], "episode_id": manifest["episode_id"]},
        })
    metadata = {**envelope.metadata, "record_counts": record_counts, "selected_projection": {
        "schema_version": 1, "artifact_id": artifact_id,
        "fact_id": fact.id, "body_sha256": fact.body_sha,
        "manifest_sha256": manifest["sha256"],
        "episode_id": manifest["episode_id"], "envelope_revision": envelope_revision,
    }}
    return envelope.model_copy(update={"metadata": metadata})


def read_published_projection(scope, reference, *, current=False, finalized=False, set_aside_ok=False):
    """Exact old reads never reinterpret content using today's selection heads."""
    with store.SessionLocal.begin() as db:
        return read_published_projection_in_transaction(db, scope, reference, current=current,
                                                        finalized=finalized, set_aside_ok=set_aside_ok)


def read_published_projection_in_transaction(db, scope, reference, *, current=False, finalized=False,
                                             set_aside_ok=False):
    """Read under a caller's existing checkpoint lock, including uncommitted publication.

    ``set_aside_ok`` is for exports only: a finalized read also accepts the
    current publication a flow run finished with while its review had set
    records aside (``selections.require_ready_or_set_aside``).
    """
    artifact_id = reference["artifact_id"]
    selections._lock_artifact(db, scope, artifact_id)
    fact = store._fact(db, artifact_id, reference["fact_id"], kind="selected_projection")
    if fact.body_sha != reference["body_sha256"]:
        raise store.HistoryConflict("Published projection hash mismatch")
    body = publication_payload(db, store._shared_content(db, fact))
    manifest = body["manifest"]
    if reference.get("envelope_revision") != body["envelope_revision"]:
        raise store.HistoryConflict("Published envelope revision mismatch")
    if (manifest["sha256"] != reference["manifest_sha256"]
            or manifest["episode_id"] != reference["episode_id"]):
        raise store.HistoryConflict("Published selection manifest mismatch")
    if current or finalized:
        from .episodes import latest_effective_episode
        latest_episode = latest_effective_episode(db, artifact_id)
        if latest_episode is None:
            raise store.HistoryConflict("Published projection has no review episode")
        live = selections.manifest_in_transaction(
            db, scope, artifact_id, episode_id=latest_episode.id,
        )
        if finalized:
            if live != manifest:
                raise store.SelectionNotReady("Finalization requires the current episode publication")
        else:
            # Pending reconsideration changes readiness, not the previous
            # selected scientific value. A changed/stale selection still
            # requires an atomic rebuild before it can be presented.
            def values(snapshot):
                return {unit["target_id"]: (unit["selected"], unit["selection_generation"], unit["eligible"])
                        for unit in snapshot["units"] if unit["selected"] is not None}
            if (values(live) != values(manifest)
                    or live["source_state_sha256"] != manifest["source_state_sha256"]):
                raise store.SelectionNotReady("Published projection is no longer current")
            manifest = live
    if finalized and set_aside_ok:
        selections.require_ready_or_set_aside(db, artifact_id, manifest)
    elif finalized:
        selections.require_ready(manifest)
    projection = DomainEnvelope.model_validate(body["projection"])
    projection.metadata["selected_projection"] = deepcopy(reference)
    return projection, deepcopy(manifest)


def read_current_projection_with_reasons(scope, reference, *, reasons=True):
    """The current published projection, each record's review reasons, and which records are pending.

    One read under the projection's own lock: reasons and record states come
    from the same manifest snapshot as the values. Returns
    ``(projection, manifest, reasons, pending, set_aside)``: ``pending`` are the
    records a manifest blocker reaches and the objects its selected answer
    contributed. ``set_aside`` are the pending records covered by the finished
    run's set-aside fact, including those contributions.
    """
    with store.SessionLocal.begin() as db:
        projection, manifest = read_published_projection_in_transaction(db, scope, reference, current=True)
        covered = selections.set_aside_in_transaction(db, reference["artifact_id"], manifest)
        record_reasons, pending, set_aside = projected_review_records_in_transaction(
            db, projection, manifest, covered, reasons=reasons)
        return projection, manifest, record_reasons, pending, set_aside


def projected_review_records_in_transaction(db, projection, manifest, covered, *, reasons):
    """Return review reasons, pending target IDs and set-aside target IDs for this projection.

    At flow completion, ``covered`` is the disposition the step will record.
    Later reads supply the saved fact while it still covers the current manifest.
    """
    artifact_id = projection.metadata["validation_history"]["artifact_id"]
    records = {obj.metadata["validation_history"]["target_id"]: obj.metadata["validation_history"]
               for obj in projection.extracted_objects if "validation_history" in obj.metadata}
    blocked_units = {blocker["target_id"] for blocker in manifest["blockers"]}
    contributed = contributed_records(projection, manifest, blocked_units)
    pending = pending_records_in_transaction(db, artifact_id, manifest, records) | contributed
    set_aside = (pending.intersection(covered["record_target_ids"]) | contributed) if covered else set()
    record_reasons = standing_decision_reasons_in_transaction(
        db, artifact_id, manifest, records, set_aside_units=blocked_units if covered else set()
    ) if reasons else {}
    return record_reasons, pending, set_aside


def contributed_records(projection, manifest, unit_target_ids):
    """Objects a still-selected answer of one of these units contributed, by target id.

    A validator answer can add objects; they hang under the envelope, not under
    the record whose unit is blocked, so blocker lineage does not reach them.
    Each keeps ``metadata.selected_contribution.completion_id``, the answer it
    came from; a unit's ``selected`` names its selected answer. Pure structure.
    """
    answers = {unit["selected"] for unit in manifest["units"]
               if unit["target_id"] in unit_target_ids and unit["selected"] is not None}
    return {obj.metadata["validation_history"]["target_id"] for obj in projection.extracted_objects
            if "selected_contribution" in obj.metadata
            and obj.metadata["selected_contribution"]["completion_id"] in answers}


def pending_records_in_transaction(db, artifact_id, manifest, records):
    """The records (of ``records``, by target id) that a manifest blocker reaches.

    The same structural rule as ``record_lifecycle.counts``: a blocker on a
    unit reaches the records in its target lineage, and an envelope-level
    blocker reaches every record. Nothing here reads why they are pending.
    """
    pending: set[str] = set()
    for blocker in manifest["blockers"]:
        if blocker["target_id"] is None:
            return set(records)
        pending.update(set(records).intersection(store._target_lineage(db, artifact_id, blocker["target_id"])))
    return pending


# Object metadata mark of a record a finished flow run's review set aside, in
# the supervisor's accepted view (ALL-1561).
SET_ASIDE_REVIEW_STATUS = "set aside"
# Roles of the two reasons a set-aside unit with a standing accepted value shows (ALL-1561).
ACCEPTED_EARLIER = "accepted_earlier"
SET_ASIDE_LATER = "set_aside_later"


def standing_decision_reasons_in_transaction(db, artifact_id, manifest, records, *, set_aside_units=frozenset()):
    """The reasons of the decisions each record stands on, by record target.

    ``records`` maps each record's target id to its history refs. A unit's
    ``selection_id`` is the accepting selection fact its current selection
    rests on (``selections._selected_unit``): a later decision that selects
    again moves it, so a replaced decision is never read, and a decision that
    selects nothing (defer, reject of another answer) leaves it in place. Only
    eligible units are read, the ones whose selection the projection applies.
    A unit in ``set_aside_units`` (ALL-1561: units a finished flow run's
    set-aside fact covers, so their current decision is the reviewer's defer or
    reject) also reads the reason of that decision. When an earlier accepted
    value still stands for it (eligible, with an accepting selection: the value
    the projection shows), both are kept, as ``ACCEPTED_EARLIER`` then
    ``SET_ASIDE_LATER``; with no standing value, the set-aside reason alone. No
    other unit reads its current decision.

    Each record gets ``(None, role, reason)`` for its own unit first, then
    ``(field_path, role, reason)`` for each unit of a validator binding on the
    record, in manifest order. ``role`` is None, or one of the two roles above
    for a set-aside unit that keeps an accepted value. A binding target names its record (``object_target``)
    and its stable source location; a declared decision unit is a child of its
    binding target and takes the binding's location. The reason is the stored
    text, copied as is. Selection facts are immutable, so the caller's read
    lock is enough.
    """
    from .curator_authority import anchored_path

    own: dict[str, list] = {}
    fields: dict[str, list] = {}
    for unit in manifest["units"]:
        standing = None
        if unit["selection_id"] is not None and unit["eligible"]:
            text = store._content(db, store._fact(db, artifact_id, unit["selection_id"], kind="selection"))["reason"]
            standing = text if isinstance(text, str) and text.strip() else None
        if unit["target_id"] in set_aside_units:
            set_aside_text = store._current(db, artifact_id, unit["target_id"])["reason"]
            set_aside = set_aside_text if isinstance(set_aside_text, str) and set_aside_text.strip() else None
            if set_aside is None:
                if standing is None:
                    continue
                reasons = [(None, standing)]
            else:
                reasons = ([(None, set_aside)] if standing is None
                           else [(ACCEPTED_EARLIER, standing), (SET_ASIDE_LATER, set_aside)])
        elif standing is not None:
            reasons = [(None, standing)]
        else:
            continue
        if unit["target_id"] in records:
            own.setdefault(unit["target_id"], []).extend((None, role, text) for role, text in reasons)
            continue
        target = store._fact(db, artifact_id, unit["target_id"], kind="target")
        location = store._content(db, target)
        if "decision_unit" in location:
            location = store._content(db, store._fact(db, artifact_id, target.parent_id, kind="target"))
        record = location.get("object_target")
        if record not in records:
            continue  # An envelope-level binding, or a record outside this projection.
        stable = location.get("stable_path") or []
        anchor = location.get("absent_anchor") or {
            "target_id": stable[-1] if stable else record, "suffix": []}
        path = anchored_path(records[record], anchor)
        fields.setdefault(record, []).extend((path, role, text) for role, text in reasons)
    return {record: [*own.get(record, []), *fields.get(record, [])] for record in {*own, *fields}}


def rebuild_selected_envelope(db, scope, artifact_id, *, envelope, manifest, domain_pack, profile_context=None,
                              apply_curator=True, history):
    """Replay exact selected recipes onto immutable source values.

    history is the checkpoint's history: envelope.history when envelope is the
    checkpoint, and the checkpoint's own when envelope is a source built from it (a
    source leaves out the events about the objects it leaves out). The result keeps
    the events whose objects it holds.
    """
    from dataclasses import replace
    from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
    from src.lib.domain_packs.materialization import (
        ValidatorResultMaterializationInput, materialize_validator_results_into_envelope,
    )
    from src.lib.domain_packs.profile_materialization import materialize_profile_validator_results
    from src.schemas.domain_validator import DomainValidationRequest
    from .result_schema import restore_result_schema

    # The source already leaves out answer and assessment findings; this rebuild
    # derives them again for the selected answers and current assessments only.
    working = source_envelope_in_transaction(db, scope, artifact_id, envelope)
    registry = profile_context.registry if profile_context is not None else DomainPackValidationRegistry.from_domain_pack(domain_pack)
    matches = registry.match_bindings(working)
    grouped = {}
    for unit in manifest["units"]:
        if (unit["eligible"] and unit["selected"] not in {"baseline", "curator"}
                and unit.get("applicability_ref") is None):
            grouped.setdefault(unit["selected"], []).append(unit)

    def match_for(attempt):
        target = store._content(db, store._fact(
            db, artifact_id, attempt["input"]["target_id"], kind="target",
        ))
        found = []
        for match in matches:
            if match.binding.binding_id != attempt["input"]["binding_id"]:
                continue
            obj = match.object_envelope
            if obj is None:
                if "object_target" not in target:
                    found.append(match)
                continue
            refs = obj.metadata["validation_history"]
            if refs["target_id"] != target.get("object_target"):
                continue
            from .runtime import binding_location
            stable, _, absent = binding_location(obj, match.field_path)
            if stable != target["stable_path"] or absent != target.get("absent_anchor"):
                continue
            found.append(match)
        if len(found) != 1:
            raise store.HistoryConflict("Selected recipe has no unique current binding target")
        return found[0]

    items = []
    # The selected answers by the exact validator target they answer; curator
    # edits on a contributed reference read it (see curator_authority.apply_overlays).
    selected_answers = {}
    # Immutable plan authority is shared only within this rebuild. Current
    # source, episode, receipt and binding checks still run for every completion.
    plans = {}
    for completion_id, units in grouped.items():
        completion = store._fact(db, artifact_id, completion_id, kind="completion")
        attempt_fact = store._fact(
            db, artifact_id, completion.parent_id, kind="attempt",
        )
        attempt = store._content(db, attempt_fact)
        selected_answers.setdefault(attempt["input"]["target_id"], set()).add(completion_id)
        recipe = db.scalar(select(ValidationFact).where(
            ValidationFact.artifact_id == artifact_id,
            ValidationFact.operation_id == "candidate:" + completion_id,
            ValidationFact.kind == "candidate",
        ))
        if recipe is None:
            raise store.HistoryConflict("Selected completion lacks its normalized projection recipe")
        body = store._content(db, recipe)
        if "dispatch_context" not in body:
            # Historical facts are immutable. Never guess execution authority
            # from current memberships or the original plan's groups.
            raise store.HistoryConflict(
                "Selected recipe did not record execution group context; "
                "a new authenticated validation and review round is required"
            )
        request = DomainValidationRequest.model_validate(body["request"])
        match = match_for(attempt)
        from .replay_binding import restore_execution_binding
        match = restore_execution_binding(db, artifact_id, attempt_fact, attempt, match,
                                          plans=plans)
        fingerprint = store.canonical({
            "binding": match.binding.raw,
            "object_definition": match.object_definition.model_dump(mode="json")
            if match.object_definition is not None else None,
        })[0]
        if fingerprint != body["binding_fingerprint"]:
            raise store.HistoryConflict("Selected projection binding contract changed")
        result = restore_result_schema(
            body["result"], body.get("result_schema"), request=request,
        )
        result._history_ref = deepcopy(body["history_ref"])
        original_result = result
        # Stable identity survives reorder; only the derived view's address moves.
        if request.target.field_path != match.field_path:
            from src.lib.domain_packs.input_selectors import build_domain_validation_request
            rebound = build_domain_validation_request(match).request
            if rebound is None:
                raise store.HistoryConflict("Selected target no longer has a structural request")
            request = rebound
            result = result.model_copy(update={"request_id": rebound.request_id, "target": rebound.target})
        slots = frozenset(
            slot for unit in units
            for slot in (
                unit["decision_unit"]["fields"] if unit.get("decision_unit") is not None
                else [*request.expected_result_fields, *(request.optional_result_fields or {})]
            )
        )
        # Identity fields form one structural value. Independently selected
        # answers must not splice a label from one answer into another's ID.
        identity_slots = {}
        destinations = {**request.expected_result_fields, **(request.optional_result_fields or {})}
        for slot, destination in destinations.items():
            if profile_context is not None:
                target = profile_context.profile.resolvable_container(destination)
                container = target[0] if target is not None else None
            elif match.object_envelope is not None:
                from src.lib.domain_envelopes.patches import _resolvable_target
                from src.lib.domain_packs.resolvable_values import declared_resolvable_fields
                target = _resolvable_target(destination, declared_resolvable_fields(
                    domain_pack.metadata, match.object_envelope.object_type,
                ))
                container = target[0] if target is not None else None
            else:
                container = None
            if container is not None:
                identity_slots.setdefault(container, set()).add(slot)
        if any(group & slots and not group <= slots for group in identity_slots.values()):
            raise store.HistoryConflict("Selected decision units split a composite identity")
        if result.resolved_objects and slots != frozenset(
            [*request.expected_result_fields, *(request.optional_result_fields or {})]
        ):
            raise store.HistoryConflict("Partial selection cannot assign unpartitioned derived objects")
        items.append(ValidatorResultMaterializationInput(
            match=match, request=request, result=result, selected_result_slots=slots,
            original_result=original_result, original_source_revision=body["source_envelope_revision"],
            dispatch_context=deepcopy(body["dispatch_context"]),
        ))
    # Profile materialization must compose all selected units as one record transaction.
    if profile_context is not None:
        projected = materialize_profile_validator_results(working, profile_context, items)
        if any(f.details.get("materialization_error") or f.code == "domain_pack.validator_output_incomplete" for f in projected.appended_findings):
            raise store.HistoryConflict("Selected profile projection is structurally incomplete")
        working = projected.envelope
    else:
        for item in items:
            before_objects = {o.object_id or o.pending_ref_id: o for o in working.extracted_objects}
            before_ids = set(before_objects)
            from src.lib.domain_packs.validator_dispatch import _match_on_envelope
            rebound_match = _match_on_envelope(item.match, working)
            projected = materialize_validator_results_into_envelope(
                working, domain_pack.metadata, [replace(item, match=rebound_match)],
            )
            if any(f.details.get("materialization_error") for f in projected.appended_findings):
                raise store.HistoryConflict("Selected package projection is structurally invalid")
            working = projected.envelope
            for obj in working.extracted_objects:
                key = obj.object_id or obj.pending_ref_id
                if key in before_objects:
                    from .runtime import _check_collection_materialization
                    _check_collection_materialization(before_objects[key], obj)
                if key not in before_ids:
                    obj.metadata["selected_contribution"] = {
                        "completion_id": item.result._history_ref["fact_id"],
                        "selected_result_slots": sorted(item.selected_result_slots),
                    }
            from .runtime import attach_object_targets_in_transaction
            working = attach_object_targets_in_transaction(
                db, working, artifact_id,
                working.metadata["validation_history"]["target_id"],
                origin={"kind": "validator_contribution",
                        "completion_id": item.result._history_ref["fact_id"],
                        "exact_contributor_available": True},
            )
    from .curator_authority import apply_overlays
    # Replaying a recipe derives values, not a second execution/history event.
    # Immutable attempts and publication facts already record both operations.
    working = working.model_copy(update={"history": deepcopy(history)})
    from .assessments import project_assessments
    working = project_assessments(db, artifact_id, working, manifest)
    projected = apply_overlays(
        db, artifact_id, working, selected_answers, registry=registry if profile_context is None else None,
    ) if apply_curator else working
    if profile_context is not None:
        for obj in projected.extracted_objects:
            profile_context.profile.require_attributes(obj.payload["attributes"])
    return with_resolvable_history(projected, absent_by_design(db, artifact_id))


def publish_decisions(scope, *, checkpoint_request, episode_id, operation_id, actor, entries):
    """Select, rebuild and checkpoint in one transaction; no provider calls inside."""
    with store.SessionLocal.begin() as db:
        return publish_decisions_in_transaction(
            db, scope, checkpoint_request=checkpoint_request, episode_id=episode_id,
            operation_id=operation_id, actor=actor, entries=entries,
        )


def publish_decisions_in_transaction(db, scope, *, checkpoint_request, episode_id,
                                     operation_id, actor, entries):
    """Shared atomic boundary for review admission plus publication."""
    from dataclasses import replace
    from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
    from src.lib.domain_packs.profile_validation import resolve_envelope_profile_validation
    from src.lib.domain_envelopes.persistence import write_domain_envelope_checkpoint

    envelope = checkpoint_request.envelope
    artifact_id = envelope.metadata["validation_history"]["artifact_id"]
    selections._lock_artifact(db, scope, artifact_id, write=True)
    pack = resolve_curation_domain_pack_by_id(envelope.domain_pack_id)
    if pack is None:
        raise store.HistoryConflict("Selected projection domain pack is unavailable")
    profile = resolve_envelope_profile_validation(
        envelope, pack, db=db, user_id=scope.owner_id,
        active_group_ids=checkpoint_request.authenticated_groups or (),
    )
    from .assessments import bind_assessments
    entries = bind_assessments(db, scope, artifact_id, envelope, entries,
                              domain_pack=pack, profile_context=profile)
    selections.decide_episode_in_transaction(
        db, scope, artifact_id, episode_id=episode_id,
        operation_id=operation_id, actor=actor, entries=entries,
    )
    from .curator_authority import release_accepted_overlays
    release_accepted_overlays(db, scope, artifact_id, episode_id=episode_id,
                             operation_id=operation_id, accepted_entries=entries)
    manifest = selections.manifest_in_transaction(db, scope, artifact_id, episode_id=episode_id)
    projected = rebuild_selected_envelope(
        db, scope, artifact_id, envelope=envelope, manifest=manifest,
        domain_pack=pack, profile_context=profile, history=envelope.history,
    )
    projected = pin_publication_in_transaction(
        db, scope, artifact_id, operation_id=operation_id,
        manifest=manifest, envelope=projected, envelope_revision=checkpoint_request.expected_revision + 1,
    )
    checkpoint = write_domain_envelope_checkpoint(
        db, replace(checkpoint_request, envelope=projected),
    )
    refresh_workspace_projection(db, projected, checkpoint.revision)
    return projected, manifest, checkpoint

def latest_publication_reference(scope, artifact_id):
    """Discover a publication only inside the caller-authorized exact artifact."""
    with store.SessionLocal.begin() as db:
        selections._lock_artifact(db, scope, artifact_id)
        fact = _latest_publication(db, artifact_id)
        if fact is None:
            return None  # Explicit awaiting-publication state, not an older source.
        body = store._content(db, fact)
        return {
            "schema_version": 1, "artifact_id": artifact_id,
            "fact_id": fact.id, "body_sha256": fact.body_sha,
            "manifest_sha256": body["manifest"]["sha256"],
            "episode_id": body["manifest"]["episode_id"], "envelope_revision": body["envelope_revision"],
        }


def refresh_workspace_projection(db, envelope, revision):
    """Keep existing workspace draft caches on the atomic published revision."""
    from datetime import datetime, timezone
    from src.lib.curation_workspace.models import DomainEnvelopeModel
    from src.lib.curation_workspace.session_queries import load_envelope_candidates_for_patch
    from src.lib.curation_workspace.session_mutation_service import _refresh_candidate_projection_from_envelope, _projected_value_for_draft_field
    from src.schemas.curation_workspace import CurationDraftField

    row = db.scalar(select(DomainEnvelopeModel).where(
        DomainEnvelopeModel.envelope_id == envelope.envelope_id,
    ))
    if row is None or row.session_id is None:
        return  # Extraction-only artifacts do not yet have a workspace.
    objects = {obj.object_id or obj.pending_ref_id: obj for obj in envelope.extracted_objects}
    from .record_lifecycle import retired_records
    ref = envelope.metadata["validation_history"]
    retired = {item["object_id"]: item for item in retired_records(db, ref["artifact_id"])}
    now = datetime.now(timezone.utc)
    for candidate in load_envelope_candidates_for_patch(db, session_id=row.session_id, envelope_id=envelope.envelope_id):
        obj = objects.get(candidate.object_id)
        if obj is None:
            if candidate.object_id not in retired:
                raise store.HistoryConflict("Workspace candidate is absent from selected projection")
            candidate.candidate_metadata = {**candidate.candidate_metadata, "record_retired": True}
            candidate.envelope_revision = revision
            continue
        candidate.candidate_metadata = {**candidate.candidate_metadata, "record_retired": False}
        changed_fields = []
        for raw in candidate.draft.fields if candidate.draft is not None else ():
            field = CurationDraftField.model_validate(raw)
            if _projected_value_for_draft_field(obj.payload, field) != field.value:
                changed_fields.append(field.field_key)
        _refresh_candidate_projection_from_envelope(
            candidate, obj, envelope_revision=revision,
            changed_field_path=tuple(changed_fields), updated_at=now,
        )
    from src.lib.curation_workspace.session_persistence import _apply_candidate_progress_counts
    from src.lib.curation_workspace.models import CurationCandidate
    from src.lib.curation_workspace.session_ownership import load_session_for_system
    from src.lib.curation_workspace.workspace_layout import (
        count_hidden_candidates,
        is_visible_candidate,
    )
    session = load_session_for_system(db, row.session_id)
    candidates = list(db.scalars(select(CurationCandidate).where(CurationCandidate.session_id == row.session_id)))
    _apply_candidate_progress_counts(session, [item for item in candidates if is_visible_candidate(item)])
    session.hidden_candidates = count_hidden_candidates(candidates)
    if session.current_candidate_id is not None and not any(
            item.id == session.current_candidate_id and is_visible_candidate(item)
            for item in candidates):
        session.current_candidate_id = None
    db.flush()


def republish_curator_checkpoint(db, envelope, *, revision, authenticated_groups):
    """Rebuild after newly committed curator facts inside the checkpoint transaction."""
    from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
    from src.lib.domain_packs.profile_validation import resolve_envelope_profile_validation
    from src.models.sql.validation_history import ValidationArtifact
    ref = envelope.metadata.get("validation_history")
    if ref is None:
        return envelope
    artifact = db.get(ValidationArtifact, ref["artifact_id"])
    scope = store.HistoryScope(artifact.owner_id, artifact.document_id, ref["session_id"])
    from .episodes import latest_effective_episode
    episode = latest_effective_episode(db, artifact.id)
    if episode is None:
        return envelope  # No review was invented by the curator's edit.
    manifest = selections.manifest_in_transaction(db, scope, artifact.id, episode_id=episode.id)
    pack = resolve_curation_domain_pack_by_id(envelope.domain_pack_id)
    if pack is None:
        raise store.HistoryConflict("Curator projection domain pack is unavailable")
    profile = resolve_envelope_profile_validation(envelope, pack, db=db,
        user_id=scope.owner_id, active_group_ids=authenticated_groups or ())
    projected = rebuild_selected_envelope(db, scope, artifact.id, envelope=envelope,
        manifest=manifest, domain_pack=pack, profile_context=profile, history=envelope.history)
    return pin_publication_in_transaction(db, scope, artifact.id,
        operation_id=f"curator-checkpoint:{envelope.envelope_id}:{revision}",
        manifest=manifest, envelope=projected, envelope_revision=revision)


def read_underlying_curator_value(
    scope,
    envelope,
    *,
    object_id,
    value_path,
    identity_keys,
    authenticated_groups=(),
    companion_paths=(),
    companion_updates_out=None,
):
    """Resolve the current selected value without replaying curator overlays."""
    from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
    from src.lib.domain_packs.profile_validation import resolve_envelope_profile_validation
    from .curator_authority import (active_overlays, _overlap, anchored_path, overlay_path, overlay_refs,
                                    projection_refs, rebind_output_path)
    member_paths = [f"{value_path}.{key}" if value_path else key for key in identity_keys]
    artifact_id = envelope.metadata["validation_history"]["artifact_id"]
    with store.SessionLocal.begin() as db:
        selections._lock_artifact(db, scope, artifact_id)
        by_target, by_object = projection_refs(envelope)

        def edits_member(body):
            refs = overlay_refs(by_target, by_object, body)
            return refs is not None and any(
                _overlap(overlay_path(refs, body, body["anchor"], body["value_path"]), member) for member in member_paths)

        if not any(body["object_id"] == object_id and edits_member(body)
                   for _, body in active_overlays(db, artifact_id)):
            return None
        from .episodes import latest_effective_episode
        episode = latest_effective_episode(db, artifact_id)
        if episode is None:
            return {}
        manifest = selections.manifest_in_transaction(db, scope, artifact_id, episode_id=episode.id)
        original_obj = next((obj for obj in envelope.extracted_objects if object_id in {obj.object_id, obj.pending_ref_id}), None)
        if original_obj is None:
            return {}
        root = original_obj.metadata["validation_history"]["target_id"]
        eligible = False
        for unit in manifest["units"]:
            if not unit["eligible"]:
                continue
            if unit["selected"] == "baseline" and unit["target_id"] == root:
                eligible = True
            elif unit.get("attempt_id"):
                frozen = store._content(db, store._fact(db, artifact_id, unit["attempt_id"], kind="attempt"))["input"]
                binding_fact = store._fact(db, artifact_id, frozen["target_id"], kind="target")
                binding = store._content(db, binding_fact)
                request = frozen["request"]
                destinations = {**request["expected_result_fields"], **(request.get("optional_result_fields") or {})}
                allowed = set(unit["decision_unit"]["fields"]) if unit.get("decision_unit") else set(destinations)
                current_target_path = anchored_path(original_obj.metadata["validation_history"],
                    {"target_id": binding_fact.parent_id, "suffix": []}) if binding.get("object_target") == root else ""
                if binding.get("object_target") == root and any(
                    slot in allowed and isinstance(path, str) and any(_overlap(rebind_output_path(path, request["target"].get("field_path"), current_target_path), member) for member in member_paths)
                    for slot, path in destinations.items()):
                    eligible = True
                if original_obj.metadata.get("selected_contribution", {}).get("completion_id") == unit["selected"]:
                    eligible = True
        if not eligible:
            return {}
        pack = resolve_curation_domain_pack_by_id(envelope.domain_pack_id)
        if pack is None:
            raise store.HistoryConflict("Underlying selected domain pack is unavailable")
        profile = resolve_envelope_profile_validation(envelope, pack, db=db, user_id=scope.owner_id,
            active_group_ids=authenticated_groups)
        result = rebuild_selected_envelope(db, scope, artifact_id, envelope=envelope,
            manifest=manifest, domain_pack=pack, profile_context=profile, apply_curator=False,
            history=envelope.history)
        obj = next((obj for obj in result.extracted_objects if object_id in {obj.object_id, obj.pending_ref_id}), None)
        if obj is None:
            return {}
        from src.schemas.domain_envelope import parse_field_path
        if companion_updates_out is not None and companion_paths:
            from src.lib.domain_envelopes.patches import ABSENT_COMPANION

            for cpath in companion_paths:
                cval = obj.payload
                try:
                    for part in parse_field_path(cpath):
                        cval = cval[part]
                except KeyError:
                    companion_updates_out[cpath] = ABSENT_COMPANION
                    continue
                except (IndexError, TypeError):
                    continue
                companion_updates_out[cpath] = deepcopy(cval)
        value = obj.payload
        try:
            for part in parse_field_path(value_path) if value_path != "" else []:
                value = value[part]
        except (KeyError, IndexError, TypeError):
            return {}
        return deepcopy(value) if isinstance(value, dict) else {}
