"""Durable, per-original-entry admission for targeted extractor follow-ups.

The authenticated adapter supplies the saved extractor receipt and selected
source. Model arguments can name existing entries and explain a question; they
cannot choose a different extractor, change originals, or replenish attempts.
"""

from sqlalchemy import select

from src.lib.validation_history import store
from src.models.sql.validation_history import ValidationFact
from src.models.sql.validation_review import ValidationReviewEpisode as Episode
from src.models.sql.validation_review import ValidationReviewWork as Work
from . import admission, specialist_context
from .audit import append_fact
from .decisions import bounded_text
from .work import enqueue_in_transaction


def review_round(db, episode):
    """The curator-requested round an admitted episode belongs to; None for the original round.

    A round opens only at an episode admitted with ``curator_round`` (the
    curator's explicit request for another review round). Machine renewals and
    independently admitted episodes without such an ancestor all share the
    original round, so they never replenish a follow-up.
    """
    while episode is not None:
        admitted = db.scalar(select(ValidationFact).where(
            ValidationFact.artifact_id == episode.artifact_id,
            ValidationFact.operation_id == "review-admission:" + episode.id,
        ))
        if store._content(db, admitted)["curator_round"]:
            return episode.id
        episode = db.get(Episode, episode.predecessor_id) if episode.predecessor_id else None
    return None


def attempt_counts(db, episode, entry_ids):
    """Immutable request count in the episode's review round, shared by admission and continuation.

    Every curator-requested round gives each record a fresh re-check. Inside a
    round, counting requests (not answers) keeps the ceiling across operation
    IDs, turns, reviewer runs and machine renewals.
    """
    counts = dict.fromkeys(entry_ids, 1)  # The immutable original is attempt 1.
    current = review_round(db, episode)
    rounds = {}
    for fact in db.scalars(select(ValidationFact).where(
        ValidationFact.artifact_id == episode.artifact_id,
        ValidationFact.kind == "extraction_followup_request",
    )):
        if fact.parent_id not in rounds:
            rounds[fact.parent_id] = review_round(db, db.get(Episode, fact.parent_id))
        if rounds[fact.parent_id] != current:
            continue
        body = store._content(db, fact)
        for entry_id in set(body["entry_ids"]).intersection(counts):
            counts[entry_id] += 1
    return counts


def followup_round_request_count(db, episode) -> int:
    """Count targeted follow-up invocations already admitted in this review round."""
    current = review_round(db, episode)
    rounds = {}
    count = 0
    for fact in db.scalars(select(ValidationFact).where(
        ValidationFact.artifact_id == episode.artifact_id,
        ValidationFact.kind == "extraction_followup_request",
    )):
        if fact.parent_id not in rounds:
            rounds[fact.parent_id] = review_round(db, db.get(Episode, fact.parent_id))
        if rounds[fact.parent_id] == current:
            count += 1
    return count


def followup_available(db, episode, entry_ids, check_followup):
    """All records in this packet share one artifact and its configured extractor."""
    if not entry_ids or check_followup is None:
        return dict.fromkeys(entry_ids, False)
    from src.lib.openai_agents.config import get_validation_review_max_followup_rounds

    round_limit = episode.policy.get("max_followup_rounds")
    if round_limit is None:
        round_limit = get_validation_review_max_followup_rounds()
    if followup_round_request_count(db, episode) >= round_limit:
        return dict.fromkeys(entry_ids, False)
    counts = attempt_counts(db, episode, entry_ids)
    ceiling = episode.policy["extraction_attempts_per_entry"]
    if any(count < ceiling for count in counts.values()) and check_followup():
        return {entry_id: counts[entry_id] < ceiling
                and store._has_baseline_subject(db, episode.artifact_id, entry_id)
                for entry_id in entry_ids}
    return dict.fromkeys(entry_ids, False)


def _latest_episode_packet(db, artifact_id, episode_id):
    from .reads import PACKET_KIND

    fact = db.scalar(select(ValidationFact).where(
        ValidationFact.artifact_id == artifact_id,
        ValidationFact.kind == PACKET_KIND,
        ValidationFact.parent_id == episode_id,
    ).order_by(ValidationFact.sequence.desc()).limit(1))
    return store._content(db, fact) if fact is not None else None


def resolve_entry_handles(db, artifact_id, episode_id, entry_ids):
    """Map packet R/D handles from this episode's latest review packet to canonical entry IDs.

    Raw entry target UUIDs pass through unchanged. Duplicate handles pointing at
    the same record collapse to one entry ID in first-seen order.
    """
    if not entry_ids:
        return list(entry_ids)
    packet = _latest_episode_packet(db, artifact_id, episode_id)
    if packet is None:
        return list(dict.fromkeys(entry_ids))
    roots = {item["record"]: item["target_id"] for item in packet["records"] if item["record"] is not None}
    handles = packet["handles"]
    resolved = []
    for raw in entry_ids:
        if raw in roots:
            resolved.append(roots[raw])
        elif raw in handles:
            root = roots.get(handles[raw]["record"])
            if root is None:
                raise ValueError(f"{raw}: this item belongs to no record, so targeted extraction cannot run")
            resolved.append(root)
        else:
            resolved.append(raw)
    return list(dict.fromkeys(resolved))


def _latest_covering_decision(db, ep, coverage):
    """Find the most recent decision in ``ep`` whose entries cover every requested entry."""
    dispositions = db.scalars(select(ValidationFact).where(
        ValidationFact.artifact_id == ep.artifact_id,
        ValidationFact.kind == "episode_disposition",
        ValidationFact.parent_id == ep.id,
    ).order_by(ValidationFact.sequence.desc()))
    for disp in dispositions:
        decision_op = "decision:" + disp.operation_id.removeprefix("episode-disposition:")
        candidate = db.scalar(select(ValidationFact).where(
            ValidationFact.artifact_id == ep.artifact_id,
            ValidationFact.kind == "decision",
            ValidationFact.operation_id == decision_op,
        ))
        if candidate is None:
            continue
        named = {item["target_id"] for item in store._content(db, candidate)["entries"]}
        if all(named.intersection(descendants) for descendants in coverage.values()):
            return candidate
    raise store.HistoryConflict("Parent decision must concern every requested entry")


def request(context, *, operation_id, entry_ids, instructions,
            receipt, current_entries, parent_decision_id=None, contributions=(), expected_source_sha=None):
    """Atomically freeze context, consume entitlement and enqueue one invocation.

    receipt/current_entries/contributions are runtime-owned, not tool arguments.
    Counting the immutable request, rather than successful answers, also fences
    interrupted and ambiguous provider submissions. A retry reuses its work ID.
    """
    with store.SessionLocal.begin() as db:
        ep, _ = admission.lock_episode(
            db, context.history_scope, context.episode_id, require_open=False
        )
        bounded_text(operation_id, ep.policy["instruction_chars"], "Operation ID")
        bounded_text(instructions, ep.policy["instruction_chars"], "Follow-up instructions")
        entry_ids = resolve_entry_handles(db, ep.artifact_id, ep.id, entry_ids)
        if parent_decision_id is not None and not isinstance(parent_decision_id, str):
            raise ValueError("parent_decision_id must be a string or null")
        normalized_parent = parent_decision_id.strip() if isinstance(parent_decision_id, str) else None
        if not normalized_parent:
            normalized_parent = None

        prior = db.scalar(select(Work).join(Episode, Episode.id == Work.episode_id).where(
            Episode.scope_id == ep.scope_id, Episode.artifact_id == ep.artifact_id,
            Work.operation_id == operation_id,
        ))
        if prior is not None:
            if prior.kind != "extraction_followup":
                raise store.HistoryConflict("Follow-up operation identity conflict")
            prior_parent = (prior.payload.get("identity") or {}).get("parent_decision_id")
            effective_parent = (
                normalized_parent
                if normalized_parent is not None
                else (prior_parent if prior.episode_id == ep.id else None)
            )
            identity = store.canonical({
                "entry_ids": entry_ids, "parent_decision_id": effective_parent,
                "instructions": instructions, "receipt": receipt,
                "actor": {"type": context.actor_type, "id": context.actor_id},
            })[1]
            if prior.payload["identity"] != identity:
                raise store.HistoryConflict("Follow-up operation identity conflict")
            return prior.id
        admission.lock_episode(db, context.history_scope, ep.id)
        if expected_source_sha is not None:
            from src.lib.validation_history.selections import source_state_digest
            if source_state_digest(db, ep.artifact_id) != expected_source_sha:
                raise store.HistoryConflict("Source changed before targeted extraction admission")
        specialist_context.entry_coverage(db, ep.artifact_id, entry_ids)
        # Every entry must have a reviewed descendant, not merely one entry in a
        # multi-entry request. No scientific inference about the decision reason.
        coverage = {entry_id: specialist_context.entry_coverage(db, ep.artifact_id, [entry_id])[1]
                    for entry_id in entry_ids}
        if normalized_parent is None:
            parent = _latest_covering_decision(db, ep, coverage)
            parent_decision_id = parent.id
        else:
            parent = store._fact(db, ep.artifact_id, normalized_parent, kind="decision")
            disposition = db.scalar(select(ValidationFact).where(
                ValidationFact.artifact_id == ep.artifact_id,
                ValidationFact.operation_id == "episode-disposition:" + parent.operation_id.removeprefix("decision:"),
            ))
            if disposition is None or disposition.parent_id != ep.id:
                raise store.HistoryConflict("Parent decision is outside this review episode")
            named = {item["target_id"] for item in store._content(db, parent)["entries"]}
            for descendants in coverage.values():
                if not named.intersection(descendants):
                    raise store.HistoryConflict("Parent decision must concern every requested entry")
            parent_decision_id = parent.id
        identity = store.canonical({
            "entry_ids": entry_ids, "parent_decision_id": parent_decision_id,
            "instructions": instructions, "receipt": receipt,
            "actor": {"type": context.actor_type, "id": context.actor_id},
        })[1]
        from src.lib.validation_history.selections import effective_episode
        from .record_scope import allowed_units
        episode_body = effective_episode(db, store._fact(db, ep.artifact_id, ep.id))
        permitted = allowed_units(episode_body)
        declared = [item for item in episode_body["obligations"] if item["target_id"] in permitted]
        if not all(any(item["target_id"] in descendants for item in declared)
                   for descendants in coverage.values()):
            raise store.HistoryAccessError("Follow-up entry is outside this episode")
        from src.lib.openai_agents.config import get_validation_review_max_followup_rounds

        round_limit = ep.policy.get("max_followup_rounds")
        if round_limit is None:
            round_limit = get_validation_review_max_followup_rounds()
        if followup_round_request_count(db, ep) >= round_limit:
            raise admission.ReviewStopped("followup_rounds_exhausted", resource=ep.id)
        counts = attempt_counts(db, ep, entry_ids)
        ceiling = ep.policy["extraction_attempts_per_entry"]
        # Entries with no follow-up left are reported, not investigated; the
        # rest still run. Only a request where every entry is spent stops.
        exhausted = [entry_id for entry_id in entry_ids if counts[entry_id] >= ceiling]
        if len(exhausted) == len(entry_ids):
            raise admission.ReviewStopped("extraction_attempts_exhausted", resource=exhausted[0],
                                          exhausted=exhausted)
        entry_ids = [entry_id for entry_id in entry_ids if entry_id not in exhausted]
        attempt = {entry_id: {"ordinal": counts[entry_id] + 1, "ceiling": ceiling,
                             "remaining_after": ceiling - counts[entry_id] - 1}
                   for entry_id in entry_ids}
        packet = specialist_context.assemble_in_transaction(
            db, context.history_scope, ep, operation_id="extraction:" + operation_id,
            entry_ids=entry_ids, parent_decision_id=parent_decision_id,
            instructions=instructions,
            current_entries={entry_id: current_entries[entry_id] for entry_id in entry_ids},
            attempt=attempt, purpose="targeted_extraction", contributions=contributions,
        )
        fact = append_fact(db, ep.artifact_id,
            operation_id="extraction-followup:" + operation_id,
            kind="extraction_followup_request", parent_id=ep.id,
            body={"entry_ids": entry_ids, "identity": identity, "attempt": attempt,
                  "context_ref": packet["history"]["records"][0],
                  **({"exhausted_entry_ids": exhausted} if exhausted else {})})
        return enqueue_in_transaction(
            db, context.history_scope, ep.id, operation_id=operation_id,
            kind="extraction_followup", charges={"reviewer_tokens": 0},
            payload={"identity": identity, "receipt": receipt, "entry_ids": entry_ids,
                     "request_ref": specialist_context.reference(fact),
                     "specialist_input": packet, "token_pool": "reviewer_tokens"},
        )


def exhausted_entries(scope, work_id):
    """Entries a follow-up request named but could not investigate: none were left."""
    with store.SessionLocal() as db:
        row = db.get(Work, work_id)
        if row is None or row.kind != "extraction_followup":
            raise store.HistoryAccessError("Not targeted extraction work")
        episode = db.get(Episode, row.episode_id)
        store._artifact(db, episode.artifact_id, scope)
        # The identity keeps every entry the reviewer named; the work keeps those it runs.
        return [entry_id for entry_id in row.payload["identity"]["entry_ids"]
                if entry_id not in row.payload["entry_ids"]]
