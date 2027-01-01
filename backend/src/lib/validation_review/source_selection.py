"""Supervisor-authorized source contributions with structural conflict checks.

The runtime callback resolves actual binding inputs and commits coverage/projection
within this transaction. It cannot be supplied by the model or perform provider IO.
"""
from copy import deepcopy
from uuid import NAMESPACE_URL, uuid5
from sqlalchemy import select

from src.lib.validation_history import store, selections
from src.lib.validation_history.curator_authority import active_overlays, anchored_path
from src.lib.validation_history.evidence_labels import bind_evidence_labels
from src.models.sql.validation_history import ValidationFact
from src.schemas.domain_envelope import CuratableObjectEnvelope, ObjectRef, parse_field_path
from src.schemas.validation_followup import FollowupEntryResult
from . import admission, source_projection, source_inputs
from .audit import append_fact
from .decisions import bounded_text
from .record_scope import allowed_units, review_ready


class StructuralRefusal(store.HistoryConflict):
    """A selection names a proposal or field stored as not selectable; issues say why."""

    def __init__(self, message, issues):
        super().__init__(message)
        self.issues = issues


def selected_entries(db, artifact_id):
    selected = {}
    for fact in db.scalars(select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id,
        ValidationFact.kind == "extraction_source_selection").order_by(ValidationFact.sequence)):
        selected[fact.target_id] = (fact, store._content(db, fact))
    return selected


def selection_facts(db, artifact_id):
    """All extraction source selections for an artifact in immutable sequence order."""
    return [(fact, store._content(db, fact)) for fact in db.scalars(select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id,
        ValidationFact.kind == "extraction_source_selection").order_by(ValidationFact.sequence))]


def _entry_matches_supplied(
    db,
    artifact_id,
    current: dict,
    supplied: dict,
    *,
    followup_request_id: str,
) -> bool:
    """Compare current vs supplied entry, ignoring only child-synced evidence from the same request."""
    cur_payload = current["payload"]
    cur_vh = current["metadata"]["validation_history"]
    cur_eids = list(current.get("evidence_record_ids") or ())
    sup_payload = supplied["payload"]
    sup_vh = supplied["metadata"]["validation_history"]
    sup_eids = list(supplied.get("evidence_record_ids") or ())
    if (cur_payload, cur_vh, cur_eids) == (sup_payload, sup_vh, sup_eids):
        return True
    cur_payload = deepcopy(cur_payload)
    cur_vh = deepcopy(cur_vh)
    synced_eids: set[str] = set()
    elements = cur_vh.get("elements", {}).get("evidence_record_ids")
    if (
        isinstance(elements, list)
        and isinstance(cur_payload, dict)
        and isinstance(cur_payload.get("evidence_record_ids"), list)
        and len(elements) == len(cur_payload["evidence_record_ids"])
    ):
        sup_elements = set(sup_vh.get("elements", {}).get("evidence_record_ids") or ())
        kept_ids = []
        kept_tids = []
        for eid, tid in zip(cur_payload["evidence_record_ids"], elements):
            if tid not in sup_elements:
                target_fact = db.scalar(select(ValidationFact).where(
                    ValidationFact.artifact_id == artifact_id,
                    ValidationFact.kind == "target",
                    ValidationFact.id == tid,
                ))
                origin = (store._shared_content(db, target_fact).get("origin") or {}) if target_fact is not None else {}
                if (
                    origin.get("kind") == "extraction_contribution"
                    and origin.get("synced_from_child") is True
                    and origin.get("followup_request_id") == followup_request_id
                ):
                    synced_eids.add(eid)
                    continue
            kept_ids.append(eid)
            kept_tids.append(tid)
        cur_payload["evidence_record_ids"] = kept_ids
        cur_vh["elements"]["evidence_record_ids"] = kept_tids
    synced_by_request = current.get("metadata", {}).get("synced_child_evidence_by_request")
    if isinstance(synced_by_request, dict):
        synced_eids.update(synced_by_request.get(followup_request_id) or ())
    sup_eid_set = set(sup_eids)
    stripped_cur_eids = [
        eid for eid in cur_eids if not (eid in synced_eids and eid not in sup_eid_set)
    ]
    if synced_eids and isinstance(cur_vh.get("evidence_label_anchors"), dict):
        sup_anchors = sup_vh.get("evidence_label_anchors") or {}
        for eid in synced_eids:
            if eid not in sup_anchors:
                cur_vh["evidence_label_anchors"].pop(eid, None)
        if not cur_vh["evidence_label_anchors"] and "evidence_label_anchors" not in sup_vh:
            cur_vh.pop("evidence_label_anchors", None)
    return (cur_payload, cur_vh, stripped_cur_eids) == (sup_payload, sup_vh, sup_eids)


def _sync_payload_evidence_ids(
    db,
    artifact_id,
    entry_dict,
    *,
    contribution_id,
    original_entry: dict | None = None,
    synced_from_child: bool = False,
    followup_request_id: str | None = None,
) -> list[str]:
    """Reconcile payload.evidence_record_ids and stable element targets to exact object order.

    When ``original_entry`` is supplied, surviving evidence IDs preserve their immutable
    pre-proposal element target IDs, genuinely new targets allocated by
    ``source_projection.plan`` are reused for new evidence IDs, and synthetic targets are
    allocated only for remaining unmatched evidence IDs.
    """
    payload = entry_dict.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("evidence_record_ids"), list):
        return []
    desired_ids = list(dict.fromkeys(entry_dict.get("evidence_record_ids") or ()))
    current_ids = list(payload["evidence_record_ids"])
    refs = entry_dict["metadata"]["validation_history"]
    field_target = refs.get("fields", {}).get("evidence_record_ids")
    current_elements = list(refs.get("elements", {}).get("evidence_record_ids") or ()) if field_target is not None else None

    baseline_entry = original_entry if original_entry is not None else entry_dict
    baseline_payload = baseline_entry.get("payload") or {}
    baseline_ids = (
        list(baseline_payload["evidence_record_ids"])
        if isinstance(baseline_payload, dict) and isinstance(baseline_payload.get("evidence_record_ids"), list)
        else []
    )
    baseline_elements = (
        list(baseline_entry["metadata"]["validation_history"].get("elements", {}).get("evidence_record_ids") or ())
        if field_target is not None
        else None
    )
    if (
        current_ids == desired_ids
        and current_ids == baseline_ids
        and (current_elements is None or current_elements == baseline_elements)
    ):
        return []

    existing_by_eid: dict[str, list[str]] = {}
    baseline_element_set = set(baseline_elements or ())
    if baseline_elements is not None and len(baseline_elements) == len(baseline_ids):
        for eid, tid in zip(baseline_ids, baseline_elements):
            existing_by_eid.setdefault(eid, []).append(tid)

    planned_new_by_eid: dict[str, list[str]] = {}
    if current_elements is not None and len(current_elements) == len(current_ids):
        for eid, tid in zip(current_ids, current_elements):
            if tid not in baseline_element_set:
                planned_new_by_eid.setdefault(eid, []).append(tid)

    new_elements: list[str] = []
    origin = {
        "kind": "extraction_contribution",
        "contribution_id": contribution_id,
        "predecessor_ids": [],
        **(
            {"synced_from_child": True, "followup_request_id": followup_request_id}
            if synced_from_child
            else {}
        ),
    }
    for idx, eid in enumerate(desired_ids):
        if field_target is not None:
            reusable = existing_by_eid.get(eid)
            planned_reusable = planned_new_by_eid.get(eid)
            if reusable:
                tid = reusable.pop(0)
            elif planned_reusable:
                tid = planned_reusable.pop(0)
            else:
                tid = str(uuid5(
                    NAMESPACE_URL,
                    f"extraction-contribution:{contribution_id}:evidence-element:{field_target}:{eid}",
                ))
                if db.scalar(select(ValidationFact.id).where(
                    ValidationFact.artifact_id == artifact_id,
                    ValidationFact.id == tid,
                )) is None:
                    store._append(
                        db, artifact_id,
                        operation_id="contributed-target:" + tid,
                        kind="target",
                        fact_id=tid,
                        parent_id=field_target,
                        body={
                            "initial_path": f"evidence_record_ids[{idx}]",
                            "value": eid,
                            "object_target": refs["target_id"],
                            "origin": origin,
                        },
                    )
            new_elements.append(tid)

    payload["evidence_record_ids"] = desired_ids
    retired: list[str] = []
    if field_target is not None:
        refs.setdefault("elements", {})["evidence_record_ids"] = new_elements
        kept = set(new_elements)
        retired = [tid for tid in (current_elements or ()) if tid not in kept]
    return retired


def _is_supporting_object(db, envelope, obj: CuratableObjectEnvelope, *, user_id) -> bool:
    """Use the domain-pack materializer role resolver directly."""
    from src.lib.domain_packs.materialization import has_no_review_row

    return has_no_review_row(db, envelope, obj, active_group_ids=None, user_id=user_id)


def _is_quote_object(obj: CuratableObjectEnvelope) -> bool:
    return (
        obj.object_role in {"metadata_only", "evidence_quote"}
        and isinstance(obj.payload, dict)
        and "evidence_record_id" in obj.payload
        and "verified_quote" in obj.payload
    )


def _build_quote_payload(evidence_id: str, evidence_record: dict) -> dict | None:
    quote = str(evidence_record.get("verified_quote") or "").strip()
    if not quote:
        return None
    payload: dict = {
        "evidence_record_id": evidence_id,
        "verified_quote": quote,
    }
    for field_name in ("entity", "page", "section", "subsection", "chunk_id", "figure_reference"):
        value = evidence_record.get(field_name)
        if value is not None and not (isinstance(value, str) and not value.strip()):
            payload[field_name] = deepcopy(value)
    return payload


def _allocate_unique_ref_id(base: str, used: set[str]) -> str:
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}-{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _sync_metadata_evidence_records(metadata: dict, evidence_ids: list[str], evidence: dict) -> dict[str, int]:
    """Append selected evidence to metadata.evidence_records and extraction_metadata.evidence_records."""
    from src.lib.domain_packs.evidence_snapshot import EvidenceSnapshot

    records = metadata.setdefault("evidence_records", [])
    by_id = {record["evidence_record_id"]: record for record in records if isinstance(record, dict) and "evidence_record_id" in record}
    extraction_meta = metadata.get("extraction_metadata")
    extraction_records = (
        extraction_meta.get("evidence_records")
        if isinstance(extraction_meta, dict) and isinstance(extraction_meta.get("evidence_records"), list)
        else None
    )
    extraction_by_id = (
        {record["evidence_record_id"]: record for record in extraction_records if isinstance(record, dict) and "evidence_record_id" in record}
        if extraction_records is not None
        else {}
    )
    for evidence_id in evidence_ids:
        chosen_record = evidence[evidence_id]
        existing_all = [*records, *(extraction_records or ())]
        resolved, error = EvidenceSnapshot([*existing_all, chosen_record]).resolve(evidence_id)
        if error:
            raise store.HistoryConflict("Selected evidence conflicts with existing immutable evidence")
        if evidence_id not in by_id:
            records.append(deepcopy(resolved))
            by_id[evidence_id] = resolved
        if extraction_records is not None and evidence_id not in extraction_by_id:
            extraction_records.append(deepcopy(resolved))
            extraction_by_id[evidence_id] = resolved
    if extraction_records is None:
        return {}
    return {
        record["evidence_record_id"]: idx
        for idx, record in enumerate(extraction_records)
        if isinstance(record, dict) and isinstance(record.get("evidence_record_id"), str)
    }


def _sync_owner_quote_objects(
    owner_dict: dict,
    *,
    updated,
    evidence: dict,
    contribution_id: str,
    used_ref_ids: set[str],
    added_quote_ref_ids: set[str],
) -> bool:
    """Materialize missing quote objects matching any existing quote-object pattern on owner."""
    objects_by_key = {
        key: obj for obj in updated.extracted_objects for key in obj.ref_keys()
    }
    existing_quotes = []
    for raw_ref in owner_dict.get("object_refs") or ():
        ref = ObjectRef.model_validate(raw_ref)
        referenced = objects_by_key.get(ref.ref_key())
        if referenced is not None and _is_quote_object(referenced):
            existing_quotes.append(referenced)
    if not existing_quotes:
        return False
    template = existing_quotes[0]
    covered_eids = {str(q.payload.get("evidence_record_id") or "") for q in existing_quotes}
    changed = False
    for eid in owner_dict.get("evidence_record_ids") or ():
        if eid in covered_eids or eid not in evidence:
            continue
        quote_payload = _build_quote_payload(eid, evidence[eid])
        if quote_payload is None:
            continue
        quote_ref_id = _allocate_unique_ref_id(
            f"evidence-quote-{contribution_id[:8]}-{eid}", used_ref_ids
        )
        clean_metadata = {
            k: deepcopy(v) for k, v in template.metadata.items() if k != "validation_history"
        }
        new_quote = CuratableObjectEnvelope(
            object_type=template.object_type,
            object_role=template.object_role,
            pending_ref_id=quote_ref_id,
            status=template.status,
            definition_state=template.definition_state,
            model_ref=template.model_ref,
            schema_ref=deepcopy(template.schema_ref),
            payload=quote_payload,
            evidence_record_ids=[eid],
            metadata=clean_metadata,
        )
        updated.extracted_objects.append(new_quote)
        added_quote_ref_ids.add(quote_ref_id)
        owner_dict.setdefault("object_refs", []).append(
            ObjectRef(pending_ref_id=quote_ref_id, object_type=template.object_type).model_dump(
                mode="json", exclude_none=True
            )
        )
        covered_eids.add(eid)
        changed = True
    return changed


def _sync_verified_evidence_metadata_refs(
    entry_dict: dict,
    new_eids: list[str],
    extraction_ev_positions: dict[str, int],
) -> None:
    if not new_eids or not extraction_ev_positions:
        return
    metadata_refs = entry_dict.get("metadata_refs")
    if not isinstance(metadata_refs, list) or not any(
        isinstance(ref, dict) and ref.get("role") == "verified_evidence" for ref in metadata_refs
    ):
        return
    existing_paths = {
        ref.get("metadata_path") for ref in metadata_refs if isinstance(ref, dict)
    }
    for eid in new_eids:
        position = extraction_ev_positions.get(eid)
        if position is None:
            continue
        path = f"evidence_records[{position}]"
        if path not in existing_paths:
            metadata_refs.append({"metadata_path": path, "role": "verified_evidence"})
            existing_paths.add(path)


def _overlap(left, right):
    return left[:len(right)] == right or right[:len(left)] == left


def _saved_selection_response(db, ep, context, *, operation_id, contribution_ref, field_paths,
                              evidence_ids, expected_source_sha, reason):
    bounded_text(operation_id, ep.policy["instruction_chars"], "Operation ID")
    bounded_text(reason, ep.policy["instruction_chars"], "Selection reason")
    op_key = ep.id + ":" + operation_id
    identity = {"actor": {"type": context.actor_type, "id": context.actor_id},
                "episode_id": ep.id, "contribution": contribution_ref, "fields": field_paths,
                "evidence": evidence_ids, "source_sha": expected_source_sha, "reason": reason}
    existing = db.scalar(select(ValidationFact).where(
        ValidationFact.artifact_id == ep.artifact_id,
        ValidationFact.operation_id == "source-selection-response:" + op_key))
    if existing is not None:
        body = store._content(db, existing)
        if body["identity"] != store.canonical(identity)[1]:
            raise store.HistoryConflict("Source selection identity conflict")
        return op_key, identity, body["response"]
    return op_key, identity, None


def select_in_transaction(db, context, *, operation_id, contribution_ref, field_paths,
                          evidence_ids, expected_source_sha, reason, source_envelope,
                          rebuild_inputs, publish):
    """Callbacks supply trusted code, not values/identities chosen by the supervisor."""
    ep, _ = admission.lock_episode(db, context.history_scope, context.episode_id, require_open=False)
    artifact_id = ep.artifact_id
    op_key, identity, saved_response = _saved_selection_response(
        db, ep, context, operation_id=operation_id, contribution_ref=contribution_ref,
        field_paths=field_paths, evidence_ids=evidence_ids,
        expected_source_sha=expected_source_sha, reason=reason)
    if saved_response is not None:
        return saved_response
    ep, _ = admission.lock_episode(db, context.history_scope, context.episode_id)
    if callable(source_envelope):
        source_envelope = source_envelope()
    if selections.source_state_digest(db, artifact_id) != expected_source_sha:
        raise store.HistoryConflict("Source selection version changed")
    contribution = store._fact(db, artifact_id, contribution_ref["fact_id"], kind="extraction_contribution")
    if contribution.body_sha != contribution_ref["sha256"]:
        raise store.HistoryConflict("Contribution reference changed")
    store._require_active_target(db, artifact_id, contribution.target_id)
    from .specialist_context import entry_coverage
    episode_body = selections.effective_episode(db, store._fact(db, artifact_id, ep.id))
    _, descendants = entry_coverage(db, artifact_id, [contribution.target_id])
    if not descendants.intersection(allowed_units(episode_body)):
        raise store.HistoryAccessError("Source contribution is outside the requested record scope")
    body = store._content(db, contribution)
    if body.get("selectable") is False:
        raise StructuralRefusal("This proposal is not selectable (structural failure: " + body["structural_failure"] + ")",
                                body.get("structural_issues") or [])
    refused = [path for path in field_paths if path in body.get("unselectable_fields", {})]
    if refused:
        raise StructuralRefusal(
            "These proposed fields are not selectable: " + "; ".join(
                f"{path} ({body['unselectable_fields'][path]['structural_failure']})" for path in refused),
            [issue for path in refused for issue in body["unselectable_fields"][path]["issues"]])
    together = [path for path in field_paths if any(
        other != path and _overlap(parse_field_path(path), parse_field_path(other)) for other in field_paths)]
    if together:
        raise StructuralRefusal("These proposed fields overlap and cannot be selected together: "
                                + "; ".join(together), [
            {"candidate_id": contribution.target_id, "field_path": path, "reason": "overlapping_fields",
             "expected": "fields that do not contain one another",
             "message": "Select one of the overlapping fields, not both."} for path in together])
    proposal = FollowupEntryResult.model_validate(body["proposal"])
    if proposal.outcome == "propose_retirement":
        raise store.HistoryConflict("Use the explicit record retirement decision tool")
    offered = {item.field_path: item for item in proposal.proposed_values}
    if (not field_paths and not evidence_ids or len(field_paths) != len(set(field_paths))
            or len(evidence_ids) != len(set(evidence_ids)) or not set(field_paths).issubset(offered)):
        raise store.HistoryConflict("Selection must name distinct proposed fields or evidence")
    evidence = {item["record"]["evidence_record_id"]: item["record"] for item in body["evidence"]}
    required = {ref for path in field_paths for ref in offered[path].evidence_record_ids}
    if not set(evidence_ids).issubset(evidence) or not required.issubset(evidence_ids):
        raise store.HistoryConflict("Select the exact evidence attached to the proposed fields")
    matches = [obj for obj in source_envelope.extracted_objects
               if obj.metadata["validation_history"]["target_id"] == contribution.target_id]
    if len(matches) != 1:
        raise store.HistoryAccessError("Contribution entry is outside the current source")
    original = matches[0].model_dump(mode="json")
    supplied_fact = store._fact(db, artifact_id, body["context_ref"]["fact_id"], kind="specialist_context")
    if supplied_fact.body_sha != body["context_ref"]["sha256"]:
        raise store.HistoryConflict("Contribution input reference changed")
    supplied = store._content(db, supplied_fact)["current_selected_entries"][contribution.target_id]
    if not _entry_matches_supplied(
        db, artifact_id, original, supplied, followup_request_id=contribution.parent_id
    ):
        raise store.HistoryConflict("The entry changed after this extractor proposal")
    for _, overlay in active_overlays(db, artifact_id):
        for change in overlay["changes"]:
            if change["target_id"] == contribution.target_id:
                protected = parse_field_path(anchored_path(original["metadata"]["validation_history"], change["anchor"]))
                if any(_overlap(parse_field_path(path), protected) for path in field_paths):
                    raise store.HistoryConflict("Source proposal overlaps an authoritative curator edit")
    before_inputs = rebuild_inputs(db, source_envelope)
    chosen = [offered[path] for path in field_paths]
    from .extraction_results import saved_structure
    structure = saved_structure(db, body["extractor_receipt"]["execution_receipt"])
    planned = source_projection.plan(original, chosen, contribution_id=contribution.id, structure=structure)
    for addition in planned["additions"]:
        store._append(db, artifact_id, operation_id="contributed-target:" + addition["id"],
            kind="target", body=addition["body"], fact_id=addition["id"], parent_id=addition["parent_id"])
    selected = planned["entry"]
    new_target_eids = [key for key in evidence_ids if key not in original["evidence_record_ids"]]
    bind_evidence_labels(selected["metadata"]["validation_history"],
                         (evidence[key] for key in new_target_eids))
    selected["evidence_record_ids"] = list(dict.fromkeys([*selected["evidence_record_ids"], *evidence_ids]))
    extra_retired_ids = _sync_payload_evidence_ids(
        db, artifact_id, selected, contribution_id=contribution.id, original_entry=original
    )
    if extra_retired_ids:
        retired_set = set(extra_retired_ids)
        anchors = selected["metadata"]["validation_history"].get("evidence_label_anchors")
        if isinstance(anchors, dict):
            for eid in list(anchors):
                mapping = anchors[eid]
                for label_path in [
                    p for p, anchor in mapping.items()
                    if isinstance(anchor, dict) and anchor.get("target_id") in retired_set
                ]:
                    del mapping[label_path]
                if not mapping:
                    del anchors[eid]
    bind_evidence_labels(selected["metadata"]["validation_history"],
                         (evidence[key] for key in new_target_eids))
    surviving_evidence_targets = set(
        selected["metadata"]["validation_history"].get("elements", {}).get("evidence_record_ids") or ()
    )
    all_retired_ids = sorted(
        (set(planned["retired_ids"]) | set(extra_retired_ids)) - surviving_evidence_targets
    )
    if all_retired_ids:
        store.apply_decisions_in_transaction(db, context.history_scope, artifact_id,
            operation_id="source-retire:" + op_key, actor=identity["actor"], entries=[{
                "target_id": target, "expected_version": store._current(db, artifact_id, target)["version"],
                "action": "retire", "reason": reason} for target in all_retired_ids])
    selected["metadata"]["selected_extractor_contribution"] = contribution_ref
    updated = source_envelope.model_copy(deep=True)
    extraction_ev_positions = _sync_metadata_evidence_records(
        updated.metadata, evidence_ids, evidence
    )
    _sync_verified_evidence_metadata_refs(selected, new_target_eids, extraction_ev_positions)
    target_index = None
    for index, obj in enumerate(updated.extracted_objects):
        if obj.metadata["validation_history"]["target_id"] == contribution.target_id:
            updated.extracted_objects[index] = type(obj).model_validate(selected)
            target_index = index
            break
    assert target_index is not None
    target_obj = updated.extracted_objects[target_index]
    used_ref_ids = {
        ref for obj in updated.extracted_objects
        for ref in (obj.pending_ref_id, obj.object_id) if ref
    }
    added_quote_ref_ids: set[str] = set()
    synced_entries: dict[str, dict] = {}
    if evidence_ids:
        # Directly selected owner objects that declare quote-object refs also get missing quote objects.
        if _sync_owner_quote_objects(
            selected,
            updated=updated,
            evidence=evidence,
            contribution_id=contribution.id,
            used_ref_ids=used_ref_ids,
            added_quote_ref_ids=added_quote_ref_ids,
        ):
            updated.extracted_objects[target_index] = type(target_obj).model_validate(selected)
            target_obj = updated.extracted_objects[target_index]

        target_ref_keys = set(target_obj.ref_keys())
        referrers = [
            (idx, candidate)
            for idx, candidate in enumerate(updated.extracted_objects)
            if idx != target_index
            and any(ref.ref_key() in target_ref_keys for ref in candidate.object_refs)
        ]
        # Propagate evidence only from an exclusively owned supporting child
        # (non-review-row object with a single referrer) via declared object_refs,
        # never from shared metadata objects or shared validated_reference objects.
        propagate_to_parents = (
            len(referrers) == 1
            and _is_supporting_object(
                db, updated, target_obj, user_id=context.history_scope.owner_id
            )
        )
        if propagate_to_parents:
            for parent_idx, parent_obj in referrers:
                parent_dict = parent_obj.model_dump(mode="json")
                parent_target_id = parent_dict["metadata"]["validation_history"]["target_id"]
                parent_new_eids = [
                    eid for eid in evidence_ids if eid not in parent_dict["evidence_record_ids"]
                ]
                parent_changed = False
                if parent_new_eids:
                    parent_dict["evidence_record_ids"] = list(
                        dict.fromkeys([*parent_dict["evidence_record_ids"], *parent_new_eids])
                    )
                    _sync_payload_evidence_ids(
                        db,
                        artifact_id,
                        parent_dict,
                        contribution_id=contribution.id,
                        synced_from_child=True,
                        followup_request_id=contribution.parent_id,
                    )
                    bind_evidence_labels(
                        parent_dict["metadata"]["validation_history"],
                        (evidence[key] for key in parent_new_eids),
                    )
                    _sync_verified_evidence_metadata_refs(
                        parent_dict, parent_new_eids, extraction_ev_positions
                    )
                    by_req = dict(parent_dict["metadata"].get("synced_child_evidence_by_request") or {})
                    by_req[contribution.parent_id] = list(
                        dict.fromkeys([*(by_req.get(contribution.parent_id) or ()), *parent_new_eids])
                    )
                    parent_dict["metadata"]["synced_child_evidence_by_request"] = by_req
                    parent_changed = True
                if _sync_owner_quote_objects(
                    parent_dict,
                    updated=updated,
                    evidence=evidence,
                    contribution_id=contribution.id,
                    used_ref_ids=used_ref_ids,
                    added_quote_ref_ids=added_quote_ref_ids,
                ):
                    parent_changed = True
                if parent_changed:
                    parent_dict["metadata"]["synced_extractor_contribution"] = contribution_ref
                    updated.extracted_objects[parent_idx] = type(parent_obj).model_validate(parent_dict)
                    synced_entries[parent_target_id] = parent_dict

    added_object_dicts: list[dict] = []
    if added_quote_ref_ids:
        from src.lib.validation_history.runtime import attach_object_targets_in_transaction

        updated = attach_object_targets_in_transaction(
            db,
            updated,
            artifact_id,
            updated.metadata["validation_history"]["target_id"],
            origin={
                "kind": "extraction_contribution",
                "contribution_id": contribution.id,
                "derived_evidence_quote": True,
            },
        )
        added_object_dicts = [
            obj.model_dump(mode="json")
            for obj in updated.extracted_objects
            if obj.pending_ref_id in added_quote_ref_ids
        ]

    selection_body = {
        "identity": identity,
        "entry": selected,
        "evidence": [evidence[key] for key in evidence_ids],
        "relationships": planned["relationships"],
        "retired_ids": all_retired_ids,
    }
    if synced_entries:
        selection_body["synced_entries"] = synced_entries
    if added_object_dicts:
        selection_body["added_objects"] = added_object_dicts
    selection = append_fact(db, artifact_id, operation_id="source-selection:" + op_key,
        kind="extraction_source_selection", target_id=contribution.target_id, parent_id=contribution.id,
        body=selection_body)
    from src.lib.validation_history.runtime import reconcile_absent_binding_targets
    reconcile_absent_binding_targets(db, context.history_scope, artifact_id,
        updated.extracted_objects, operation_id=op_key, actor=identity["actor"], reason=reason)
    after_inputs = rebuild_inputs(db, updated)
    changed = source_inputs.update(db, artifact_id, operation_id=op_key,
                                   before=before_inputs, after=after_inputs, selection_id=selection.id)
    publication = publish(db, updated, after_inputs, changed, selection.id)
    if ep.state == "open":
        manifest = selections.manifest_in_transaction(db, context.history_scope, artifact_id, episode_id=ep.id)
        if review_ready(manifest):
            ep.state = "complete"
    response = {"selection_id": selection.id, "affected_bindings": changed, "publication": publication}
    append_fact(db, artifact_id, operation_id="source-selection-response:" + op_key,
        kind="source_selection_response", parent_id=selection.id,
        body={"identity": identity, "response": response})
    return response
