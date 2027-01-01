"""Whole-record retirement: an approved extractor recommendation or the review actor's own decision."""
from dataclasses import dataclass
from functools import cache
from typing import Literal

from sqlalchemy import select

from src.lib.validation_history import selections, store
from src.lib.validation_history.curator_authority import active_overlays, contribution_source
from src.lib.validation_history.projection import without_records
from src.lib.validation_history.record_lifecycle import retired_records, retirement_member
from src.models.sql.validation_history import ValidationFact
from src.schemas.domain_envelope import DomainEnvelope
from src.schemas.validation_followup import FollowupEntryResult
from . import admission, source_inputs
from .audit import append_fact
from .decisions import bounded_text
from .record_scope import allowed_units, review_ready
from .specialist_context import entry_coverage


# A curator-requested round names the records the curator asked to re-review; the
# curator, not the review actor, decides whether those leave the results.
CURATOR_ROUND_REFUSAL = ("The curator asked to re-review this record in this round, so it cannot be retired here; "
                         "accept it or leave it pending with a reason, and the curator decides")


def _require_followup_allows_retirement(db, artifact_id, ep, roots, supporting):
    """Block direct supervisor retirement when targeted follow-up did not recommend it."""
    from src.models.sql.validation_review import ValidationReviewEpisode
    from .extraction_scheduling import review_round

    target_owners = {root: root for root in roots}
    for target, detail in supporting.items():
        owners = detail.get("supporting_for") or ()
        target_owners[target] = owners[0] if owners else target
    current_round = review_round(db, ep)
    episode_rounds = {}

    def _round_for_episode(ep_id):
        if ep_id not in episode_rounds:
            ep_row = db.get(ValidationReviewEpisode, ep_id)
            episode_rounds[ep_id] = review_round(db, ep_row) if ep_row is not None else None
        return episode_rounds[ep_id]

    latest_request_by_target = {}
    for request_fact in db.scalars(select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id,
        ValidationFact.kind == "extraction_followup_request",
    ).order_by(ValidationFact.sequence.desc())):
        if _round_for_episode(request_fact.parent_id) != current_round:
            continue
        entry_ids = store._shared_content(db, request_fact).get("entry_ids") or ()
        for target_id in entry_ids:
            if target_id in target_owners and target_id not in latest_request_by_target:
                latest_request_by_target[target_id] = request_fact

    if not latest_request_by_target:
        return

    contrib_by_req_target = {}
    for contribution in db.scalars(select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id,
        ValidationFact.kind == "extraction_contribution",
        ValidationFact.target_id.in_(list(latest_request_by_target)),
    ).order_by(ValidationFact.sequence.desc())):
        key = (contribution.parent_id, contribution.target_id)
        if key not in contrib_by_req_target:
            contrib_by_req_target[key] = contribution

    for target_id, request_fact in latest_request_by_target.items():
        owner = target_owners[target_id]
        contribution = contrib_by_req_target.get((request_fact.id, target_id))
        if contribution is None:
            raise store.HistoryConflict(
                f"{owner}: Targeted follow-up was requested for this record without producing a "
                "retirement recommendation. Do not retire it; accept it with remaining "
                "uncertainty recorded or leave it pending for the curator."
            )
        body = store._shared_content(db, contribution)
        proposal = body.get("proposal") or {}
        outcome = proposal.get("outcome")
        if outcome != "propose_retirement":
            raise store.HistoryConflict(
                f"{owner}: Targeted follow-up did not recommend retiring this record "
                f"(outcome: {outcome or 'unknown'}). Do not retire it; accept it with "
                "remaining uncertainty recorded or leave it pending for the curator."
            )
        if body.get("selectable") is False:
            raise store.HistoryConflict(
                f"{owner}: Targeted follow-up proposed retirement for this record, but "
                "its retirement proposal is not selectable. Do not retire it via "
                "record_validation_review; accept it with remaining uncertainty "
                "recorded or leave it pending for the curator."
            )


def _require_no_curator_authority(db, artifact_id, root, descendants, source_envelope):
    """A curator decision, row decision, edit or authored record outranks any review actor."""
    if store._has_curator_subject(db, artifact_id, root.id):
        raise store.HistoryConflict("Curator authority prevents supervisor retirement")
    if any(store._current(db, artifact_id, target).get("actor", {}).get("type") == "curator"
           for target in descendants | {root.id}):
        raise store.HistoryConflict("Curator authority prevents supervisor retirement")
    from src.lib.curation_workspace.models import CurationCandidate
    from src.schemas.curation_workspace import CurationCandidateStatus
    reviewed = db.scalar(select(CurationCandidate.id).where(
        CurationCandidate.envelope_id == source_envelope.envelope_id,
        CurationCandidate.object_id == store._content(db, root)["object_ref"],
        CurationCandidate.status.in_([CurationCandidateStatus.ACCEPTED, CurationCandidateStatus.REJECTED])))
    if reviewed is not None:
        raise store.HistoryConflict("Curator row decision prevents supervisor retirement")
    for _, overlay in active_overlays(db, artifact_id):
        # An edit on a validated reference this record's answer contributed is the
        # curator's edit of this record too.
        contributor = overlay.get("contributor_completion_id")
        if (any(change["target_id"] == root.id for change in overlay["changes"])
                or (contributor is not None and contribution_source(db, artifact_id, contributor)[1] == root.id)):
            raise store.HistoryConflict("Curator edits prevent supervisor retirement")


def retired_in_review(db, artifact_id, episode_id):
    """Records this review round retired that are still retired, in record order.

    The review actor's own retirement is saved under the round; an approved
    recommendation under its extraction contribution, whose follow-up request the
    round made. Curator retirements, declined recommendations, and restored
    records are excluded. Each item keeps the saved reason and the record entry
    as it was retired.
    """
    result = []
    for record in retired_records(db, artifact_id):
        if record["retired_by"] == "curator":
            continue
        fact = store._fact(db, artifact_id, record["retirement"]["fact_id"], kind="record_retirement_decision")
        body = store._shared_content(db, fact)
        round_id = fact.parent_id
        if body["identity"]["decision"] == "approve":
            contribution = store._fact(db, artifact_id, fact.parent_id, kind="extraction_contribution")
            round_id = store._fact(db, artifact_id, contribution.parent_id,
                                   kind="extraction_followup_request").parent_id
        if round_id == episode_id:
            member = retirement_member(fact, body, record["target_id"])
            result.append({"record_target_id": record["target_id"], "reason": member["reason"],
                           "retired_by": record["retired_by"], "entry": member["entry"],
                           **({"supporting_for": member["supporting_for"]} if "supporting_for" in member else {})})
    return result


def _reference_keys(obj):
    return [ref.ref_key() for ref in (*obj.object_refs, *(field.object_ref for field in obj.field_refs))]


def _reachable(start, edges, allowed):
    visited = set()
    pending = list(start)
    while pending:
        target = pending.pop()
        if target not in visited and allowed(target):
            visited.add(target)
            pending.extend(edges.get(target, ()))
    return visited


def _exclusive_support(objects, roots, is_supporting):
    """Reachable supporting records, minus everything a surviving record still needs.

    Subtracting whole reachable sets also handles cycles of supporting records.
    Explicit retirements are boundaries, including when one parent refers to another.
    """
    by_key = {key: target for target, obj in objects.items() for key in obj.ref_keys()}
    edges = {target: {by_key[key] for key in _reference_keys(obj)} for target, obj in objects.items()}

    root_set = set(roots)

    @cache
    def supporting(target):
        return is_supporting(objects[target])

    candidates = _reachable((child for root in roots for child in edges[root]), edges,
                            lambda target: target not in root_set and supporting(target))
    survivors = objects.keys() - root_set - candidates
    shared = _reachable((child for target in survivors for child in edges[target]), edges, candidates.__contains__)
    exclusive = candidates - shared
    parents = {target: [] for target in objects if target in exclusive}
    for root in roots:
        for target in _reachable(edges[root], edges, exclusive.__contains__):
            parents[target].append(root)
    removed = root_set | exclusive
    # Persist only links inside this action. A supporting record can also have
    # been named explicitly, and a curator may later restore an intermediate record.
    links = {}
    for target in removed:
        children = sorted(child for child in edges[target] & removed if supporting(child))
        if children:
            links[target] = children
    return parents, links


@dataclass
class FamilyRemoval:
    envelope: DomainEnvelope
    supporting: dict
    links: dict
    entries: list

    @property
    def supporting_records(self):
        return {target: detail["supporting_for"] for target, detail in self.supporting.items()}


def _family_removal(db, context, artifact_id, episode, envelope, roots, *, groups,
                    origin: Literal["curator", "review", "extractor_recommendation"]):
    from src.lib.domain_packs.materialization import has_no_review_row

    objects = {obj.metadata["validation_history"]["target_id"]: obj for obj in envelope.extracted_objects}
    parents, links = _exclusive_support(objects, roots, lambda obj: has_no_review_row(
        db, envelope, obj, active_group_ids=groups, user_id=context.history_scope.owner_id))
    removed = set(roots) | parents.keys()
    updated = without_records(envelope.model_copy(deep=True), removed)
    _refuse_retiring_referenced(envelope, updated, removed, approval=origin == "extractor_recommendation",
                               curator=origin == "curator")

    if not parents:
        return FamilyRemoval(updated, {}, links, [])

    if origin != "curator":
        targets = list(db.scalars(select(ValidationFact).where(
            ValidationFact.artifact_id == artifact_id, ValidationFact.kind == "target")))
        requested = set(episode["review_target_ids"] or ())
        for target in parents:
            root = store._fact(db, artifact_id, target, kind="target")
            descendants = _record_targets(targets, target)
            _require_no_curator_authority(db, artifact_id, root, descendants, envelope)
            if descendants.intersection(requested):
                raise store.HistoryConflict(CURATOR_ROUND_REFUSAL)
            if origin == "review" and not store._has_baseline_subject(db, artifact_id, target):
                raise store.HistoryConflict("Review cannot retire a supporting record added by a later correction")

    related, entries = {}, []
    labels = {target: _record_label(envelope.domain_pack_id, objects[target]) for target in roots}
    for target, owners in parents.items():
        parent_names = " and ".join(labels[owner] for owner in owners)
        label = _record_label(envelope.domain_pack_id, objects[target])
        reason = f"Supporting record {label} was removed with {parent_names}."
        related[target] = {"entry": objects[target].model_dump(mode="json"),
                           "supporting_for": owners, "reason": reason}
        entries.append({"target_id": target, "action": "retire", "reason": reason,
                        "expected_version": store._current(db, artifact_id, target)["version"]})
    return FamilyRemoval(updated, related, links, entries)


def _unresolved_references(envelope):
    """Each record with references to a record absent from this envelope, and those reference keys.

    The envelope's own rule: a record's object references, and the objects its
    field references name, resolve by object_id or pending_ref_id.
    """
    present = {key for obj in envelope.extracted_objects for key in obj.ref_keys()}
    found = []
    for obj in envelope.extracted_objects:
        keys = _reference_keys(obj)
        missing = list(dict.fromkeys(key for key in keys if key not in present))
        if missing:
            found.append((obj, missing))
    return found


def _record_label(domain_pack_id, entry):
    """The label a curator sees on this record's workspace row."""
    from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
    from src.lib.domain_packs.materialization import object_display_label

    pack = resolve_curation_domain_pack_by_id(domain_pack_id)
    if pack is None:
        raise store.HistoryConflict("Saved domain pack is unavailable")
    return object_display_label(pack.metadata, entry)


def _refuse_retiring_referenced(source_envelope, updated, retired_ids, *, approval, curator=False):
    """Refuse when a surviving record still refers to a member of the removal."""
    retired = {key: obj for obj in source_envelope.extracted_objects
               if obj.metadata["validation_history"]["target_id"] in retired_ids for key in obj.ref_keys()}
    referrers = {}
    for referrer, keys in _unresolved_references(updated):
        for key in keys:
            if key in retired:
                target_id = retired[key].metadata["validation_history"]["target_id"]
                referrers.setdefault(target_id, {})[id(referrer)] = referrer
    if not referrers:
        return
    problems = []
    for target_id, found in referrers.items():
        if curator:
            labels = " and ".join(
                f'"{_record_label(source_envelope.domain_pack_id, obj)}"'
                for obj in found.values())
            if len(found) == 1:
                problems.append(f"Record {labels} still refers to this record; remove that record first, "
                                "or keep this record")
            else:
                problems.append(f"Records {labels} still refer to this record; remove those records first, "
                                "or keep this record")
            continue
        names = " and ".join(
            f'record "{_record_label(source_envelope.domain_pack_id, obj)}" '
            f'({obj.metadata["validation_history"]["target_id"]})' for obj in found.values())
        verb, them = ("refers", "it") if len(found) == 1 else ("refer", "them")
        if approval:
            problems.append(f"{names} still {verb} to the record this recommendation retires; retire {them} "
                            "first with record_validation_review, then approve this recommendation")
        else:
            problems.append(f"{target_id}: {names} still {verb} to this record; retire them together in this save, "
                            "or keep this record")
    raise store.HistoryConflict("; ".join(problems))


def _refuse_restoring_with_retired_references(db, artifact_id, updated, restored_ids):
    """A restored record that refers to a record still retired waits for that record's restore."""
    missing = {key for obj, keys in _unresolved_references(updated)
               if obj.metadata["validation_history"]["target_id"] in restored_ids for key in keys}
    if not missing:
        return
    from src.schemas.domain_envelope import CuratableObjectEnvelope
    labels = []
    for record in retired_records(db, artifact_id):
        fact = store._fact(db, artifact_id, record["retirement"]["fact_id"], kind="record_retirement_decision")
        member = retirement_member(fact, store._shared_content(db, fact), record["target_id"])
        entry = CuratableObjectEnvelope.model_validate(member["entry"])
        if missing.intersection(entry.ref_keys()):
            labels.append(f'"{_record_label(updated.domain_pack_id, entry)}"')
    if not labels:
        # Not a retired record, so not the curator's to fix: publication's
        # integrity check stops it as a system error.
        return
    if len(labels) == 1:
        raise store.HistoryConflict(f"This record refers to {labels[0]}, which is still removed from the results; "
                                    "restore that record first")
    raise store.HistoryConflict("This record refers to " + " and ".join(labels) + ", which are still removed "
                                "from the results; restore those records first")


def _record_targets(targets, root_id):
    """The record root and every target beneath it, by recorded parent links."""
    covered = {root_id}
    while True:
        expanded = covered | {fact.id for fact in targets if fact.parent_id in covered}
        if expanded == covered:
            return covered
        covered = expanded


def _saved_decide_response(db, ep, context, *, operation_id, contribution_ref,
                           retirement_decision, expected_source_sha, reason):
    bounded_text(operation_id, ep.policy["instruction_chars"], "Operation ID")
    bounded_text(reason, ep.policy["instruction_chars"], "Retirement decision reason")
    if retirement_decision not in {"approve", "decline"}:
        raise ValueError("Retirement decision must be approve or decline")
    op_key = ep.id + ":" + operation_id
    identity = {"actor": {"type": context.actor_type, "id": context.actor_id},
                "episode_id": ep.id, "contribution": contribution_ref, "decision": retirement_decision,
                "source_sha": expected_source_sha, "reason": reason}
    existing = db.scalar(select(ValidationFact).where(
        ValidationFact.artifact_id == ep.artifact_id,
        ValidationFact.operation_id == "record-retirement-response:" + op_key))
    if existing is not None:
        body = store._content(db, existing)
        if body["identity"] != store.canonical(identity)[1]:
            raise store.HistoryConflict("Retirement operation identity conflict")
        return op_key, identity, body["response"]
    return op_key, identity, None


def decide_in_transaction(db, context, *, operation_id, contribution_ref,
                          retirement_decision, expected_source_sha, reason,
                          source_envelope, rebuild_inputs, publish, groups=()):
    """The model owns inclusion judgment; this boundary owns authority and history."""
    ep, _ = admission.lock_episode(db, context.history_scope, context.episode_id, require_open=False)
    artifact_id = ep.artifact_id
    op_key, identity, saved_response = _saved_decide_response(
        db, ep, context, operation_id=operation_id, contribution_ref=contribution_ref,
        retirement_decision=retirement_decision, expected_source_sha=expected_source_sha, reason=reason)
    if saved_response is not None:
        return saved_response
    ep, _ = admission.lock_episode(db, context.history_scope, context.episode_id)
    if callable(source_envelope):
        source_envelope = source_envelope()
    if selections.source_state_digest(db, artifact_id) != expected_source_sha:
        raise store.HistoryConflict("Retirement source version changed")
    contribution = store._fact(db, artifact_id, contribution_ref["fact_id"], kind="extraction_contribution")
    if contribution.body_sha != contribution_ref["sha256"]:
        raise store.HistoryConflict("Contribution reference changed")
    root = store._fact(db, artifact_id, contribution.target_id, kind="target")
    if "object_ref" not in store._content(db, root):
        raise store.HistoryConflict("Retirement requires a whole-record target")
    store._require_active_target(db, artifact_id, root.id)
    episode = selections.effective_episode(db, store._fact(db, artifact_id, ep.id))
    _, descendants = entry_coverage(db, artifact_id, [root.id])
    if not descendants.intersection(allowed_units(episode)):
        raise store.HistoryAccessError("Retirement is outside the requested record scope")
    if retirement_decision == "approve" and descendants.intersection(episode["review_target_ids"] or ()):
        raise store.HistoryConflict(CURATOR_ROUND_REFUSAL)
    body = store._content(db, contribution)
    if body.get("selectable") is False:
        from .source_selection import StructuralRefusal
        raise StructuralRefusal("This proposal is not selectable (structural failure: " + body["structural_failure"] + ")",
                                body.get("structural_issues") or [])
    proposal = FollowupEntryResult.model_validate(body["proposal"])
    if proposal.outcome != "propose_retirement" or proposal.entry_id != root.id:
        raise store.HistoryConflict("A whole-record extractor retirement proposal is required")
    evidence = {item["record"]["evidence_record_id"] for item in body["evidence"]}
    if not set(proposal.evidence_record_ids).issubset(evidence):
        raise store.HistoryConflict("Retirement proposal evidence is unavailable")
    matches = [obj for obj in source_envelope.extracted_objects
               if obj.metadata["validation_history"]["target_id"] == root.id]
    if len(matches) != 1:
        raise store.HistoryConflict("Retirement entry is not in the current source")
    current = matches[0].model_dump(mode="json")
    supplied_fact = store._fact(db, artifact_id, body["context_ref"]["fact_id"], kind="specialist_context")
    if supplied_fact.body_sha != body["context_ref"]["sha256"]:
        raise store.HistoryConflict("Contribution input reference changed")
    supplied = store._content(db, supplied_fact)["current_selected_entries"][root.id]
    if (
        current["payload"],
        current["metadata"]["validation_history"],
        list(current.get("evidence_record_ids") or ()),
    ) != (
        supplied["payload"],
        supplied["metadata"]["validation_history"],
        list(supplied.get("evidence_record_ids") or ()),
    ):
        raise store.HistoryConflict("The entry changed after this retirement proposal")
    state = store._current(db, artifact_id, root.id)
    family = None
    if retirement_decision == "approve":
        _require_no_curator_authority(db, artifact_id, root, descendants, source_envelope)
        family = _family_removal(
            db, context, artifact_id, episode, source_envelope, [root.id], groups=groups, origin="extractor_recommendation")
    before = rebuild_inputs(db, source_envelope) if family is not None else None
    fact = append_fact(db, artifact_id, operation_id="record-retirement:" + op_key,
        kind="record_retirement_decision", target_id=root.id, parent_id=contribution.id,
        body={"identity": identity, "origin": "extractor_recommendation", "proposal": contribution_ref,
              "evidence_record_ids": proposal.evidence_record_ids,
              "previous_obligations": episode["obligations"], "entry": current,
              **({"related_records": family.supporting, "supporting_links": family.links} if family is not None else {})})
    publication, changed = None, []
    if family is not None:
        store.apply_decisions_in_transaction(db, context.history_scope, artifact_id,
            operation_id="record-retire:" + op_key, actor=identity["actor"], entries=[{
                "target_id": root.id, "expected_version": state["version"],
                "action": "retire", "reason": reason}, *family.entries])
        after = rebuild_inputs(db, family.envelope)
        changed = source_inputs.update(db, artifact_id, operation_id=op_key,
            before=before, after=after, selection_id=fact.id)
        publication = publish(db, family.envelope, after, changed, fact.id)
        manifest = selections.manifest_in_transaction(db, context.history_scope, artifact_id, episode_id=ep.id)
        if review_ready(manifest):
            ep.state = "complete"
    response = {"decision_id": fact.id, "decision": retirement_decision,
                "target_id": root.id, "retired": retirement_decision == "approve",
                "supporting_records": family.supporting_records if family is not None else {},
                "affected_bindings": changed, "publication": publication,
                "source_state_sha256": selections.source_state_digest(db, artifact_id)}
    append_fact(db, artifact_id, operation_id="record-retirement-response:" + op_key,
        kind="record_retirement_response", parent_id=fact.id,
        body={"identity": identity, "response": response})
    return response


def retire_in_transaction(db, context, *, operation_id, records, expected_source_sha,
                          source_envelope, rebuild_inputs, publish, groups=()):
    """The review actor retires whole records it judged not to answer the question.

    records: [{"target_id", "expected_version", "reason", "evidence"}]: the record
    root, its pinned version (None when the caller pinned only a validator field;
    the expected source digest then pins the record's lifecycle), and the packet E
    handles mapped to the exact entries the actor cited. The actor's scope judgment
    and reason are saved, never recomputed: code checks only authority (a review
    actor in its own open round, no curator decision or authorship on the record),
    the round's record scope, structure (an active whole record in the current
    source) and history. The record's validator bindings leave coverage through the
    same publication as an approved extractor recommendation. Authority comes from
    the review actor type, not a model name, so code may call this for another
    review actor.
    """
    ep, _ = admission.lock_episode(db, context.history_scope, context.episode_id)
    artifact_id = ep.artifact_id
    if context.actor_type != "agent":
        raise store.HistoryAccessError("Only a review actor can retire a record in review")
    bounded_text(operation_id, ep.policy["instruction_chars"], "Operation ID")
    if not records:
        raise ValueError("Retirements must name at least one record")
    if len({record["target_id"] for record in records}) != len(records):
        raise ValueError("Name each retired record once")
    for record in records:
        bounded_text(record["reason"], ep.policy["instruction_chars"], "Retirement reason")
    actor = {"type": context.actor_type, "id": context.actor_id}
    identity = {"actor": actor, "decision": "retire", "source_sha": expected_source_sha, "records": records}
    existing = db.scalar(select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id,
        ValidationFact.operation_id == "record-retirement-response:" + operation_id))
    if existing is not None:
        body = store._content(db, existing)
        if body["identity"] != store.canonical(identity)[1]:
            raise store.HistoryConflict("Retirement operation identity conflict")
        return body["response"]
    if callable(source_envelope):
        source_envelope = source_envelope()
    if selections.source_state_digest(db, artifact_id) != expected_source_sha:
        raise store.HistoryConflict("Records changed after this packet was read; read a fresh packet")
    episode = selections.effective_episode(db, store._fact(db, artifact_id, ep.id))
    permitted = allowed_units(episode)
    requested = set(episode["review_target_ids"] or ())
    before = rebuild_inputs(db, source_envelope)
    snapshots, entries = {}, []
    targets = list(db.scalars(select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id, ValidationFact.kind == "target")))
    for record in records:
        try:
            root = store._fact(db, artifact_id, record["target_id"], kind="target")
            if "object_ref" not in store._content(db, root):
                raise store.HistoryConflict("Retirement requires a whole-record target")
            store._require_active_target(db, artifact_id, root.id)
            descendants = _record_targets(targets, root.id)
            # Authority and provenance are checked before scope, so a curator's
            # record or a later replacement is refused for what it is.
            _require_no_curator_authority(db, artifact_id, root, descendants, source_envelope)
            if not store._has_baseline_subject(db, artifact_id, root.id):
                raise store.HistoryConflict(
                    "This record is not an original extraction (a later correction added or replaced it), "
                    "so review cannot retire it; accept it or leave it pending with a reason")
            if not descendants.intersection(permitted):
                raise store.HistoryAccessError("Retirement is outside the requested record scope")
            if descendants.intersection(requested):
                raise store.HistoryConflict(CURATOR_ROUND_REFUSAL)
            matches = [obj for obj in source_envelope.extracted_objects
                       if obj.metadata["validation_history"]["target_id"] == root.id]
            if len(matches) != 1:
                raise store.HistoryConflict("Retirement entry is not in the current source")
        except store.HistoryAccessError:
            raise  # Authorization keeps its own type and never names a record.
        except store.HistoryConflict as error:
            raise store.HistoryConflict(f"{record['target_id']}: {error}") from error
        snapshots[root.id] = {"entry": matches[0].model_dump(mode="json"),
                              "reason": record["reason"], "evidence": record["evidence"]}
        pinned = record["expected_version"]
        entries.append({"target_id": root.id, "action": "retire", "reason": record["reason"],
                        "expected_version": store._current(db, artifact_id, root.id)["version"]
                        if pinned is None else pinned})
    roots = list(snapshots)
    family = _family_removal(
        db, context, artifact_id, episode, source_envelope, roots, groups=groups, origin="review")
    _require_followup_allows_retirement(db, artifact_id, ep, roots, family.supporting)
    primary = snapshots.pop(roots[0])
    fact = append_fact(db, artifact_id, operation_id="record-retirement:" + operation_id,
        kind="record_retirement_decision", target_id=roots[0], parent_id=ep.id,
        body={"identity": {"actor": actor, "decision": "retire", "target_id": roots[0],
                           "source_sha": expected_source_sha, "reason": primary["reason"]},
              "origin": "review", "entry": primary["entry"], "evidence": primary["evidence"],
              "previous_obligations": episode["obligations"], "related_records": {**snapshots, **family.supporting},
              "supporting_links": family.links})
    store.apply_decisions_in_transaction(db, context.history_scope, artifact_id,
        operation_id="record-retire:" + operation_id, actor=actor, entries=[*entries, *family.entries])
    after = rebuild_inputs(db, family.envelope)
    # One coverage revision and publication carry the whole batch.
    changed = source_inputs.update(db, artifact_id, operation_id=operation_id,
        before=before, after=after, selection_id=fact.id)
    publication = publish(db, family.envelope, after, changed, fact.id)
    response = {"retirement_ids": {target: fact.id for target in roots},
                "supporting_records": family.supporting_records,
                "selection_id": fact.id, "affected_bindings": changed, "publication": publication,
                "source_state_sha256": selections.source_state_digest(db, artifact_id)}
    append_fact(db, artifact_id, operation_id="record-retirement-response:" + operation_id,
        kind="record_retirement_response", parent_id=fact.id,
        body={"identity": identity, "response": response})
    return response


def _saved_curator_retire_response(db, ep, context, *, operation_id, retire_target_id, expected_version, reason):
    artifact_id = ep.artifact_id
    if context.actor_type != "curator" or context.actor_id != context.history_scope.owner_id:
        raise store.HistoryAccessError("Retirement requires the authenticated curator")
    artifact = store._artifact(db, artifact_id, context.history_scope)
    if artifact.subject_kind == "curator_authored":
        raise store.HistoryConflict("Manually added records cannot be removed with this action")
    bounded_text(operation_id, ep.policy["instruction_chars"], "Operation ID")
    bounded_text(reason, ep.policy["instruction_chars"], "Retirement reason")
    actor = {"type": "curator", "id": context.actor_id}
    identity = {"actor": actor, "decision": "retire", "target_id": retire_target_id,
                "expected_version": expected_version, "reason": reason}
    previous = db.scalar(select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id,
        ValidationFact.operation_id == "record-retirement-response:" + operation_id))
    if previous is not None:
        saved = store._content(db, previous)
        if saved["identity"] != store.canonical(identity)[1]:
            raise store.HistoryConflict("Retirement operation identity conflict")
        return actor, identity, saved["response"]
    return actor, identity, None


def curator_retire_in_transaction(db, context, *, operation_id, retire_target_id,
                                  expected_version, reason, source_envelope, rebuild_inputs, publish, groups):
    """An authenticated curator retires an active whole record, preserving full history."""
    from src.lib.validation_history.episodes import latest_effective_episode

    ep, _ = admission.lock_episode(db, context.history_scope, context.episode_id, require_open=False)
    artifact_id = ep.artifact_id
    actor, identity, saved_response = _saved_curator_retire_response(
        db, ep, context, operation_id=operation_id, retire_target_id=retire_target_id,
        expected_version=expected_version, reason=reason)
    if saved_response is not None:
        return saved_response
    if callable(source_envelope):
        source_envelope = source_envelope()
    latest = latest_effective_episode(db, artifact_id)
    if latest is None or latest.id != ep.id:
        raise store.HistoryConflict("Review round changed; refresh before removing this record")
    root = store._fact(db, artifact_id, retire_target_id, kind="target")
    if "object_ref" not in store._content(db, root):
        raise store.HistoryConflict("Retirement requires a whole-record target")
    state = store._current(db, artifact_id, root.id)
    if not state["active"]:
        raise store.HistoryConflict("This record is already removed from the results")
    if state["version"] != expected_version:
        raise store.HistoryConflict("Record version changed; refresh before removing this record")
    matches = [obj for obj in source_envelope.extracted_objects
               if obj.metadata["validation_history"]["target_id"] == root.id]
    if len(matches) != 1:
        raise store.HistoryConflict("Retirement entry is not in the current source")
    from src.lib.curation_workspace.workspace_layout import (
        require_visible_envelope_object_for_curator_write,
    )
    require_visible_envelope_object_for_curator_write(
        db,
        envelope_id=source_envelope.envelope_id,
        target_obj=matches[0],
        lock_envelope=True,
    )
    episode = selections.effective_episode(db, store._fact(db, artifact_id, ep.id))
    family = _family_removal(db, context, artifact_id, episode, source_envelope, [root.id],
                             groups=groups, origin="curator")
    before = rebuild_inputs(db, source_envelope)
    fact = append_fact(db, artifact_id,
        operation_id="record-retirement:" + operation_id,
        kind="record_retirement_decision", target_id=root.id, parent_id=ep.id,
        body={"identity": identity, "origin": "curator",
              "related_records": family.supporting, "supporting_links": family.links,
              "previous_obligations": episode["obligations"],
              "entry": matches[0].model_dump(mode="json")})
    store.apply_decisions_in_transaction(db, context.history_scope, artifact_id,
        operation_id="record-retire:" + operation_id, actor=actor, entries=[{
            "target_id": root.id, "expected_version": expected_version,
            "action": "retire", "reason": reason}, *family.entries])
    after = rebuild_inputs(db, family.envelope)
    changed = source_inputs.update(db, artifact_id, operation_id=operation_id,
        before=before, after=after, selection_id=fact.id)
    publication = publish(db, family.envelope, after, changed, fact.id)
    if ep.state == "open":
        manifest = selections.manifest_in_transaction(db, context.history_scope, artifact_id, episode_id=ep.id)
        if review_ready(manifest):
            ep.state = "complete"
    response = {"decision_id": fact.id, "decision": "retire", "target_id": root.id,
                "supporting_records": family.supporting_records,
                "retired": True, "affected_bindings": changed, "publication": publication,
                "source_state_sha256": selections.source_state_digest(db, artifact_id)}
    append_fact(db, artifact_id, operation_id="record-retirement-response:" + operation_id,
        kind="record_retirement_response", parent_id=fact.id,
        body={"identity": identity, "response": response})
    return response


def _saved_restore_response(db, ep, context, *, operation_id, restore_target_id, expected_version, reason):
    if context.actor_type != "curator" or context.actor_id != context.history_scope.owner_id:
        raise store.HistoryAccessError("Restoration requires the authenticated curator")
    bounded_text(operation_id, ep.policy["instruction_chars"], "Operation ID")
    bounded_text(reason, ep.policy["instruction_chars"], "Restoration reason")
    identity = {"target_id": restore_target_id, "expected_version": expected_version,
                "reason": reason, "actor": {"type": "curator", "id": context.actor_id}}
    previous = db.scalar(select(ValidationFact).where(
        ValidationFact.artifact_id == ep.artifact_id,
        ValidationFact.operation_id == "record-restore-response:" + operation_id))
    if previous is not None:
        saved = store._content(db, previous)
        if saved["identity"] != store.canonical(identity)[1]:
            raise store.HistoryConflict("Restoration operation identity conflict")
        return identity, saved["response"]
    return identity, None


def restore_in_transaction(db, context, *, operation_id, restore_target_id,
                           expected_version, reason, source_envelope, rebuild_inputs, publish):
    """An authenticated curator restores identity, never acceptance or an allowance."""
    from . import admission
    from src.lib.validation_history.episodes import latest_effective_episode
    from src.schemas.domain_envelope import CuratableObjectEnvelope
    ep, _ = admission.lock_episode(db, context.history_scope, context.episode_id, require_open=False)
    artifact_id = ep.artifact_id
    identity, saved_response = _saved_restore_response(
        db, ep, context, operation_id=operation_id, restore_target_id=restore_target_id,
        expected_version=expected_version, reason=reason)
    if saved_response is not None:
        return saved_response
    if callable(source_envelope):
        source_envelope = source_envelope()
    latest = latest_effective_episode(db, artifact_id)
    if latest is None or latest.id != ep.id:
        raise store.HistoryConflict("Review round changed; refresh before restoring")
    root = store._fact(db, artifact_id, restore_target_id, kind="target")
    if "object_ref" not in store._content(db, root):
        raise store.HistoryConflict("Restoration requires a whole-record target")
    state = store._current(db, artifact_id, root.id)
    if state["active"] or state["version"] != expected_version:
        raise store.HistoryConflict("Retirement version changed; refresh before restoring")
    retired = {record["target_id"]: record for record in retired_records(db, artifact_id)}
    if root.id not in retired:
        raise store.HistoryConflict("Record has no recorded retirement")
    retirement = store._fact(db, artifact_id, retired[root.id]["retirement"]["fact_id"])
    saved = store._shared_content(db, retirement)
    same_action = {target for target, record in retired.items() if record["retirement"]["fact_id"] == retirement.id}
    family = _reachable([root.id], saved.get("supporting_links", {}), same_action.__contains__)
    restored_ids = [target for target in retired if target in family]
    before = rebuild_inputs(db, source_envelope)
    updated = source_envelope.model_copy(deep=True)
    for target in restored_ids:
        member = retirement_member(retirement, saved, target)
        updated.extracted_objects.append(CuratableObjectEnvelope.model_validate(member["entry"]))
    _refuse_restoring_with_retired_references(db, artifact_id, updated, restored_ids)
    store.apply_decisions_in_transaction(db, context.history_scope, artifact_id,
        operation_id="record-restore:" + operation_id, actor=identity["actor"], entries=[
            {"target_id": target, "expected_version": retired[target]["version"], "action": "restore", "reason": reason}
            for target in restored_ids])
    # Source projection replays the latest selected extraction for this stable ID.
    from src.lib.validation_history.projection import source_envelope_in_transaction
    updated = source_envelope_in_transaction(db, context.history_scope, artifact_id, updated)
    after = rebuild_inputs(db, updated)
    # Restore prior extraction-only/curator coverage; validation coverage is rebuilt
    # from the saved canonical binding definitions by the trusted publication callback.
    restored = [item for item in saved["previous_obligations"]
                if item["mode"] != "validation"
                and family.intersection(store._target_lineage(db, artifact_id, item["target_id"]))]
    fact = append_fact(db, artifact_id, operation_id="record-restoration:" + operation_id,
        kind="record_restoration", target_id=root.id, parent_id=retirement.id,
        body={"identity": identity, "restored_obligations": restored, "restored_target_ids": restored_ids})
    changed = source_inputs.update(db, artifact_id, operation_id=operation_id,
        before=before, after=after, selection_id=fact.id)
    publication = publish(db, updated, after, changed, fact.id)
    response = {"restoration_id": fact.id, "target_id": root.id, "restored_target_ids": restored_ids, "publication": publication,
                "source_state_sha256": selections.source_state_digest(db, artifact_id)}
    if publication["ready"]:
        raise store.HistoryConflict("Restoration must reintroduce pending review coverage")
    append_fact(db, artifact_id, operation_id="record-restore-response:" + operation_id,
        kind="record_restoration_response", parent_id=fact.id, body={"identity": identity, "response": response})
    return response
