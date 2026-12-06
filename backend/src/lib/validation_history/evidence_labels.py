"""Object-local routing labels for immutable evidence records."""
from collections.abc import Mapping

from src.lib.domain_packs.evidence_scope import EvidenceRecordView, evidence_record_field_paths, evidence_record_id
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


def projected_evidence_record(view: EvidenceRecordView, refs, refs_by_owner, *, whole_record):
    """Route in object-local coordinates and display each attachment in its owner's coordinates."""
    record = view.record
    record_id = evidence_record_id(record) or ""

    def resolve(label, owner_refs):
        if isinstance(label, str):
            anchor = owner_refs.get("evidence_label_anchors", {}).get(record_id, {}).get(label)
            if anchor is not None:
                return path_for_active_anchor(owner_refs, anchor)
        return label

    local = {label: resolve(label, refs) for label in view.field_paths}
    field_paths = tuple(dict.fromkeys(path for path in local.values() if path is not None))
    if not whole_record and view.field_paths and not field_paths:
        # Retired labels must not turn into untagged evidence for every check.
        return None

    def project_one(mapping, owner_refs):
        label = mapping.get("field_path")
        current = resolve(label, owner_refs)
        if current == label:
            return mapping
        result = dict(mapping)
        if current is None:
            del result["field_path"]
        else:
            result["field_path"] = current
        return result

    def project_target(target):
        if not isinstance(target, Mapping):
            return target
        for key in ("object_id", "pending_ref_id"):
            if isinstance(target.get(key), str):
                return project_one(target, refs_by_owner.get((key, target[key]), {}))
        return project_one(target, refs)

    result = dict(project_one(record, refs))
    if isinstance(record.get("field_paths"), (list, tuple)):
        paths = []
        for label in record["field_paths"]:
            if isinstance(label, str):
                label = local.get(label, label)
                if label is None:
                    continue
            paths.append(label)
        result["field_paths"] = paths
    if isinstance(record.get("envelope_target"), Mapping):
        result["envelope_target"] = project_target(record["envelope_target"])
    if isinstance(record.get("envelope_targets"), (list, tuple)):
        result["envelope_targets"] = [project_target(target) for target in record["envelope_targets"]]
    return EvidenceRecordView(result, field_paths)
