"""Explicit curator value overlays and version-scoped revalidation authority.

Overlays never rewrite extraction targets. They are replayed after selected
validator output until an authorized, accepted replacement supersedes them.
"""
from copy import deepcopy
from sqlalchemy import select
from src.models.sql.validation_history import ValidationFact
from src.schemas.domain_envelope import parse_field_path
from . import store


def _facts(db, artifact_id, kind, through_sequence=None):
    query = select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id, ValidationFact.kind == kind,
    )
    if through_sequence is not None:
        query = query.where(ValidationFact.sequence <= through_sequence)
    return db.scalars(query.order_by(ValidationFact.sequence))



def _path(parts):
    result = ""
    for part in parts:
        result += f"[{part}]" if isinstance(part, int) else (("." if result else "") + part)
    return result


def _parts(path):
    """Internal value containers may name the object root; public paths stay strict."""
    return [] if path == "" else parse_field_path(path)


def anchor_for_path(refs, path):
    parts = _parts(path)
    for length in range(len(parts), 0, -1):
        prefix = _path(parts[:length])
        target = refs["fields"].get(prefix)
        index = parts[length - 1]
        if target is None and isinstance(index, int):
            ids = refs["elements"].get(_path(parts[:length - 1]), [])
            target = ids[index] if 0 <= index < len(ids) else None
        if target is not None:
            return {"target_id": target, "suffix": list(parts[length:])}
    return {"target_id": refs["target_id"], "suffix": list(parts)}


def list_item_anchor_for_path(refs, path):
    """Bind a label's suffix to its deepest existing list item."""
    parts = _parts(path)
    for length in range(len(parts), 0, -1):
        if isinstance(parts[length - 1], int):
            anchor = anchor_for_path(refs, _path(parts[:length]))
            if anchor["suffix"]:
                continue  # An outer list item can still carry the missing suffix.
            return {"target_id": anchor["target_id"], "suffix": list(parts[length:])}
    return None


def path_for_active_anchor(refs, anchor):
    """Current address of a stable target, or None when it has left the projection."""
    if anchor["target_id"] == refs["target_id"]:
        return _path(anchor["suffix"])
    for path, target in refs["fields"].items():
        if target == anchor["target_id"]:
            return _path([*parse_field_path(path), *anchor["suffix"]])
    for path, targets in refs["elements"].items():
        if anchor["target_id"] in targets:
            return _path([*parse_field_path(path), targets.index(anchor["target_id"]), *anchor["suffix"]])
    return None


def anchored_path(refs, anchor):
    path = path_for_active_anchor(refs, anchor)
    if path is None:
        raise store.HistoryConflict("Curator value anchor is no longer in this projection")
    return path



def rebind_output_path(path, old_target_path, current_target_path):
    """Move indexed addresses with their stable selected target, without matching text."""
    original = parse_field_path(path)
    old = parse_field_path(old_target_path) if old_target_path else []
    current = parse_field_path(current_target_path) if current_target_path else []
    rebound = list(original)
    for index, part in enumerate(old):
        if isinstance(part, int) and index < len(original) and index < len(current) and original[:index] == old[:index]:
            rebound[index] = current[index]
    return _path(rebound)


def overlay_refs(refs_by_target, refs_by_object, body):
    """The current object an edit applies to, or None when it is not in the projection.

    An edit on a validated reference follows that reference by its exact object ID
    (fixed by type and canonical ID) when another validator run materializes the
    same reference under a new target (Chris, 2026-11-09). Any other edit stays on
    its own target. No value or text is compared.
    """
    refs = refs_by_target.get(body["target_id"])
    if refs is None and body.get("contributor_completion_id") is not None:
        refs = refs_by_object.get(body["object_id"])
    return refs


def overlay_path(refs, body, anchor, recorded_path):
    """An anchor resolves on its own target; on a re-materialized reference, the recorded path does."""
    return anchored_path(refs, anchor) if refs["target_id"] == body["target_id"] else recorded_path


def projection_refs(envelope):
    """Each object's stable references, by its root target and by its exact object identity."""
    by_target, by_object = {}, {}
    for obj in envelope.extracted_objects:
        refs = obj.metadata["validation_history"]
        by_target[refs["target_id"]] = refs
        by_object[obj.object_id or obj.pending_ref_id] = refs
    return by_target, by_object


def bind_patch_anchors(envelope, body):
    body = deepcopy(body)
    refs = {obj.metadata["validation_history"]["target_id"]: obj.metadata["validation_history"]
            for obj in envelope.extracted_objects}
    body["anchor"] = anchor_for_path(refs[body["target_id"]], body["value_path"])
    for change in body["changes"]:
        change["anchor"] = anchor_for_path(refs[change["target_id"]], change["path"])
    return body

def active_overlays(db, artifact_id, *, through_sequence=None):
    heads = {}
    released = {item for fact in _facts(db, artifact_id, "curator_revalidation_release", through_sequence)
                for item in store._content(db, fact)["overlay_ids"]}
    superseded = set()
    for fact in _facts(db, artifact_id, "curator_value", through_sequence):
        body = store._content(db, fact)
        heads[(body["anchor"]["target_id"], tuple(body["anchor"]["suffix"]))] = (fact, body)
        superseded.update(body.get("supersedes", ()))
    active = []
    for fact, body in heads.values():
        if fact.id in released or fact.id in superseded or body["action"] == "withdraw_override":
            continue
        try:
            store._require_active_target(db, artifact_id, body["anchor"]["target_id"])
        except store.HistoryConflict:
            continue  # Retiring a source also retires its override; history remains.
        active.append((fact, body))
    return sorted(active, key=lambda item: item[0].sequence)


def has_active_overlay(db, envelope, object_id, path):
    """Server-only authority context for a subsequent curator edit."""
    history = envelope.metadata.get("validation_history")
    if history is None:
        return False
    obj = next((obj for obj in envelope.extracted_objects
                if object_id in {obj.object_id, obj.pending_ref_id}), None)
    if obj is None:
        return False
    refs = obj.metadata.get("validation_history")
    if refs is None:
        return False
    by_target, by_object = projection_refs(envelope)
    return any((overlay_refs(by_target, by_object, body) or {}).get("target_id") == refs["target_id"] and
               _overlap(overlay_path(refs, body, body["anchor"], body["value_path"]), path)
               for _, body in active_overlays(db, history["artifact_id"]))


def record_patch(db, scope, artifact_id, *, event_id, actor_id, body):
    # One fact per independent change keeps authorization and replacement exact.
    # Declared compound identities and their mirrors are the only atomic group.
    body = {**body, "source_event_id": event_id}
    if body.get("atomic"):
        return _record_patch_unit(db, scope, artifact_id, event_id=event_id, actor_id=actor_id, body=body)
    ids = []
    for index, change in enumerate(body["changes"]):
        unit = {**deepcopy(body), "anchor": deepcopy(change["anchor"]),
                "value_path": change["path"], "changes": [deepcopy(change)],
                "source_event_id": event_id, "atomic": False}
        ids.append(_record_patch_unit(db, scope, artifact_id, event_id=f"{event_id}:change:{index}", actor_id=actor_id, body=unit))
    return ids[0] if ids else None


def _record_patch_unit(db, scope, artifact_id, *, event_id, actor_id, body):
    from .selections import _lock_artifact
    _lock_artifact(db, scope, artifact_id, write=True)
    if actor_id != scope.owner_id:
        raise store.HistoryAccessError("Curator authority requires the authenticated owner")
    store._require_active_target(db, artifact_id, body["target_id"])
    body = deepcopy(body)
    active = active_overlays(db, artifact_id)
    if body.get("contributor_completion_id") is not None:
        # A validated reference a new run re-materialized under a new target keeps
        # its earlier edit by exact object ID; a new edit or withdrawal of the same
        # path replaces that earlier edit instead of running beside it.
        body["supersedes"] = sorted(fact.id for fact, old in active
            if old.get("contributor_completion_id") is not None and old["object_id"] == body["object_id"]
            and old["value_path"] == body["value_path"] and old["anchor"]["target_id"] != body["anchor"]["target_id"])
    previous = next((old for _, old in active if old["anchor"] == body["anchor"]), None)
    if previous is not None and body["action"] != "withdraw_override":
        merged = deepcopy(previous["changes"])
        for change in body["changes"]:
            anchor = change["anchor"]
            child = tuple(anchor["suffix"])
            ancestor = next((old for old in merged if old["anchor"]["target_id"] == anchor["target_id"]
                and len(old["anchor"]["suffix"]) < len(child)
                and child[:len(old["anchor"]["suffix"])] == tuple(old["anchor"]["suffix"])
                and old["present"]), None)
            if ancestor is not None:
                relative = child[len(ancestor["anchor"]["suffix"]):]
                value = ancestor["value"]
                for token in relative[:-1]:
                    value = value[token]
                if change["present"]:
                    value[relative[-1]] = deepcopy(change["value"])
                else:
                    value.pop(relative[-1], None)
                continue
            merged = [old for old in merged if not (old["anchor"]["target_id"] == anchor["target_id"]
                      and tuple(old["anchor"]["suffix"])[:len(child)] == child)]
            merged.append(change)
        body["changes"] = merged
    return store._append(db, artifact_id, operation_id="curator-value:" + event_id,
        kind="curator_value", target_id=body["target_id"],
        body={**deepcopy(body), "actor_id": actor_id}).id


def _atomic_identity_anchors(db, artifact_id, body, checkpoints):
    """Read full identity membership from the exact immutable edit audit.

    Payload diffs omit unchanged members. Checkpoint-local audit append identity
    also avoids trusting a client-supplied patch_id to be globally unique.
    """
    from src.lib.curation_workspace.models import DomainEnvelopeHistory
    from src.lib.domain_envelopes.persistence import load_domain_envelope, DomainEnvelopePersistenceError
    from src.lib.domain_packs.resolvable_values import CURATOR_OVERRIDE_METADATA_KEY
    from src.models.sql.validation_history import ValidationArtifact, ValidationBody

    artifact = db.get(ValidationArtifact, artifact_id)
    baseline = db.get(ValidationBody, artifact.baseline_sha).content["normalized"]
    envelope_id = baseline["envelope_id"]
    event = db.get(DomainEnvelopeHistory, (envelope_id, body.get("source_event_id")))
    if event is None or event.actor_id != artifact.owner_id:
        raise store.HistoryConflict("Atomic curator identity has no exact owned edit event")
    details = event.event_json["details"]
    recorded = details.get("curator_value")
    if recorded is None or any(recorded.get(key) != body[key]
                               for key in ("target_id", "object_id", "value_path", "anchor")):
        raise store.HistoryConflict("Atomic curator identity event does not match its fact")

    def checkpoint(revision):
        key = (envelope_id, revision)
        if key not in checkpoints:
            try:
                checkpoints[key] = load_domain_envelope(db, envelope_id, revision=revision)
            except DomainEnvelopePersistenceError as error:
                raise store.HistoryConflict("Atomic curator identity checkpoint is unavailable") from error
        return checkpoints[key]

    envelope = checkpoint(event.envelope_revision)
    if envelope.metadata["validation_history"]["artifact_id"] != artifact_id:
        raise store.HistoryConflict("Atomic curator identity checkpoint belongs to another artifact")
    indexed = [item for item in envelope.history if item.event_id == event.event_id]
    if len(indexed) != 1 or indexed[0].model_dump(mode="json") != event.event_json:
        raise store.HistoryConflict("Atomic curator identity event does not match its checkpoint")

    def object_at(saved):
        objects = [obj for obj in saved.extracted_objects
                   if (obj.metadata.get("validation_history") or {}).get("target_id") == body["target_id"]]
        if len(objects) != 1:
            raise store.HistoryConflict("Atomic curator identity object is absent from its checkpoint")
        return objects[0]

    obj = object_at(envelope)
    if obj.metadata["validation_history"]["target_id"] != body["target_id"]:
        raise store.HistoryConflict("Atomic curator identity object target changed")
    previous = object_at(checkpoint(event.envelope_revision - 1))
    audits = obj.metadata.get(CURATOR_OVERRIDE_METADATA_KEY, [])
    old_audits = previous.metadata.get(CURATOR_OVERRIDE_METADATA_KEY, [])
    if audits[:len(old_audits)] != old_audits:
        raise store.HistoryConflict("Atomic curator identity audit prefix changed")
    # Draft materialization can edit distinct identities and checkpoint them once.
    # Other audits in this suffix are valid; this event still needs one exact match.
    matching = [audit for audit in audits[len(old_audits):]
                if details.get("patch_id") and audit.get("patch_id") == details["patch_id"]
                and audit.get("field_path") == details.get("field_path")
                and audit.get("value_path") == body["value_path"]
                and audit.get("actor_id") == event.actor_id]
    if len(matching) != 1:
        raise store.HistoryConflict("Atomic curator identity has no unique appended identity audit")
    audit = matching[0]
    if not isinstance(audit.get("identity"), dict) or not audit["identity"]:
        raise store.HistoryConflict("Atomic curator identity has no exact complete identity audit")
    prefix = body["value_path"] + "." if body["value_path"] else ""
    anchors = [anchor_for_path(obj.metadata["validation_history"], prefix + member)
               for member in audit["identity"]]
    for companion_path in sorted((audit.get("companion_updates") or {}).keys()):
        anchors.append(anchor_for_path(obj.metadata["validation_history"], companion_path))
    return anchors


def record_revalidation_intent(binding, *, envelope, episode_id, object_id, field_paths, actor_id, guidance=None):
    """Called only for an explicit authenticated revalidation request."""
    with store.SessionLocal.begin() as db:
        return record_revalidation_intent_in_transaction(db, binding, envelope=envelope,
            episode_id=episode_id, object_id=object_id, field_paths=field_paths, actor_id=actor_id, guidance=guidance)


def revalidation_intents(value):
    return [] if value is None else [value] if isinstance(value, dict) else list(value)


def record_revalidation_intent_in_transaction(db, binding, *, envelope, episode_id, object_id, field_paths, actor_id, guidance=None, through_sequence=None, delegated_targets=()):
    from .selections import _lock_artifact
    _lock_artifact(db, binding.scope, binding.artifact_id, write=True)
    if actor_id != binding.scope.owner_id:
        raise store.HistoryAccessError("Revalidation intent requires the authenticated curator")
    store._fact(db, binding.artifact_id, episode_id, kind="review_episode")
    by_target, by_object = projection_refs(envelope)
    checkpoints = {}
    delegated_list = list(delegated_targets)
    def refs_for(body):
        refs = overlay_refs(by_target, by_object, body)
        if refs is None:
            raise store.HistoryConflict("Curator value anchor is no longer in this projection")
        return refs
    def current_path(body):
        refs = overlay_refs(by_target, by_object, body)
        if refs is None and body.get("contributor_completion_id") is not None:
            # A contributed reference not in the results (its edit is not applied):
            # the edit is still named by the path it was recorded at.
            return body["value_path"]
        return overlay_path(refs_for(body), body, body["anchor"], body["value_path"])
    def matches_overlay_paths(body, target_paths, *, allow_empty_paths):
        if not target_paths:
            return allow_empty_paths
        if body.get("atomic"):
            members = _atomic_identity_anchors(db, binding.artifact_id, body, checkpoints)
            return any(_anchor_covers(db, binding.artifact_id,
                anchor_for_path(refs_for(body), path), member, atomic=True)
                for path in target_paths for member in members)
        return any(_covers(path, current_path(body)) for path in target_paths)
    def authorized_binding_targets_for(body):
        """Return None (unrestricted direct authority), a non-empty set of authorized
        binding target IDs (delegated authority), or False (not authorized).
        """
        if body["object_id"] == object_id:
            return None if matches_overlay_paths(body, field_paths, allow_empty_paths=True) else False
        binding_targets: set[str] = set()
        for delegated in delegated_list:
            if body["target_id"] == delegated["target_id"]:
                if matches_overlay_paths(body, delegated["field_paths"], allow_empty_paths=False):
                    binding_targets.add(delegated["binding_target_id"])
        contributor = body.get("contributor_completion_id")
        if contributor is not None:
            completion = store._fact(db, binding.artifact_id, contributor, kind="completion")
            frozen = store._content(db, store._fact(db, binding.artifact_id, completion.parent_id, kind="attempt"))["input"]
            target = store._content(db, store._fact(db, binding.artifact_id, frozen["target_id"], kind="target"))
            root_id = target.get("object_target")
            if root_id is not None:
                root = store._content(db, store._fact(db, binding.artifact_id, root_id, kind="target"))
                destinations = {**frozen["request"]["expected_result_fields"], **(frozen["request"].get("optional_result_fields") or {})}
                if root["object_ref"] == object_id and (
                    not field_paths
                    or any(isinstance(destination, str) and _overlap(destination, path)
                           for destination in destinations.values() for path in field_paths)
                ):
                    return None
                for delegated in delegated_list:
                    if (root_id == delegated["target_id"]
                            and frozen["target_id"] == delegated["binding_target_id"]
                            and delegated["field_paths"]
                            and any(isinstance(destination, str) and _overlap(destination, path)
                                    for destination in destinations.values() for path in delegated["field_paths"])):
                        binding_targets.add(delegated["binding_target_id"])
        return binding_targets if binding_targets else False

    active = active_overlays(db, binding.artifact_id, through_sequence=through_sequence)
    for _, body in active:
        if body["object_id"] != object_id or body.get("atomic"):
            continue
        path = current_path(body)
        if field_paths and not any(_overlap(path, requested_path) for requested_path in field_paths):
            continue
        nested_scope = any(path != requested_path and _covers(path, requested_path) for requested_path in field_paths)
        nested_edit = any(other["object_id"] == object_id and current_path(other) != path
            and _covers(path, current_path(other)) for _, other in active)
        if nested_scope or nested_edit or any(change.get("structural") or not change["present"]
                or isinstance(change.get("value"), (dict, list)) for change in body["changes"]):
            raise store.HistoryConflict("Revalidation cannot replace the structural curator edit at " + path
                + "; individual-field validation cannot replace this aggregate edit")
    for delegated in delegated_list:
        scope_paths = delegated["field_paths"]
        if not scope_paths:
            continue
        for _, body in active:
            if body["target_id"] != delegated["target_id"] or body.get("atomic"):
                continue
            path = current_path(body)
            if not any(_overlap(path, requested_path) for requested_path in scope_paths):
                continue
            nested_scope = any(path != requested_path and _covers(path, requested_path) for requested_path in scope_paths)
            nested_edit = any(other["target_id"] == delegated["target_id"] and current_path(other) != path
                and _covers(path, current_path(other)) for _, other in active)
            if nested_scope or nested_edit or any(change.get("structural") or not change["present"]
                    or isinstance(change.get("value"), (dict, list)) for change in body["changes"]):
                raise store.HistoryConflict("Revalidation cannot replace the structural curator edit at " + path
                    + "; individual-field validation cannot replace this aggregate edit")
    overlays = []
    overlay_binding_targets: dict[str, list[str]] = {}
    for fact, body in active:
        auth = authorized_binding_targets_for(body)
        if auth is False:
            continue
        overlays.append((fact, body))
        if isinstance(auth, set):
            overlay_binding_targets[fact.id] = sorted(auth)
    intent_body = {
        "actor_id": actor_id,
        "object_id": object_id,
        "field_paths": list(field_paths),
        "overlay_ids": [f.id for f, _ in overlays],
        "overlay_paths": {f.id: current_path(body) for f, body in overlays},
        "guidance": guidance,
    }
    if overlay_binding_targets:
        intent_body["overlay_binding_targets"] = overlay_binding_targets
    return store._append(db, binding.artifact_id,
        operation_id="curator-revalidation:" + episode_id + ":" + object_id,
        kind="curator_revalidation_intent", parent_id=episode_id,
        body=intent_body).id


def _covers(parent, child):
    a, b = tuple(_parts(parent)), tuple(_parts(child))
    return b[:len(a)] == a


def _overlap(left, right):
    a, b = tuple(_parts(left)), tuple(_parts(right))
    return a[:len(b)] == b or b[:len(a)] == a


def _anchor_tokens(db, artifact_id, anchor):
    lineage = []
    target = store._fact(db, artifact_id, anchor["target_id"], kind="target")
    while target is not None:
        lineage.append(("target", target.id))
        target = store._fact(db, artifact_id, target.parent_id, kind="target") if target.parent_id else None
    return [*reversed(lineage), *(("path", part) for part in anchor["suffix"])]


def _anchor_covers(db, artifact_id, parent, child, *, atomic=False):
    a, b = _anchor_tokens(db, artifact_id, parent), _anchor_tokens(db, artifact_id, child)
    return b[:len(a)] == a or (atomic and a[:len(b)] == b)


def release_accepted_overlays(db, scope, artifact_id, *, episode_id, operation_id, accepted_entries):
    """Exact intent + newly accepted completion; never a generic force/refresh."""
    episode = store._fact(db, artifact_id, episode_id, kind="review_episode")
    intents = [store._content(db, fact) for fact in _facts(db, artifact_id, "curator_revalidation_intent")
               if fact.parent_id == episode_id]
    authorized = {}
    authorized_binding_targets: dict[str, set[str] | None] = {}
    for intent in intents:
        if intent["actor_id"] != scope.owner_id:
            continue
        binding_restrictions = intent.get("overlay_binding_targets") or {}
        for oid in intent["overlay_ids"]:
            authorized[oid] = intent["overlay_paths"][oid]
            restricted = binding_restrictions.get(oid)
            if restricted is None:
                authorized_binding_targets[oid] = None
            elif oid not in authorized_binding_targets:
                authorized_binding_targets[oid] = set(restricted)
            elif authorized_binding_targets[oid] is not None:
                authorized_binding_targets[oid].update(restricted)
    overlays = active_overlays(db, artifact_id)
    from .selections import manifest_in_transaction
    current_units = manifest_in_transaction(db, scope, artifact_id, episode_id=episode_id)["units"]
    released = set()
    checkpoints = {}
    for entry in accepted_entries:
        if entry["action"] != "accept" or entry.get("subject") in {None, "baseline", "curator"}:
            continue
        completion = store._fact(db, artifact_id, entry["subject"])
        if completion.kind == "validation_source_input":
            continue  # No validator result exists to authorize replacing curator values.
        if completion.kind != "completion":
            raise store.HistoryConflict("Curator revalidation requires a completion")
        attempt = store._fact(db, artifact_id, completion.parent_id, kind="attempt")
        if attempt.sequence <= episode.sequence or store._content(db, completion)["state"] != "completed":
            continue
        frozen = store._content(db, attempt)["input"]
        if frozen.get("review_episode_id") != episode_id:
            continue
        request = frozen["request"]
        target = store._content(db, store._fact(db, artifact_id, frozen["target_id"], kind="target"))
        destinations = list(frozen.get("result_anchors", {}).values())
        unit = store._content(db, store._fact(db, artifact_id, entry["target_id"], kind="target"))
        if unit.get("decision_unit"):
            selected_slots = unit["decision_unit"]["fields"]
            destinations = [anchor for slot, anchor in frozen.get("result_anchors", {}).items() if slot in selected_slots]
        for fact, body in overlays:
            if fact.id not in authorized:
                continue  # Includes a later curator edit: the older intent cannot consume it.
            allowed_targets = authorized_binding_targets.get(fact.id)
            if allowed_targets is not None and frozen["target_id"] not in allowed_targets:
                continue  # Delegated authority is bound to the owned binding target only.
            same_source = target.get("object_target") == body["target_id"]
            contributor = body.get("contributor_completion_id")
            same_contributor = False
            if contributor:
                old_completion = store._fact(db, artifact_id, contributor, kind="completion")
                old_input = store._content(db, store._fact(db, artifact_id, old_completion.parent_id, kind="attempt"))["input"]
                selected_slots = {slot for selected in current_units
                    if selected["eligible"] and selected["selected"] == completion.id
                    for slot in (selected["decision_unit"]["fields"] if selected.get("decision_unit")
                                 else [*request["expected_result_fields"], *(request.get("optional_result_fields") or {})])}
                whole_result = set(request["expected_result_fields"]) | set(request.get("optional_result_fields") or {})
                same_contributor = old_input["target_id"] == frozen["target_id"] and whole_result <= selected_slots
            members = (_atomic_identity_anchors(db, artifact_id, body, checkpoints)
                       if same_source and body.get("atomic") else [body["anchor"]])
            if same_contributor or (same_source and any(_anchor_covers(db, artifact_id, destination, member,
                    atomic=body.get("atomic", False)) for destination in destinations for member in members)):
                released.add(fact.id)
    if released:
        store._append(db, artifact_id, operation_id="curator-release:" + operation_id,
            kind="curator_revalidation_release", parent_id=episode_id,
            body={"overlay_ids": sorted(released), "reason": "Explicit curator revalidation accepted"})


# Projection metadata listing the curator edits whose contributed reference is not
# in the current results, by contributing record. Nothing displays it yet (0.12.0).
NOT_APPLIED_METADATA_KEY = "curator_edits_not_applied"


def contribution_source(db, artifact_id, completion_id):
    """The exact validator target a validator answer answers, and the record it belongs to.

    The record is None for a validator bound to the envelope itself.
    """
    completion = store._fact(db, artifact_id, completion_id, kind="completion")
    target = store._content(db, store._fact(db, artifact_id, completion.parent_id, kind="attempt"))["input"]["target_id"]
    record = store._content(db, store._fact(db, artifact_id, target, kind="target")).get("object_target")
    return target, record


def _not_applied(db, artifact_id, body, selected_answers):
    """An edit on a contributed reference that no selected answer materializes.

    The reference is followed by its exact object ID, so reaching here means no
    selected answer resolves to it. If another answer is selected for the same
    validator target, it is a different reference, which only the curator's own
    Revalidate may let replace the edit (D1): review stops. Otherwise the target
    no longer has a selected answer (its record is retired or restored and
    waiting for review, or the list item it answered was removed or replaced by
    a different item): the edit is kept and reported, never written as a
    dangling reference.
    """
    from src.lib.validation_review.admission import CURATOR_REVALIDATION_REQUIRED, ReviewStopped
    contributor = body.get("contributor_completion_id")
    if contributor is None:
        raise store.HistoryConflict("A curator edit names a record that is absent from the selected projection")
    target, record = contribution_source(db, artifact_id, contributor)
    if selected_answers.get(target):
        raise ReviewStopped(CURATOR_REVALIDATION_REQUIRED, resource=record)
    # A validator bound to the envelope itself contributes for no single record.
    record_object = (store._content(db, store._fact(db, artifact_id, record, kind="target"))["object_ref"]
                     if record is not None else None)
    return {"record_object_id": record_object, "object_id": body["object_id"], "value_path": body["value_path"]}


def apply_overlays(db, artifact_id, envelope, selected_answers, *, registry=None):
    """Apply only exact target edits. Never transfer a curator edit by similar text.

    selected_answers maps each validator target to the completions selected for it.
    """
    from src.lib.domain_envelopes.patches import set_payload_value, _payload_value, settle_value_findings
    from .assessments import open_assessments, settle_assessments
    result = envelope.model_copy(deep=True)
    result.metadata.pop(NOT_APPLIED_METADATA_KEY, None)
    not_applied = []
    identities = {}
    scope_reconcile_targets = set()
    objects = {obj.metadata["validation_history"]["target_id"]: obj for obj in result.extracted_objects}
    by_object = {obj.object_id or obj.pending_ref_id: obj for obj in result.extracted_objects}
    for _, body in active_overlays(db, artifact_id):
        store._require_active_target(db, artifact_id, body["target_id"])
        edited = objects.get(body["target_id"])
        if edited is None and body.get("contributor_completion_id") is not None:
            edited = by_object.get(body["object_id"])  # The same reference, materialized by another run.
        if edited is None:
            not_applied.append(_not_applied(db, artifact_id, body, selected_answers))
            continue
        if registry is not None and body.get("atomic"):
            refs = edited.metadata["validation_history"]
            if body["action"] == "override":
                path = overlay_path(refs, body, body["anchor"], body["value_path"])
                identities.setdefault(refs["target_id"], set()).add(path)
                scope_reconcile_targets.add(refs["target_id"])
            elif body["action"] == "restore_selected":
                scope_reconcile_targets.add(refs["target_id"])
        for change in body["changes"]:
            try:
                store._require_active_target(db, artifact_id, change["anchor"]["target_id"])
            except store.HistoryConflict:
                continue  # Retired list elements remain in history, not current output.
            # A change may name another object (a mirrored value); the edited object may be re-materialized.
            if change["target_id"] == body["target_id"]:
                obj = edited
                current_path = overlay_path(obj.metadata["validation_history"], body, change["anchor"], change["path"])
            else:
                obj = objects.get(change["target_id"])
                if obj is None:
                    raise store.HistoryConflict("A curator edit change names an object absent from the projection")
                current_path = anchored_path(obj.metadata["validation_history"], change["anchor"])
            findings = open_assessments(result, obj, current_path)
            # A whole-collection value overlay also preserves removal/change of
            # assessed leaves. Capture exact old values before replay; unchanged
            # siblings require their own explicit acknowledgement overlay.
            structural_findings = open_assessments(result, obj, current_path, descendants=True) if change.get("structural") else []
            previous_values = {finding.finding_id: _payload_value(obj.payload, finding.field_ref.field_path)
                               for finding in structural_findings if finding.field_ref is not None}
            result = settle_assessments(result, {finding.finding_id for finding in findings})
            if change["present"]:
                if current_path:
                    set_payload_value(obj.payload, current_path, deepcopy(change["value"]))
                else:
                    obj.payload = deepcopy(change["value"])
            else:
                parts = parse_field_path(current_path)
                value = obj.payload
                for part in parts[:-1]:
                    value = value[part]
                value.pop(parts[-1], None)
            result = settle_assessments(result, {
                finding.finding_id for finding in structural_findings
                if finding.field_ref is not None and previous_values[finding.finding_id] != _payload_value(obj.payload, finding.field_ref.field_path)
            })
    # Selected answers regenerate their findings. Check the final row after all
    # edits, since another overlay can change the scope of a picker selection.
    if registry is not None and (identities or scope_reconcile_targets):
        from src.lib.curation_workspace.cv_lookup_service import picker_targets
        from src.lib.curation_workspace.typeahead_service import (
            has_mirrored_picker_definitions,
            typeahead_targets,
        )
        from src.lib.domain_envelopes.patches import (
            flag_dependent_scope_changes,
            settle_mirror_findings,
        )

        baseline_by_target = {
            obj.metadata["validation_history"]["target_id"]: obj.payload
            for obj in envelope.extracted_objects
            if "validation_history" in obj.metadata
        }
        objects_by_ref = (
            {ref_key: item for item in result.extracted_objects for ref_key in item.ref_keys()}
            if identities and has_mirrored_picker_definitions(registry)
            else None
        )
        mirrored_by_backing = {}
        if objects_by_ref is not None:
            for mirror_obj in result.extracted_objects:
                for mirror_picker in typeahead_targets(
                    registry, result, mirror_obj, objects_by_ref=objects_by_ref
                ):
                    backing_obj = mirror_picker.match.object_envelope
                    if backing_obj is None or backing_obj is mirror_obj:
                        continue
                    backing_vh = backing_obj.metadata.get("validation_history")
                    if not isinstance(backing_vh, dict) or "target_id" not in backing_vh:
                        continue
                    backing_paths = {
                        dest.rpartition(".")[0]
                        for dest in mirror_picker.match.binding.for_payload(
                            backing_obj.payload
                        ).expected_result_fields.values()
                        if isinstance(dest, str)
                    }
                    if len(backing_paths) == 1:
                        mirrored_by_backing.setdefault(
                            (backing_vh["target_id"], next(iter(backing_paths))),
                            [],
                        ).append((mirror_obj, mirror_picker))

        for target_id in scope_reconcile_targets:
            obj = objects[target_id]
            prior_payload = baseline_by_target.get(target_id)
            if prior_payload is not None:
                routed_changed = {
                    binding.route_by_path
                    for binding in registry.bindings
                    if obj.object_type in binding.object_types
                    and binding.routes is not None
                    and binding.route_by_path
                    and _payload_value(prior_payload, binding.route_by_path)
                    != _payload_value(obj.payload, binding.route_by_path)
                }
                if routed_changed:
                    result = flag_dependent_scope_changes(
                        result,
                        obj,
                        prior_payload=prior_payload,
                        registry=registry,
                        changed_paths=routed_changed,
                    )

        for target_id, paths in identities.items():
            obj = objects[target_id]
            if not result.validation_findings:
                continue
            for picker in (
                *picker_targets(registry, result, obj),
                *typeahead_targets(registry, result, obj, objects_by_ref=objects_by_ref),
            ):
                if picker.value_path not in paths:
                    continue
                value = obj.payload if picker.value_path == "" else _payload_value(obj.payload, picker.value_path)
                if isinstance(value, dict) and picker.verified(value):
                    result = settle_value_findings(
                        result, obj, value_path=picker.value_path, action="override",
                        registry=registry, actor_id=None, picker_binding_id=picker.match.binding.binding_id,
                    )
                    result = settle_mirror_findings(
                        result, obj, value_path=picker.value_path, action="override",
                        registry=registry, actor_id=None, picker_binding_id=picker.match.binding.binding_id,
                    )
            # Mirrored picker targets live on a linked review object while the verified
            # override and binding findings live on this source object.
            for backing_value_path in paths:
                for mirror_obj, mirror_picker in mirrored_by_backing.get(
                    (target_id, backing_value_path), ()
                ):
                    mirror_value = (
                        mirror_obj.payload
                        if mirror_picker.value_path == ""
                        else _payload_value(mirror_obj.payload, mirror_picker.value_path)
                    )
                    if isinstance(mirror_value, dict) and mirror_picker.verified(mirror_value):
                        result = settle_value_findings(
                            result,
                            obj,
                            value_path=backing_value_path,
                            action="override",
                            registry=registry,
                            actor_id=None,
                            picker_binding_id=mirror_picker.match.binding.binding_id,
                        )
                        result = settle_mirror_findings(
                            result,
                            obj,
                            value_path=backing_value_path,
                            action="override",
                            registry=registry,
                            actor_id=None,
                            picker_binding_id=mirror_picker.match.binding.binding_id,
                        )
    if not_applied:
        result.metadata[NOT_APPLIED_METADATA_KEY] = not_applied
    return result


def payload_changes(before, after, target_id, path=""):
    """Exact structural patch, including removed keys, without semantic matching."""
    if before == after:
        return []
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        return [change for index, (old, new) in enumerate(zip(before, after, strict=True))
                for change in payload_changes(old, new, target_id, f"{path}[{index}]")]
    if isinstance(after, dict) and (isinstance(before, dict) or (before is None and after)):
        before = before or {}
        changes = []
        for key in sorted(before.keys() | after.keys()):
            child = f"{path}.{key}" if path else key
            if key not in after:
                changes.append({"target_id": target_id, "path": child, "present": False})
            elif key not in before:
                if isinstance(after[key], dict) and after[key]:
                    changes.extend(payload_changes({}, after[key], target_id, child))
                else:
                    changes.append({"target_id": target_id, "path": child, "present": True, "value": deepcopy(after[key])})
            else:
                changes.extend(payload_changes(before[key], after[key], target_id, child))
        return changes
    return [{"target_id": target_id, "path": path, "present": True, "value": deepcopy(after),
             "structural": isinstance(before, (dict, list))}]
