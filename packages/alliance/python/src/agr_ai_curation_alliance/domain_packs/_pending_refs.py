"""Shared pending_ref_id preservation, collision-free allocation, and target remapping helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def _clean_text(value: Any) -> str | None:
    text = str(value if value is not None else "").strip()
    return text or None


def staged_candidate_pending_ref_id(
    candidate: Any,
    staged_fields: Mapping[str, Any],
) -> str | None:
    """Return the candidate's staged pending_ref_id, if any."""

    pending_ref_id = _clean_text(staged_fields.get("pending_ref_id"))
    if pending_ref_id:
        return pending_ref_id
    pending_ref_ids = getattr(candidate, "pending_ref_ids", None)
    if isinstance(pending_ref_ids, str):
        return _clean_text(pending_ref_ids)
    if isinstance(pending_ref_ids, Sequence) and not isinstance(
        pending_ref_ids, (bytes, bytearray)
    ):
        for raw_ref in pending_ref_ids:
            pending_ref_id = _clean_text(raw_ref)
            if pending_ref_id:
                return pending_ref_id
    return None


def evidence_attachment_ref_ids(
    evidence_records: Sequence[Mapping[str, Any]],
) -> frozenset[str]:
    """Collect all pending_ref_id / object_id values referenced by evidence attachments.

    Reserving these IDs prevents generated supporting-object IDs or collision/fan-out
    suffixes from accidentally matching unrelated or unselected evidence records.
    """

    refs: set[str] = set()

    def _add_ref_fields(mapping: Any) -> None:
        if not isinstance(mapping, Mapping):
            return
        for key in ("pending_ref_id", "object_id"):
            value = _clean_text(mapping.get(key))
            if value is not None:
                refs.add(value)

    for record in evidence_records:
        if not isinstance(record, Mapping):
            continue
        _add_ref_fields(record)
        _add_ref_fields(record.get("object_ref"))
        _add_ref_fields(record.get("envelope_target"))
        raw_targets = record.get("envelope_targets")
        if isinstance(raw_targets, Sequence) and not isinstance(
            raw_targets, (str, bytes, bytearray)
        ):
            for target in raw_targets:
                _add_ref_fields(target)

    return frozenset(refs)


def allocate_pending_ref_id(
    preferred: str,
    used_ref_ids: set[str],
    *,
    reserved_ref_ids: frozenset[str] = frozenset(),
    allow_reserved_preferred: bool = False,
) -> str:
    """Allocate a globally unique pending_ref_id within one materialized envelope.

    When ``allow_reserved_preferred`` is True, ``preferred`` itself may claim a
    reserved staged ref if unused, while any collision fallback suffix still
    avoids ``reserved_ref_ids`` so a generated ID never collides with another
    candidate's staged ref or an existing evidence attachment ID.
    """

    if preferred not in used_ref_ids and (
        allow_reserved_preferred or preferred not in reserved_ref_ids
    ):
        used_ref_ids.add(preferred)
        return preferred

    suffix = 2
    candidate = f"{preferred}-{suffix}"
    while candidate in used_ref_ids or candidate in reserved_ref_ids:
        suffix += 1
        candidate = f"{preferred}-{suffix}"
    used_ref_ids.add(candidate)
    return candidate


def remap_evidence_record_targets(
    evidence_records_by_id: Mapping[str, dict[str, Any]],
    remappings: Sequence[tuple[str, str, str]],
    direct_links: set[tuple[str, str]],
) -> None:
    """Remap envelope target pending_ref_id references when materialization renames an object.

    ``remappings`` contains ``(evidence_record_id, source_pending_ref_id, target_pending_ref_id)``
    triples for objects whose materialized ``pending_ref_id`` differs from their staged ref
    (for example multi-evidence gene fan-out or duplicate staged-ref collision disambiguation).
    ``direct_links`` contains ``(evidence_record_id, pending_ref_id)`` pairs ONLY for
    materialized objects that retained their exact staged ref, so shared evidence preserves
    targets still in active use without cross-talk.
    """

    if not remappings:
        return

    grouped: dict[str, list[tuple[str, str]]] = {}
    for evidence_id, source_ref, target_ref in remappings:
        if source_ref == target_ref:
            continue
        pairs = grouped.setdefault(evidence_id, [])
        if (source_ref, target_ref) not in pairs:
            pairs.append((source_ref, target_ref))

    for evidence_id, pairs in grouped.items():
        record = evidence_records_by_id.get(evidence_id)
        if record is None:
            continue

        raw_targets: list[dict[str, Any]] = []
        existing_list = record.get("envelope_targets")
        if isinstance(existing_list, list):
            raw_targets.extend(
                dict(item) for item in existing_list if isinstance(item, Mapping)
            )
        existing_single = record.get("envelope_target")
        if isinstance(existing_single, Mapping):
            single_copy = dict(existing_single)
            if single_copy not in raw_targets:
                raw_targets.insert(0, single_copy)

        if raw_targets:
            updated_targets: list[dict[str, Any]] = []
            for target in raw_targets:
                target_ref_id = _clean_text(target.get("pending_ref_id"))
                matching_new_refs = [
                    new_ref for old_ref, new_ref in pairs if target_ref_id == old_ref
                ]
                if not matching_new_refs:
                    if target not in updated_targets:
                        updated_targets.append(target)
                    continue
                if target_ref_id is not None and (evidence_id, target_ref_id) in direct_links:
                    if target not in updated_targets:
                        updated_targets.append(target)
                for new_ref in matching_new_refs:
                    remapped = {**target, "pending_ref_id": new_ref}
                    if remapped not in updated_targets:
                        updated_targets.append(remapped)

            record["envelope_targets"] = updated_targets
            record["envelope_target"] = dict(updated_targets[0])

        top_pending_ref = _clean_text(record.get("pending_ref_id"))
        if top_pending_ref is not None and (evidence_id, top_pending_ref) not in direct_links:
            replacement = next(
                (new_ref for old_ref, new_ref in pairs if old_ref == top_pending_ref),
                None,
            )
            if replacement is not None:
                record["pending_ref_id"] = replacement

        raw_object_ref = record.get("object_ref")
        if isinstance(raw_object_ref, Mapping):
            obj_pending_ref = _clean_text(raw_object_ref.get("pending_ref_id"))
            if obj_pending_ref is not None and (evidence_id, obj_pending_ref) not in direct_links:
                replacement = next(
                    (new_ref for old_ref, new_ref in pairs if old_ref == obj_pending_ref),
                    None,
                )
                if replacement is not None:
                    record["object_ref"] = {**raw_object_ref, "pending_ref_id": replacement}
