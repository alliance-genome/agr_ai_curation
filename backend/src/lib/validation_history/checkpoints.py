"""Immutable checkpoint deltas avoid copying an expanding history at every revision."""

from difflib import SequenceMatcher

from sqlalchemy import case, select

from src.lib.persistence_sanitization import sanitize_persisted_json_value
from src.models.sql.validation_history import ValidationBody
from .store import HistoryConflict, _body, snapshot_sha256


def _list_changes(before, after, path):
    # Match unchanged runs by their exact JSON identity. A retirement at the
    # front and an edit at the end must not copy every record in between.
    old_keys = [snapshot_sha256(item) for item in before]
    new_keys = [snapshot_sha256(item) for item in after]
    common = min(len(before), len(after))
    prefix = next((i for i in range(common) if old_keys[i] != new_keys[i]), common)
    if prefix == common:
        if len(before) < len(after):
            return [{"op": "append", "path": list(path), "value": after[common:]}]
        if len(before) > len(after):
            return [{"op": "truncate", "path": list(path), "length": common}]
        return []
    old_stop, new_stop = len(before), len(after)
    while old_stop > prefix and new_stop > prefix and old_keys[old_stop - 1] == new_keys[new_stop - 1]:
        old_stop -= 1
        new_stop -= 1
    # Repeated values are still exact matches. Only align the edited middle.
    matcher = SequenceMatcher(None, old_keys[prefix:old_stop], new_keys[prefix:new_stop], autojunk=False)
    changes = []
    for tag, old_start, old_end, start, end in matcher.get_opcodes():
        if tag == "equal":
            continue
        old_count, new_count = old_end - old_start, end - start
        old_start += prefix
        start += prefix
        paired = min(old_count, new_count)
        for offset in range(paired):
            changes.extend(_changes(before[old_start + offset], after[start + offset], (*path, start + offset)))
        if old_count != new_count:
            changes.append({"op": "splice", "path": list(path), "start": start + paired,
                            "delete": old_count - paired, "value": after[start + paired:start + new_count]})
    return changes


def _changes(before, after, path=()):
    if isinstance(before, dict) and isinstance(after, dict):
        changes = [
            {"op": "remove", "path": [*path, key]} for key in before if key not in after
        ]
        for key, value in after.items():
            changes.extend(
                _changes(before[key], value, (*path, key))
                if key in before
                else [{"op": "set", "path": [*path, key], "value": value}]
            )
        return changes
    if isinstance(before, list) and isinstance(after, list):
        return _list_changes(before, after, path)
    if type(before) is type(after) and before == after:
        return []
    return [{"op": "set", "path": list(path), "value": after}]


def write_checkpoint_body(
    db, payload: dict, *, previous_sha: str | None, previous_payload: dict | None = None
) -> str:
    """Diff against the pinned parent, verifying a caller-supplied working copy when present."""
    payload = sanitize_persisted_json_value(payload, jsonb_numbers=True)
    if previous_sha is None and previous_payload is not None:
        raise HistoryConflict("Checkpoint predecessor is required for a supplied payload")
    if previous_sha is not None:
        if previous_payload is None:
            previous_payload = read_checkpoint_body(db, previous_sha)
        else:
            previous_payload = sanitize_persisted_json_value(previous_payload, jsonb_numbers=True)
            previous = db.get(ValidationBody, previous_sha)
            if previous is None:
                raise HistoryConflict("Checkpoint predecessor is unavailable")
            content = previous.content
            expected = (content["payload_sha256"] if content.get("checkpoint_encoding") == "delta/v1"
                        else snapshot_sha256(content))
            if snapshot_sha256(previous_payload) != expected:
                raise HistoryConflict("Current projection differs from its immutable checkpoint")
    return _body(
        db,
        {
            "checkpoint_encoding": "delta/v1",
            "parent_sha256": previous_sha,
            "payload_sha256": snapshot_sha256(payload),
            "changes": _changes(previous_payload, payload),
        },
    )


def read_checkpoint_body(db, sha: str) -> dict:
    # Walk just the hashes in PostgreSQL, then fetch the bodies in one round trip.
    # UNION deduplicates links so even cyclic ancestry terminates in the query.
    bodies = ValidationBody
    link = select(bodies.sha256, case(
        (bodies.content["checkpoint_encoding"].astext == "delta/v1", bodies.content["parent_sha256"].astext),
    ).label("parent_sha"))
    ancestry = link.where(bodies.sha256 == sha).cte(recursive=True)
    ancestry = ancestry.union(link.join(ancestry, bodies.sha256 == ancestry.c.parent_sha))
    # Column reads give replay private JSON trees, independent of any cached ORM rows.
    by_sha = dict(db.execute(select(bodies.sha256, bodies.content)
                             .join(ancestry, bodies.sha256 == ancestry.c.sha256)).all())
    chain = []
    seen = set()
    payload = None
    expected = None
    while sha is not None:
        if sha in seen:
            raise HistoryConflict("Checkpoint ancestry contains a cycle")
        seen.add(sha)
        body = by_sha.get(sha)
        if body is None:
            raise HistoryConflict("Checkpoint body is unavailable")
        if body.get("checkpoint_encoding") != "delta/v1":
            # Explicitly imported historical checkpoints are complete known bodies.
            payload = body
            break
        expected = expected or body["payload_sha256"]
        chain.append(body["changes"])
        sha = body["parent_sha256"]
    for changes in reversed(chain):
        for change in changes:
            path = change["path"]
            if change["op"] == "set" and not path:
                payload = change["value"]
                continue
            if payload is None:
                raise HistoryConflict("Checkpoint changes have no base payload")
            target = payload
            address = path[:-1] if change["op"] in {"set", "remove"} else path
            for token in address:
                target = target[token]
            if change["op"] == "set":
                target[path[-1]] = change["value"]
            elif change["op"] == "remove":
                del target[path[-1]]
            elif change["op"] == "append":
                target.extend(change["value"])
            elif change["op"] == "splice":
                start = change["start"]
                target[start:start + change["delete"]] = change["value"]
            elif change["op"] == "truncate":
                del target[change["length"] :]
            else:
                raise HistoryConflict("Unknown checkpoint operation")
    if not isinstance(payload, dict):
        raise HistoryConflict("Checkpoint does not reconstruct an object")
    if expected is not None and snapshot_sha256(payload) != expected:
        raise HistoryConflict(
            "Reconstructed checkpoint does not match its immutable hash"
        )
    return payload
