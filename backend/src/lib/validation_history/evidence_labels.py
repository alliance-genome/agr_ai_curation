"""Object-local routing labels for immutable evidence records."""
from collections.abc import Mapping

from src.lib.domain_packs.evidence_scope import evidence_record_field_paths, evidence_record_id
from .curator_authority import list_item_anchor_for_path, path_for_active_anchor


def bind_evidence_labels(refs, records):
    """Bind each indexed label when the record is attached to this object."""
    for record in records:
        for path in evidence_record_field_paths(record):
            if "[" not in path:
                continue
            try:
                anchor = list_item_anchor_for_path(refs, path)
            except ValueError:
                continue  # The routing policy treats malformed tags as literal names.
            if anchor is None:
                continue  # A missing element keeps the ordinary unclaimed-tag policy.
            anchors = refs.setdefault("evidence_label_anchors", {})
            # ID-less object-local records share the object's original label coordinates.
            labels = anchors.setdefault(evidence_record_id(record) or "", {})
            labels.setdefault(path, anchor)


def projected_evidence_record(record, refs, *, whole_record):
    """Return a validator view, omitting retired labels while preserving every live tag."""
    anchors = refs.get("evidence_label_anchors", {}).get(evidence_record_id(record) or "")
    if not anchors:
        return record
    changes = {}
    for label in evidence_record_field_paths(record):
        if label in anchors:
            current = path_for_active_anchor(refs, anchors[label])
            if current != label:
                changes[label] = current
    if not changes:
        return record

    def project_one(mapping):
        label = mapping.get("field_path")
        if not isinstance(label, str) or label not in changes:
            return mapping
        result = dict(mapping)
        if changes[label] is None:
            del result["field_path"]
        else:
            result["field_path"] = changes[label]
        return result

    result = dict(project_one(record))
    if isinstance(record.get("field_paths"), (list, tuple)):
        labels = []
        for label in record["field_paths"]:
            if isinstance(label, str) and label in changes:
                if changes[label] is None:
                    continue
                label = changes[label]
            labels.append(label)
        result["field_paths"] = labels
    if isinstance(record.get("envelope_target"), Mapping):
        result["envelope_target"] = project_one(record["envelope_target"])
    if isinstance(record.get("envelope_targets"), (list, tuple)):
        result["envelope_targets"] = [project_one(target) if isinstance(target, Mapping) else target
                                      for target in record["envelope_targets"]]
    if not whole_record and not evidence_record_field_paths(result):
        # A formerly indexed quote has no surviving destination. It must not
        # become untagged evidence, which would send it to every field check.
        return None
    return result
