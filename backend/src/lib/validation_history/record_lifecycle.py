"""Read whole-record lifecycle from immutable history, never from scientific text."""
from sqlalchemy import select
from src.models.sql.validation_history import ValidationFact
from . import store

# A record_retirement_decision retired its record when the review approved an
# extractor recommendation ("approve") or the review actor retired it on its own
# judgment ("retire"); "decline" left the record unchanged.
RETIRING_DECISIONS = frozenset({"approve", "retire"})


def records(db, artifact_id):
    result = []
    for target in db.scalars(select(ValidationFact).where(
            ValidationFact.artifact_id == artifact_id, ValidationFact.kind == "target")
            .order_by(ValidationFact.sequence)):
        original = store._shared_content(db, target)
        if ("object_ref" not in original
                or original.get("origin", {}).get("kind") == "validator_contribution"):
            continue
        state = store._current(db, artifact_id, target.id)
        result.append({"target_id": target.id, "object_id": original["object_ref"],
                       "active": state["active"], "version": state["version"],
                       "review": state["review"], "reason": state.get("reason")})
    return result


def active_records(db, artifact_id):
    return [record for record in records(db, artifact_id) if record["active"]]


def retirement_member(fact, body, target_id):
    """Read the saved snapshot and reason of one member of a retirement action."""
    if target_id == fact.target_id:
        return {"entry": body["entry"], "reason": body["identity"]["reason"]}
    return body["related_records"][target_id]


def retired_records(db, artifact_id):
    inactive = [record for record in records(db, artifact_id) if not record["active"]
                and store._current(db, artifact_id, record["target_id"]).get("action") == "retire"]
    pending = {record["target_id"] for record in inactive}
    actions = {}
    if pending:
        for fact in db.scalars(select(ValidationFact).where(
                ValidationFact.artifact_id == artifact_id,
                ValidationFact.kind.in_(("record_retirement_decision", "record_restoration")))
                .order_by(ValidationFact.sequence.desc())):
            body = store._shared_content(db, fact)
            if fact.kind == "record_restoration":
                # A later lifecycle action outside review can remove a restored record.
                # Its earlier retirement no longer authorizes another family restore.
                pending.discard(fact.target_id)
                pending.difference_update(body.get("restored_target_ids", ()))
                if not pending:
                    break
                continue
            affected = pending.intersection((fact.target_id, *body.get("related_records", ())))
            if affected and body["identity"]["decision"] not in RETIRING_DECISIONS:
                raise store.HistoryConflict("Retired record has no approving disposition")
            actions.update(dict.fromkeys(affected, fact))
            pending -= affected
            if not pending:
                break
    result = []
    for record in inactive:
        fact = actions.get(record["target_id"])
        if fact is None:
            continue  # Other lifecycle actions are not recorded retirements.
        body = store._shared_content(db, fact)
        proposal = None  # The review actor retired it itself; no extractor recommendation exists.
        if body["identity"]["decision"] == "approve":
            found = store._fact(db, artifact_id, fact.parent_id, kind="extraction_contribution")
            proposal = {"fact_id": found.id, "sha256": found.body_sha}
        actor = body["identity"].get("actor")
        retired_by = ("curator" if (actor or {}).get("type") == "curator" or body.get("origin") == "curator"
                      else "extractor_recommendation" if body["identity"]["decision"] == "approve"
                      else "review")
        result.append({**record, "retired_by": retired_by, "actor": actor,
                       "retirement": {"fact_id": fact.id, "sha256": fact.body_sha},
                       "proposal": proposal,
                       "original": {"fact_id": record["target_id"], "sha256": store._fact(db, artifact_id, record["target_id"]).body_sha}})
    return result


def counts(db, artifact_id, blockers):
    values = records(db, artifact_id)
    pending = set()
    active = {item["target_id"] for item in values if item["active"]}
    for blocker in blockers:
        if blocker["target_id"] is None:
            pending.update(active)
        else:
            pending.update(active.intersection(store._target_lineage(db, artifact_id, blocker["target_id"])))
    return {"active": sum(item["active"] for item in values),
            "retired": sum(not item["active"] for item in values),
            "pending": len(pending)}
