"""Provider-neutral field-path patches for persisted domain envelopes."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from hashlib import sha256
from typing import Any, Mapping, Sequence
from uuid import uuid4

from src.lib.domain_packs.registry import LoadedDomainPack
from src.lib.domain_packs.resolvable_values import (
    CONTRACT_KEYS,
    CURATOR_OVERRIDE_KEY,
    CURATOR_OVERRIDE_METADATA_KEY,
    EXTRACTOR_PROPOSAL_PREFIX,
    LOOKUP_OUTCOME_KEY,
    OVERRULED_KEY_PREFIX,
    RESOLUTION_STATE_KEY,
    RESOLVED,
    ResolvableSpec,
    ResolvableValueError,
    apply_curator_identity,
    declared_resolvable_fields,
    declared_spec_for,
    has_resolution_state,
    is_curator_override,
    typed_identity_input,
)
from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry, ValidationBindingState
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    DomainEnvelope,
    FieldRef,
    HistoryActorType,
    HistoryEvent,
    HistoryEventKind,
    ObjectRef,
    ValidationFinding,
    ValidationFindingSeverity,
    ValidationFindingStatus,
    parse_field_path,
    validate_field_path_syntax,
)
from src.schemas.domain_pack_metadata import DomainPackFieldDefinition
from src.lib.agent_studio.profile_conformance import ResolvedGenericProfile

_MISSING = object()
ABSENT_COMPANION = object()  # Internal server-only sentinel for restoring a historically absent companion field.


def is_generic_attribute_path(path: str) -> bool:
    return path == "attributes" or path.startswith("attributes.") or path.startswith("attributes[")


class EnvelopeFieldPatchOperation(str, Enum):
    """Supported curator edit operations against one object payload field."""

    REPLACE = "replace"
    # One atomic curator override of a declared resolvable value's identity:
    # ``field_path`` names one identity field of the value (at the object root
    # too), ``value`` maps identity keys to their new values and ``before``
    # maps the same keys to their current values.
    REPLACE_IDENTITY = "replace_identity"
    # Remove one element of a list of resolvable values: ``field_path`` names
    # the element (``list[i]``), ``before`` is the stored element, ``value`` null.
    REMOVE = "remove"


class EnvelopeFieldPatchStatus(str, Enum):
    """Outcome for a curator field-path patch."""

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    STALE_REVISION = "stale_revision"


@dataclass(frozen=True)
class EnvelopeFieldPatch:
    """One optimistic-concurrency field patch against an envelope object."""

    envelope_id: str
    expected_revision: int
    object_id: str
    field_path: str
    before: Any
    value: Any
    operation: EnvelopeFieldPatchOperation = EnvelopeFieldPatchOperation.REPLACE
    reason: str | None = None
    patch_id: str = field(default_factory=lambda: f"curator-field-patch:{uuid4().hex}")
    confirm_unresolved: bool = False
    preserve_curator_authority: bool = False  # Internal server-resolved authority, never public input.
    verified_candidate_key: str | None = None  # Only after a live binding-scoped catalogue read.
    verified_binding_id: str | None = None
    companion_updates: Mapping[str, Any] = field(default_factory=dict)  # Server-resolved only; never a public request field.
    selected_value_action: str | None = None
    selection_reference: Mapping[str, Any] | None = None
    selected_state: Mapping[str, Any] | None = None  # Server-resolved only; never a public request field.


@dataclass(frozen=True)
class EnvelopeFieldPatchResult:
    """Validated patch outcome and envelope snapshot after applying history."""

    envelope: DomainEnvelope
    status: EnvelopeFieldPatchStatus
    errors: tuple[str, ...]
    before: Any
    after: Any
    object_type: str | None
    history_event_ids: tuple[str, ...]

    @property
    def accepted(self) -> bool:
        return self.status is EnvelopeFieldPatchStatus.ACCEPTED


def apply_curator_field_patch(
    envelope: DomainEnvelope,
    domain_pack: LoadedDomainPack,
    patch: EnvelopeFieldPatch,
    *,
    current_revision: int,
    actor_id: str,
    actor_display_name: str,
    registry: DomainPackValidationRegistry | None = None,
    profile: ResolvedGenericProfile | None = None,
    via: Mapping[str, Any] | None = None,
) -> EnvelopeFieldPatchResult:
    """Validate and apply one curator field edit to a domain envelope.

    A value that mirrors another object's validated value is a pass-through
    (``_mirror_pass_through``): its override is applied to the value it
    mirrors, and ``via`` names the object it came through in the audit.

    The patch is accepted only when the expected revision matches, the object
    exists, the field path is editable under the domain pack or bound profile,
    and ``before`` matches the current object payload value. Profile attribute
    edits require the exact saved pin and closed profile conformance; other
    fields retain the domain pack's protected/editable policy.
    """

    validation_registry = registry or DomainPackValidationRegistry.from_domain_pack(
        domain_pack
    )
    errors: list[str] = []

    if patch.envelope_id != envelope.envelope_id:
        return _rejected_without_history(
            envelope=envelope,
            status=EnvelopeFieldPatchStatus.REJECTED,
            errors=("patch envelope_id does not match envelope",),
            before=None,
            after=patch.value,
        )

    if patch.expected_revision != current_revision:
        return _rejected_without_history(
            envelope=envelope,
            status=EnvelopeFieldPatchStatus.STALE_REVISION,
            errors=(
                "patch expected_revision "
                f"{patch.expected_revision} does not match current revision "
                f"{current_revision}",
            ),
            before=None,
            after=patch.value,
        )

    object_index, domain_object = _object_index_for_stable_id(envelope, patch.object_id)
    object_ref = domain_object.to_object_ref() if domain_object is not None else None
    current_before: Any = None
    object_type = domain_object.object_type if domain_object is not None else None

    mirrored = (
        _mirror_pass_through(envelope, domain_object, patch, domain_pack, validation_registry)
        if domain_object is not None
        else None
    )
    if isinstance(mirrored, tuple):
        target_patch, target_via = mirrored
        return apply_curator_field_patch(
            envelope,
            domain_pack,
            target_patch,
            current_revision=current_revision,
            actor_id=actor_id,
            actor_display_name=actor_display_name,
            registry=validation_registry,
            profile=profile,
            via=target_via,
        )
    if isinstance(mirrored, str):
        errors.append(mirrored)

    try:
        validate_field_path_syntax(patch.field_path)
    except ValueError as exc:
        errors.append(f"field_path is invalid: {exc}")

    if domain_object is None or object_index is None:
        errors.append(f"object_id '{patch.object_id}' was not found in the envelope")
    elif not errors:
        field_definition = _field_definition_for(
            validation_registry,
            domain_object.object_type,
            patch.field_path,
        )
        resolvable_fields = declared_resolvable_fields(domain_pack.metadata, domain_object.object_type)
        override = _override_target(patch, resolvable_fields)
        identity_leaf = _identity_leaf_target(patch, resolvable_fields)
        if profile is not None and is_generic_attribute_path(patch.field_path):
            # The saved closed profile, not the global generic pack, owns these
            # paths. Validate the replacement below before any history mutation.
            if patch.operation is EnvelopeFieldPatchOperation.REPLACE_IDENTITY:
                errors.append(f"operation '{patch.operation.value}' is not supported for profile fields")
            profile.require_receipt(domain_object.metadata.get("generic_profile_ref", {}))
        elif patch.operation is EnvelopeFieldPatchOperation.REPLACE_IDENTITY and override is None:
            errors.append(
                f"field_path '{patch.field_path}' is not an identity field of a declared resolvable value"
            )
        elif patch.operation is EnvelopeFieldPatchOperation.REMOVE:
            errors.extend(
                _removal_errors(domain_object, patch, resolvable_fields, registry=validation_registry)
            )
        elif override is not None:
            errors.extend(
                _override_errors(domain_object, patch, *override, registry=validation_registry)
            )
        elif field_definition is None:
            errors.append(
                f"field_path '{patch.field_path}' is not declared for object_type "
                f"'{domain_object.object_type}'"
            )
        else:
            editable, policy = _field_editability(field_definition)
            if policy["protected"]:
                errors.append(f"field_path '{patch.field_path}' is protected")
            elif not editable:
                errors.append(
                    f"field_path '{patch.field_path}' is not declared editable"
                )
            else:
                errors.extend(_resolvable_edit_errors(patch, resolvable_fields))
                if identity_leaf is not None and not errors:
                    # One identity field of a declared value: the override rules of the whole value apply.
                    errors.extend(
                        _override_scope_errors(domain_object, patch, *identity_leaf, registry=validation_registry)
                    )

        current_before = _current_before(domain_object.payload, patch, override)
        identity_without_value = patch.operation is EnvelopeFieldPatchOperation.REPLACE_IDENTITY and override is None
        if not identity_without_value and current_before != patch.before:
            errors.append(
                f"before does not match current value for field_path '{patch.field_path}'"
            )
        if patch.companion_updates:
            if patch.verified_candidate_key is None and patch.selected_value_action is None:
                errors.append("companion_updates require a server-verified selection")
            else:
                for companion_path, companion_value in patch.companion_updates.items():
                    try:
                        validate_field_path_syntax(companion_path)
                    except ValueError as exc:
                        errors.append(f"companion field_path '{companion_path}' is invalid: {exc}")
                        continue
                    if _field_definition_for(validation_registry, domain_object.object_type, companion_path) is None:
                        errors.append(
                            f"companion field_path '{companion_path}' is not declared for object_type "
                            f"'{domain_object.object_type}'"
                        )
                        continue
                    bare_companion = _bare_path(companion_path)
                    routed_matches = [
                        binding
                        for binding in validation_registry.bindings
                        if domain_object.object_type in binding.object_types
                        and binding.routes is not None
                        and binding.route_by_path is not None
                        and _bare_path(binding.route_by_path) == bare_companion
                    ]
                    if patch.verified_candidate_key is not None:
                        valid_picker_route = any(
                            binding.binding_id == patch.verified_binding_id
                            and isinstance(companion_value, str)
                            and companion_value in (binding.routes or {})
                            for binding in routed_matches
                        )
                        if not valid_picker_route:
                            errors.append(
                                f"companion field_path '{companion_path}' does not match verified binding route"
                            )
                    elif not routed_matches:
                        errors.append(
                            f"companion field_path '{companion_path}' is not a routed binding selector"
                        )

    from src.lib.validation_history.assessments import open_assessments, settle_assessments
    assessment_fields = open_assessments(envelope, domain_object, patch.field_path,
        descendants=True, include_settled=True) if domain_object is not None else []
    assessments = [finding for finding in assessment_fields if finding.status.value == "open"]
    # A size-changing collection replacement has no stable per-item mapping.
    # Require explicit acknowledgement rather than infer which shifted item was edited.
    if assessments and not patch.confirm_unresolved and patch.operation is EnvelopeFieldPatchOperation.REPLACE:
        prefix = parse_field_path(patch.field_path)
        for finding in assessments:
            assert finding.field_ref is not None
            old, new = patch.before, patch.value
            for token in parse_field_path(finding.field_ref.field_path)[len(prefix):]:
                if isinstance(old, list) and (not isinstance(new, list) or len(old) != len(new)):
                    errors.append("Confirm the listed uncertainties before changing this collection's size")
                    break
                if isinstance(token, int):
                    if not isinstance(old, list) or not isinstance(new, list) or token >= len(old):
                        break
                    old, new = old[token], new[token]
                else:
                    if not isinstance(old, dict) or not isinstance(new, dict) or token not in old or token not in new:
                        break
                    old, new = old[token], new[token]
    if patch.confirm_unresolved and (not assessments or patch.operation is not EnvelopeFieldPatchOperation.REPLACE):
        errors.append("Confirmation requires a current unresolved plain field")
    if errors:
        rejected = _with_rejection_history(
            envelope=envelope,
            patch=patch,
            errors=tuple(errors),
            current_revision=current_revision,
            actor_id=actor_id,
            object_ref=object_ref,
            before=current_before,
            object_type=object_type,
        )
        return EnvelopeFieldPatchResult(
            envelope=rejected,
            status=EnvelopeFieldPatchStatus.REJECTED,
            errors=tuple(errors),
            before=current_before,
            after=patch.value,
            object_type=object_type,
            history_event_ids=(rejected.history[-1].event_id or "",),
        )

    assert domain_object is not None
    assert object_index is not None
    assert object_ref is not None

    staged_payload = copy.deepcopy(domain_object.payload)
    override_audit: dict[str, Any] | None = None
    if patch.selected_value_action == "withdraw_override":
        override_audit = _apply_selected_withdrawal(staged_payload, patch, domain_pack, domain_object.object_type,
            profile=profile, actor_id=actor_id, actor_display_name=actor_display_name)
    elif profile is not None and is_generic_attribute_path(patch.field_path):
        if patch.operation is EnvelopeFieldPatchOperation.REMOVE:
            staged_payload["attributes"], override_audit = profile.remove_curator_element(
                staged_payload.get("attributes", {}),
                patch.field_path,
                actor_id=actor_id,
                actor_display_name=actor_display_name,
                at=datetime.now(timezone.utc).isoformat(),
            )
        else:
            # A profile value's identity edit is a curator override, like a pack value's.
            staged_payload["attributes"], override_audit = profile.apply_curator_edit(
                staged_payload.get("attributes", {}),
                patch.field_path,
                patch.value,
                actor_id=actor_id,
                actor_display_name=actor_display_name,
                at=datetime.now(timezone.utc).isoformat(),
            )
    companion_audit: dict[str, dict[str, Any]] = {}
    try:
        if patch.selected_value_action == "withdraw_override":
            pass  # Already resolved through authorized current-selection history.
        elif patch.operation is EnvelopeFieldPatchOperation.REMOVE and (
            profile is None or not is_generic_attribute_path(patch.field_path)
        ):
            override_audit = _remove_list_element(
                staged_payload, patch.field_path, actor_id=actor_id, actor_display_name=actor_display_name,
            )
        elif profile is None or not is_generic_attribute_path(patch.field_path):
            handled, override_audit = _apply_resolvable_edit(
                staged_payload,
                patch,
                domain_pack=domain_pack,
                object_type=domain_object.object_type,
                actor_id=actor_id,
                actor_display_name=actor_display_name,
                registry=validation_registry,
            )
            if not handled:
                set_payload_value(staged_payload, patch.field_path, patch.value)
        if patch.companion_updates:
            for companion_path, companion_value in patch.companion_updates.items():
                prior_companion = _payload_value(staged_payload, companion_path)
                if companion_value is ABSENT_COMPANION:
                    parts = parse_field_path(companion_path)
                    container = staged_payload
                    for part in parts[:-1]:
                        if isinstance(container, dict) and isinstance(part, str) and part in container:
                            container = container[part]
                        elif isinstance(container, list) and isinstance(part, int) and 0 <= part < len(container):
                            container = container[part]
                        else:
                            container = None
                            break
                    if isinstance(container, dict) and parts and isinstance(parts[-1], str):
                        container.pop(parts[-1], None)
                    companion_audit[companion_path] = {
                        "before": None if prior_companion is _MISSING else copy.deepcopy(prior_companion),
                        "after": None,
                        "present": False,
                    }
                else:
                    set_payload_value(staged_payload, companion_path, copy.deepcopy(companion_value))
                    companion_audit[companion_path] = {
                        "before": None if prior_companion is _MISSING else copy.deepcopy(prior_companion),
                        "after": copy.deepcopy(companion_value),
                    }
            if override_audit is not None:
                override_audit = {**override_audit, "companion_updates": companion_audit}
    except (ValueError, ResolvableValueError) as exc:
        rejected = _with_rejection_history(
            envelope=envelope,
            patch=patch,
            errors=(str(exc),),
            current_revision=current_revision,
            actor_id=actor_id,
            object_ref=object_ref,
            before=current_before,
            object_type=object_type,
        )
        return EnvelopeFieldPatchResult(
            envelope=rejected,
            status=EnvelopeFieldPatchStatus.REJECTED,
            errors=(str(exc),),
            before=current_before,
            after=patch.value,
            object_type=object_type,
            history_event_ids=(rejected.history[-1].event_id or "",),
        )

    updated_objects = list(envelope.extracted_objects)
    object_metadata = dict(domain_object.metadata)
    retired_target_id = None
    if patch.operation is EnvelopeFieldPatchOperation.REMOVE:
        from src.lib.validation_history.runtime import retire_element_projection
        object_metadata, retired_target_id = retire_element_projection(object_metadata, patch.field_path, payload=domain_object.payload)
    if override_audit is not None:
        # Audit trail of curator validation overrides: who, when, what was there before.
        object_metadata[CURATOR_OVERRIDE_METADATA_KEY] = [
            *object_metadata.get(CURATOR_OVERRIDE_METADATA_KEY, []),
            {**override_audit, "field_path": patch.field_path, "patch_id": patch.patch_id, **(via or {})},
        ]
    updated_object = domain_object.model_copy(
        update={"payload": staged_payload, "metadata": object_metadata}
    )
    updated_objects[object_index] = updated_object
    settled_envelope = envelope.model_copy(update={"extracted_objects": updated_objects})
    if override_audit is not None:
        settled_envelope = settle_value_findings(
            settled_envelope,
            updated_object,
            value_path=override_audit["value_path"],
            action=override_audit["action"],
            registry=validation_registry,
            actor_id=actor_id,
            picker_binding_id=patch.verified_binding_id,
        )
        # Objects that mirror this value (fields naming a binding that validates it)
        # follow the curator's identity and finding settlement now, as the next validator run would.
        settled_envelope = _follow_mirrors(
            settled_envelope,
            updated_object,
            domain_pack,
            validation_registry,
            value_path=override_audit["value_path"],
            action=override_audit["action"],
            actor_id=actor_id,
            picker_binding_id=patch.verified_binding_id,
        )
    changed_companion_paths = {
        cpath for cpath, change in companion_audit.items() if change["before"] != change["after"]
    }
    if changed_companion_paths:
        settled_envelope = flag_dependent_scope_changes(
            settled_envelope,
            updated_object,
            prior_payload=domain_object.payload,
            registry=validation_registry,
            changed_paths=changed_companion_paths,
        )

    # Parent editors may show several plain leaves. Only explicit confirmation
    # acknowledges all shown findings; ordinary edits settle changed leaves only.
    assessments = [finding for finding in assessments
        if finding.field_ref is not None and (patch.confirm_unresolved or
        _payload_value(domain_object.payload, finding.field_ref.field_path) !=
        _payload_value(updated_object.payload, finding.field_ref.field_path))]
    assessment_edit = bool(assessments) and patch.operation is EnvelopeFieldPatchOperation.REPLACE
    if assessment_edit:
        settled_envelope = settle_assessments(settled_envelope, {f.finding_id for f in assessments})
    curator_value = None
    if profile is not None:
        validator_destinations = {path for mapping in profile.contract.validator_mappings for path in mapping.outputs.values()}
    else:
        validator_destinations = {
            path for match in validation_registry.match_bindings(envelope)
            if match.object_envelope is not None and
            (match.object_envelope.object_id or match.object_envelope.pending_ref_id) == (domain_object.object_id or domain_object.pending_ref_id)
            for path in [*match.binding.expected_result_fields.values(), *(match.binding.optional_result_fields or {}).values()]
            if isinstance(path, str)
        }
    from src.lib.agent_studio.profile_conformance import declared_value_path
    edited_path = declared_value_path(patch.field_path)
    validator_owned_field = any(edited_path == path or edited_path.startswith(path + ".") or path.startswith(edited_path + ".") or path.startswith(edited_path + "[]")
        for path in (declared_value_path(destination) for destination in validator_destinations))
    authority_edit = patch.operation is not EnvelopeFieldPatchOperation.REMOVE and (override_audit is not None or validator_owned_field or patch.preserve_curator_authority or bool(assessment_fields) or "selected_contribution" in domain_object.metadata)
    if authority_edit and "validation_history" in domain_object.metadata:
        from src.lib.validation_history.curator_authority import payload_changes, bind_patch_anchors
        originals_by_id = {obj.object_id or obj.pending_ref_id: obj for obj in envelope.extracted_objects}
        changes = []
        for obj in settled_envelope.extracted_objects:
            prior = originals_by_id[obj.object_id or obj.pending_ref_id]
            changes.extend(payload_changes(prior.payload, obj.payload, prior.metadata["validation_history"]["target_id"]))
        # Persist each unchanged acknowledgement at its stable leaf anchor,
        # including when another value in the same collection was edited.
        changed_paths = {change["path"] for change in changes
                         if change["target_id"] == domain_object.metadata["validation_history"]["target_id"]}
        for finding in assessments:
            assert finding.field_ref is not None
            path = finding.field_ref.field_path
            value = _payload_value(updated_object.payload, path)
            if path not in changed_paths and value is not _MISSING:
                changes.append({"target_id": domain_object.metadata["validation_history"]["target_id"],
                                "path": path, "present": True, "value": copy.deepcopy(value)})
        curator_value = {
            "target_id": domain_object.metadata["validation_history"]["target_id"],
            "object_id": domain_object.object_id or domain_object.pending_ref_id,
            "value_path": override_audit["value_path"] if override_audit is not None else patch.field_path,
            "action": patch.selected_value_action or "override", "changes": changes,
            "atomic": override_audit is not None,
            "contributor_completion_id": domain_object.metadata.get("selected_contribution", {}).get("completion_id"),
            "reason": patch.reason,
        }
        curator_value = bind_patch_anchors(envelope, curator_value)
    history_edits = []
    from src.lib.validation_history.runtime import replace_projection_targets
    rewritten = []
    originals = {obj.object_id or obj.pending_ref_id: obj for obj in envelope.extracted_objects}
    for obj in settled_envelope.extracted_objects:
        prior = originals[obj.object_id or obj.pending_ref_id]
        is_removed_object = (
            patch.operation is EnvelopeFieldPatchOperation.REMOVE
            and (obj.object_id or obj.pending_ref_id) == (updated_object.object_id or updated_object.pending_ref_id)
        )
        if "validation_history" in prior.metadata and not is_removed_object and curator_value is None:
            replacement_path = None
            if (obj.object_id or obj.pending_ref_id) == (updated_object.object_id or updated_object.pending_ref_id):
                replacement_path = override_audit["value_path"] if override_audit is not None else patch.field_path
            obj, edits = replace_projection_targets(prior, obj, replacement_path=replacement_path)
            if edits["changes"] or edits["additions"]:
                history_edits.append(edits)
        rewritten.append(obj)
    settled_envelope = settled_envelope.model_copy(update={"extracted_objects": rewritten})

    field_ref = FieldRef(
        object_ref=updated_object.to_object_ref(),
        # A removal changed the list; the removed element's path stays in the details.
        field_path=(
            _format_path(parse_field_path(patch.field_path)[:-1])
            if patch.operation is EnvelopeFieldPatchOperation.REMOVE
            else patch.field_path
        ),
    )
    details = {
        "patch_id": patch.patch_id,
        "status": EnvelopeFieldPatchStatus.ACCEPTED.value,
        "operation": patch.operation.value,
        "expected_revision": patch.expected_revision,
        "current_revision": current_revision,
        "object_id": patch.object_id,
        "object_type": updated_object.object_type,
        "field_path": patch.field_path,
        "before": current_before,
        "after": patch.value,
        "reason": patch.reason,
        "confirm_unresolved": patch.confirm_unresolved,
        "settled_assessment_ids": [finding.finding_id for finding in assessments] if assessment_edit else [],
        "selected_value_action": patch.selected_value_action,
        "selection_reference": dict(patch.selection_reference) if patch.selection_reference is not None else None,
    }
    if curator_value is not None:
        details["curator_value"] = curator_value
    if companion_audit:
        details["companion_updates"] = companion_audit
    if history_edits:
        details["validation_history_edits"] = {"actor_id": actor_id,
            "reason": patch.reason or "Curator changed source values", "objects": history_edits}
    if retired_target_id is not None:
        details["validation_history_retirement"] = {
            "target_id": retired_target_id, "actor_id": actor_id,
            "reason": patch.reason or "Curator retired the item",
        }
    field_event = _curator_event(
        envelope=envelope,
        event_type=HistoryEventKind.FIELD_UPDATED,
        actor_id=actor_id,
        message=f"Curator updated {patch.field_path}.",
        field_ref=field_ref,
        details=details,
    )
    accepted_event = _curator_event(
        envelope=envelope,
        event_type=HistoryEventKind.CURATOR_FIELD_PATCH_ACCEPTED,
        actor_id=actor_id,
        message="Curator field patch accepted.",
        field_ref=field_ref,
        details=details,
    )
    updated_envelope = _validated_envelope(
        settled_envelope.model_copy(
            update={"history": [*settled_envelope.history, field_event, accepted_event]}
        )
    )
    return EnvelopeFieldPatchResult(
        envelope=updated_envelope,
        status=EnvelopeFieldPatchStatus.ACCEPTED,
        errors=(),
        before=current_before,
        after=patch.value,
        object_type=updated_object.object_type,
        history_event_ids=(
            field_event.event_id or "",
            accepted_event.event_id or "",
        ),
    )


_OVERRIDE_REOPENABLE_FINDING_CODES = frozenset(
    {
        "domain_pack.validator_unresolved",
        "domain_pack.validator_error",
        "domain_pack.validator_output_incomplete",
        "domain_pack.validator_expected_field_missing",
    }
)
_CLEARED_REMOVABLE_FINDING_CODES = frozenset(
    {
        "domain_pack.curator_override",
        "domain_pack.validator_resolved",
    }
)


def _path_within_value(
    field_path: str,
    *,
    value_path: str,
    root_keys: set[str],
) -> bool:
    if value_path:
        return field_path == value_path or field_path.startswith((f"{value_path}.", f"{value_path}["))
    try:
        parts = parse_field_path(field_path)
    except ValueError:
        return False
    return len(parts) == 1 and str(parts[0]) in root_keys


def _follow_mirrors(
    envelope: DomainEnvelope,
    source: CuratableObjectEnvelope,
    domain_pack: LoadedDomainPack,
    registry: DomainPackValidationRegistry,
    *,
    value_path: str,
    action: str,
    actor_id: str | None,
    picker_binding_id: str | None,
) -> DomainEnvelope:
    """Carry an override, clear or restore of ``source``'s value to the objects mirroring it."""

    from src.lib.domain_packs.materialization import _materialized_field_path, follow_referenced_value

    expected_result_fields_by_binding = {
        binding.binding_id: binding.for_payload(source.payload).expected_result_fields
        for binding in registry.bindings
        if source.object_type in binding.object_types
    }
    source_definition = registry.object_definitions_by_type.get(source.object_type)
    if source_definition is not None:
        source_fields = {field.field_path: field for field in source_definition.fields}
        source_resolvable_fields = declared_resolvable_fields(domain_pack.metadata, source.object_type)
        source_spec = declared_spec_for(
            source_resolvable_fields,
            parse_field_path(value_path) if value_path else (),
        )
        source_root_keys = set(CONTRACT_KEYS) | set(source_spec.identity_keys if source_spec is not None else ())
        scoped_expected_by_binding: dict[str, dict[str, str]] = {}
        for binding_id, expected_fields in expected_result_fields_by_binding.items():
            scoped = {
                result_field: raw_path
                for result_field, raw_path in expected_fields.items()
                if isinstance(raw_path, str)
                and raw_path.strip()
                and (materialized := _materialized_field_path(raw_path, declared_fields=source_fields))
                is not None
                and _path_within_value(materialized, value_path=value_path, root_keys=source_root_keys)
            }
            if scoped:
                scoped_expected_by_binding[binding_id] = scoped
    else:
        scoped_expected_by_binding = expected_result_fields_by_binding

    envelope = follow_referenced_value(
        envelope,
        source,
        metadata=domain_pack.metadata,
        expected_result_fields_by_binding=scoped_expected_by_binding,
    )
    return settle_mirror_findings(
        envelope,
        source,
        value_path=value_path,
        action=action,
        registry=registry,
        actor_id=actor_id,
        picker_binding_id=picker_binding_id,
    )


def settle_mirror_findings(
    envelope: DomainEnvelope,
    source: CuratableObjectEnvelope,
    *,
    value_path: str,
    action: str,
    registry: DomainPackValidationRegistry,
    actor_id: str | None,
    picker_binding_id: str | None,
) -> DomainEnvelope:
    """Settle or reopen mirrored write-back findings on objects referencing ``source``.

    Scoped strictly by ``(binding_id, source object, result_field)`` so edits to one
    binding, component, or source mention never touch unrelated mirrored findings.
    """

    from src.lib.domain_packs.materialization import (
        CURATOR_OVERRIDE_DISAGREEMENT_CODE,
        _materialized_field_path,
        _materialized_field_paths,
        _source_decision,
    )
    from src.lib.domain_packs.validation_findings import _history_event_for_resolved_finding
    from src.lib.validation_history.assessments import FINDING_CODE as ASSESSMENT_CODE

    if not envelope.validation_findings:
        return envelope
    source_definition = registry.object_definitions_by_type.get(source.object_type)
    if source_definition is None:
        return envelope

    source_fields = {field.field_path: field for field in source_definition.fields}
    source_resolvable_fields = declared_resolvable_fields(registry.domain_pack.metadata, source.object_type)
    source_spec = declared_spec_for(
        source_resolvable_fields,
        parse_field_path(value_path) if value_path else (),
    )
    source_root_keys = set(CONTRACT_KEYS) | set(source_spec.identity_keys if source_spec is not None else ())
    expected_result_fields_by_binding = {
        binding.binding_id: binding.for_payload(source.payload).expected_result_fields
        for binding in registry.bindings
        if source.object_type in binding.object_types
        and (picker_binding_id is None or binding.binding_id == picker_binding_id)
    }

    affected_result_fields_by_binding: dict[str, set[str]] = {}
    for binding_id, expected_fields in expected_result_fields_by_binding.items():
        for result_field, raw_path in expected_fields.items():
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            materialized = _materialized_field_path(raw_path, declared_fields=source_fields)
            if materialized is None:
                continue
            if _path_within_value(materialized, value_path=value_path, root_keys=source_root_keys):
                affected_result_fields_by_binding.setdefault(binding_id, set()).add(result_field)
    if not affected_result_fields_by_binding:
        return envelope

    source_keys = set(source.ref_keys())
    source_container = _payload_value(source.payload, value_path) if value_path else source.payload
    value_now_unresolved = action in {"cleared", "withdrawn"} and (
        not isinstance(source_container, Mapping)
        or source_container.get(RESOLUTION_STATE_KEY) != RESOLVED
    )

    mirror_targets_by_ref_key: dict[
        tuple[str, str],
        tuple[dict[str, set[str]], dict[tuple[str, str], set[str]]],
    ] = {}
    for domain_object in envelope.extracted_objects:
        if source_keys.intersection(domain_object.ref_keys()):
            continue
        if not any(ref.ref_key() in source_keys for ref in domain_object.object_refs):
            continue
        object_definition = registry.object_definitions_by_type.get(domain_object.object_type)
        if object_definition is None:
            continue
        ref_declared_fields = {field.field_path: field for field in object_definition.fields}
        matched_paths_by_binding: dict[str, set[str]] = {}
        matched_paths_by_binding_and_rf: dict[tuple[str, str], set[str]] = {}
        for binding_id, affected_rfs in affected_result_fields_by_binding.items():
            declared_for_binding = [
                field
                for field in object_definition.fields
                if field.metadata.get("validation_result_binding_id") == binding_id
            ]
            if not declared_for_binding:
                continue
            # Follow the same source-decision rule as follow_referenced_value: if value
            # propagation did not apply for this component, do not touch its findings.
            source_decision = _source_decision(
                expected_result_fields_by_binding[binding_id],
                declared_for_binding,
                target=source,
                target_fields=source_fields,
                target_resolvable_fields=source_resolvable_fields,
            )
            if source_decision is None:
                continue
            for declared_field in declared_for_binding:
                if declared_field.field_path not in source_decision.values:
                    continue
                raw_rf = declared_field.metadata.get("validation_result_field")
                if not isinstance(raw_rf, str):
                    continue
                rf = raw_rf.strip()
                if rf not in affected_rfs:
                    continue
                expanded = _materialized_field_paths(
                    declared_field.field_path,
                    declared_fields=ref_declared_fields,
                )
                if not expanded:
                    continue
                matched_paths_by_binding.setdefault(binding_id, set()).update(expanded)
                matched_paths_by_binding_and_rf.setdefault((binding_id, rf), set()).update(expanded)
        if not matched_paths_by_binding:
            continue
        for ref_key in domain_object.ref_keys():
            mirror_targets_by_ref_key[ref_key] = (
                matched_paths_by_binding,
                matched_paths_by_binding_and_rf,
            )

    if not mirror_targets_by_ref_key:
        return envelope

    updated_findings: list[ValidationFinding] = []
    events: list[HistoryEvent] = []
    changed = False
    for finding in envelope.validation_findings:
        target = finding.field_ref.object_ref if finding.field_ref is not None else finding.object_ref
        target_match = mirror_targets_by_ref_key.get(target.ref_key()) if target is not None else None
        if target_match is None or finding.code == ASSESSMENT_CODE:
            updated_findings.append(finding)
            continue
        matched_paths_by_binding, matched_paths_by_binding_and_rf = target_match
        if finding.code == CURATOR_OVERRIDE_DISAGREEMENT_CODE:
            owner = finding.details.get("validator_binding_id")
            matched = isinstance(owner, str) and owner in matched_paths_by_binding
        elif finding.field_ref is not None:
            metadata = finding.details.get("validation_metadata")
            owner = metadata.get("validator_binding_id") if isinstance(metadata, Mapping) else None
            matched = isinstance(owner, str) and owner in matched_paths_by_binding
            if matched and isinstance(metadata, Mapping):
                target_meta = metadata.get("target")
                if isinstance(target_meta, Mapping):
                    target_ref_keys: set[tuple[str, str]] = set()
                    if isinstance(target_meta.get("object_id"), str):
                        target_ref_keys.add(("object_id", target_meta["object_id"]))
                    if isinstance(target_meta.get("pending_ref_id"), str):
                        target_ref_keys.add(("pending_ref_id", target_meta["pending_ref_id"]))
                    if target_ref_keys and not source_keys.intersection(target_ref_keys):
                        matched = False
            if matched and isinstance(metadata, Mapping):
                result_field = metadata.get("materialized_result_field")
                if isinstance(result_field, str):
                    matched = finding.field_ref.field_path in matched_paths_by_binding_and_rf.get(
                        (owner, result_field), ()
                    )
                else:
                    matched = finding.field_ref.field_path in matched_paths_by_binding[owner]
        else:
            matched = False

        if not matched:
            updated_findings.append(finding)
            continue

        if finding.status is ValidationFindingStatus.OPEN:
            if action == "override" or finding.code == CURATOR_OVERRIDE_DISAGREEMENT_CODE:
                finding = finding.model_copy(update={"status": ValidationFindingStatus.RESOLVED})
                changed = True
                if actor_id is not None:
                    events.append(
                        _history_event_for_resolved_finding(
                            envelope=envelope,
                            finding=finding,
                            actor_id=actor_id,
                        )
                    )
            updated_findings.append(finding)
            continue

        if finding.status is ValidationFindingStatus.RESOLVED and value_now_unresolved:
            if finding.code in _CLEARED_REMOVABLE_FINDING_CODES:
                changed = True
                continue
            if finding.code in _OVERRIDE_REOPENABLE_FINDING_CODES:
                finding = finding.model_copy(update={"status": ValidationFindingStatus.OPEN})
                changed = True
        updated_findings.append(finding)

    if not changed:
        return envelope
    return envelope.model_copy(
        update={
            "validation_findings": updated_findings,
            "history": [*envelope.history, *events],
        }
    )


def _mirror_pass_through(
    envelope: DomainEnvelope,
    domain_object: CuratableObjectEnvelope,
    patch: EnvelopeFieldPatch,
    domain_pack: LoadedDomainPack,
    registry: DomainPackValidationRegistry,
) -> tuple[EnvelopeFieldPatch, dict[str, Any]] | str | None:
    """Redirect an override of a mirroring value to the value it mirrors.

    A declared resolvable value whose identity fields all name one binding
    (``validation_result_binding_id`` + ``validation_result_field``) follows
    that binding's value on the object it references (the validator
    write-back and ``follow_referenced_value`` keep it in step). It is an edit
    surface only: a whole-identity override (``replace_identity``) is mapped
    onto the mirrored value's keys and applied there, then carried back to
    every object that mirrors it. Any other edit of its identity is rejected,
    so the two never drift. Returns the redirected patch and its audit
    ``via``, a rejection message, or None for an ordinary value.
    """

    from src.lib.domain_packs.materialization import _materialized_field_path, stable_object_id

    target = _resolvable_target(
        patch.field_path, declared_resolvable_fields(domain_pack.metadata, domain_object.object_type)
    )
    if target is None:
        return None
    value_path, spec, key = target
    if key is not None and key not in spec.identity_keys:
        return None
    object_definition = next(
        (obj for obj in domain_pack.metadata.object_definitions if obj.object_type == domain_object.object_type),
        None,
    )
    fields = {field.field_path: field for field in (object_definition.fields if object_definition else [])}
    prefix = f"{value_path}." if value_path else ""
    mirrored = {
        identity_key: fields.get(f"{prefix}{identity_key}") for identity_key in spec.identity_keys
    }
    binding_ids = {
        field.metadata.get("validation_result_binding_id") if field is not None else None
        for field in mirrored.values()
    }
    if len(binding_ids) != 1 or None in binding_ids or not all(
        field is not None and field.metadata.get("validation_result_field") for field in mirrored.values()
    ):
        return None
    binding_id = next(iter(binding_ids))
    if patch.operation is not EnvelopeFieldPatchOperation.REPLACE_IDENTITY:
        return (
            f"field_path '{patch.field_path}' follows a value validated on a linked object; "
            "override its identifier and name together (replace_identity)"
        )
    binding = next((item for item in registry.bindings if item.binding_id == binding_id), None)
    objects_by_ref = {ref_key: obj for obj in envelope.extracted_objects for ref_key in obj.ref_keys()}
    sources = [
        objects_by_ref[ref.ref_key()]
        for ref in domain_object.object_refs
        if ref.ref_key() in objects_by_ref
        and binding is not None
        and objects_by_ref[ref.ref_key()].object_type in binding.object_types
    ]
    if binding is None or len(sources) != 1:
        return f"field_path '{patch.field_path}' does not link exactly one value it follows"
    source = sources[0]
    binding = binding.for_payload(source.payload)
    source_definition = next(
        (obj for obj in domain_pack.metadata.object_definitions if obj.object_type == source.object_type), None,
    )
    source_fields = {field.field_path: field for field in (source_definition.fields if source_definition else [])}
    source_paths = {}
    for identity_key, mirror_field in mirrored.items():
        raw_path = binding.expected_result_fields.get(str(mirror_field.metadata["validation_result_field"]))
        source_path = (
            _materialized_field_path(raw_path, declared_fields=source_fields) if isinstance(raw_path, str) else None
        )
        if source_path is None:
            return f"field_path '{patch.field_path}' does not map onto the value it follows"
        source_paths[identity_key] = source_path
    if not isinstance(patch.value, Mapping) or not isinstance(patch.before, Mapping):
        return "a curator override sends the whole identity as value and before"
    unknown = sorted((set(patch.value) | set(patch.before)) - set(source_paths))
    if unknown:
        return (
            f"cannot change {', '.join(unknown)}; only the identifier and name can be changed "
            "in a curator override"
        )

    def mapped(identity: Mapping[str, Any]) -> dict[str, Any]:
        return {source_paths[k].rpartition(".")[2]: v for k, v in identity.items()}

    id_path = source_paths[spec.id_key] if spec.id_key else next(iter(source_paths.values()))
    return (
        EnvelopeFieldPatch(
            envelope_id=patch.envelope_id,
            expected_revision=patch.expected_revision,
            object_id=stable_object_id(source),
            field_path=id_path,
            before=mapped(patch.before),
            value=mapped(patch.value),
            verified_candidate_key=patch.verified_candidate_key,
            verified_binding_id=patch.verified_binding_id,
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            reason=patch.reason,
            patch_id=patch.patch_id,
        ),
        {
            "via_object_id": patch.object_id,
            "via_object_type": domain_object.object_type,
            "via_field_path": patch.field_path,
        },
    )


def _resolvable_target(
    field_path: str, resolvable_fields: Mapping[str, ResolvableSpec],
) -> tuple[str, ResolvableSpec, str | None] | None:
    """(value path, spec, edited key or None for the whole value) when a patch edits a declared resolvable value."""

    tokens = parse_field_path(field_path)
    spec = declared_spec_for(resolvable_fields, tokens)
    if spec is not None:
        return field_path, spec, None
    if tokens and isinstance(tokens[-1], str):
        spec = declared_spec_for(resolvable_fields, tokens[:-1])
        if spec is not None:
            return field_path.rpartition(".")[0] if "." in field_path else "", spec, tokens[-1]
    return None


def _set_by_validation(key: str) -> bool:
    """Keys extraction or validation writes: the contract keys, overruled and proposed identities."""

    return key in CONTRACT_KEYS or key.startswith((OVERRULED_KEY_PREFIX, EXTRACTOR_PROPOSAL_PREFIX))


# Which identity a whole-value curator override may change, by the keys the value declares.
_OVERRIDE_SCOPE_MESSAGE = {
    (True, True): "only the identifier and name can be changed in a curator override",
    (True, False): "only the identifier can be changed in a curator override",
    (False, True): "only the name can be changed in a curator override",
}


def resolvable_identity_field(
    domain_pack: LoadedDomainPack, object_type: str, field_path: str,
) -> tuple[str, str] | None:
    """(value path, identity key) when ``field_path`` is an identity field of a declared resolvable value."""

    target = _resolvable_target(field_path, declared_resolvable_fields(domain_pack.metadata, object_type))
    if target is None:
        return None
    value_path, spec, key = target
    return (value_path, key) if key in spec.identity_keys else None


def curator_override_allowed(
    field_definitions: Mapping[str, DomainPackFieldDefinition], value_path: str, spec: ResolvableSpec,
) -> dict[str, bool]:
    """The review screen's view of the override rules for one declared value.

    ``container_protected``: the value's own field is protected.
    ``overridable``: a curator may override it (not protected, every identity
    field declared editable), as the patch rules require. A saved profile's
    values are always overridable.
    """

    if value_path and is_generic_attribute_path(value_path):
        return {"container_protected": False, "overridable": True}
    container = field_definitions.get(_bare_path(value_path)) if value_path else None
    protected = container is not None and _field_editability(container)[1]["protected"]
    leaves = [field_definitions.get(_bare_path(f"{value_path}.{key}" if value_path else key)) for key in spec.identity_keys]
    editable = all(leaf is not None and _field_editability(leaf)[0] for leaf in leaves)
    return {"container_protected": protected, "overridable": not protected and editable}


def resolvable_identity_keys(domain_pack: LoadedDomainPack, object_type: str, value_path: str) -> tuple[str, ...]:
    """The identity keys of the declared resolvable value at ``value_path`` ("" for the root)."""

    spec = declared_spec_for(
        declared_resolvable_fields(domain_pack.metadata, object_type),
        parse_field_path(value_path) if value_path else (),
    )
    return spec.identity_keys if spec is not None else ()


def _override_target(
    patch: EnvelopeFieldPatch, resolvable_fields: Mapping[str, ResolvableSpec],
) -> tuple[str, ResolvableSpec] | None:
    """(value path, spec) when a patch overrides a declared resolvable value as a whole.

    That is a whole-value replace of the value, or a ``replace_identity``
    patch naming one of its identity fields.
    """

    target = _resolvable_target(patch.field_path, resolvable_fields)
    if target is None:
        return None
    value_path, spec, key = target
    if patch.operation is EnvelopeFieldPatchOperation.REPLACE_IDENTITY:
        return (value_path, spec) if key in spec.identity_keys else None
    return (value_path, spec) if key is None else None


def _override_errors(
    domain_object: CuratableObjectEnvelope,
    patch: EnvelopeFieldPatch,
    value_path: str,
    spec: ResolvableSpec,
    *,
    registry: DomainPackValidationRegistry,
) -> list[str]:
    """A whole-value override needs every identity field editable and changes only the identity."""

    scope = _override_scope_errors(domain_object, patch, value_path, spec, registry=registry)
    if scope:
        return scope
    if not isinstance(patch.value, Mapping) or not patch.value:
        return [f"field_path '{patch.field_path}' is a resolvable value; send its identity keys"]
    if patch.operation is EnvelopeFieldPatchOperation.REPLACE_IDENTITY:
        changed = sorted(str(key) for key in patch.value if key not in spec.identity_keys)
    else:
        current = _payload_value(domain_object.payload, value_path)
        current = current if isinstance(current, Mapping) else {}
        changed = sorted(
            str(item_key) for item_key, item in patch.value.items()
            if item_key not in spec.identity_keys and item != current.get(item_key)
        )
    if changed:
        return [
            f"field_path '{patch.field_path}' cannot change {', '.join(changed)}; "
            f"{_OVERRIDE_SCOPE_MESSAGE[(bool(spec.id_key), bool(spec.label_key))]}"
        ]
    return []


def _override_scope_errors(
    domain_object: CuratableObjectEnvelope,
    patch: EnvelopeFieldPatch,
    value_path: str,
    spec: ResolvableSpec,
    *,
    registry: DomainPackValidationRegistry,
) -> list[str]:
    """Whether a curator may override this value at all, whatever the edit's shape.

    The value's own field needs no editable flag, but a protected one blocks
    it; every identity field must be declared editable; and the value must
    exist (an index past the end of a list is no value).
    """

    container = (
        _field_definition_for(registry, domain_object.object_type, value_path) if value_path else None
    )
    # A binding can open a protected workflow identity exclusively to a
    # server-verified picker. Manual edits and removals keep the usual policy.
    protected_picker = patch.verified_candidate_key is not None and any(
        binding.allow_protected_picker and _bare_path(patch.field_path) in binding.expected_result_fields.values()
        for binding in registry.bindings_for_field(domain_object.object_type, _bare_path(patch.field_path))
    )
    if container is not None and _field_editability(container)[1]["protected"] and not protected_picker:
        return [f"field_path '{value_path}' is protected"]
    closed = []
    for key in spec.identity_keys:
        leaf = f"{value_path}.{key}" if value_path else key
        definition = _field_definition_for(registry, domain_object.object_type, leaf)
        if definition is None or (not protected_picker and not _field_editability(definition)[0]):
            closed.append(leaf)
    if closed:
        return [
            f"field_path '{patch.field_path}' takes no curator override: "
            f"{', '.join(closed)} not declared editable"
        ]
    if value_path and any(isinstance(part, int) for part in parse_field_path(value_path)) and (
        _payload_value(domain_object.payload, value_path) is _MISSING
    ):
        return ["Edit an existing value."]
    return []


def _identity_leaf_target(
    patch: EnvelopeFieldPatch, resolvable_fields: Mapping[str, ResolvableSpec],
) -> tuple[str, ResolvableSpec] | None:
    """(value path, spec) when a plain replace edits one identity field of a declared value."""

    if patch.operation is not EnvelopeFieldPatchOperation.REPLACE:
        return None
    target = _resolvable_target(patch.field_path, resolvable_fields)
    if target is None or target[2] not in target[1].identity_keys:
        return None
    return target[0], target[1]


def _removal_errors(
    domain_object: CuratableObjectEnvelope,
    patch: EnvelopeFieldPatch,
    resolvable_fields: Mapping[str, ResolvableSpec],
    *,
    registry: DomainPackValidationRegistry,
) -> list[str]:
    """A curator removes one element of a list of resolvable values it may override."""

    tokens = parse_field_path(patch.field_path)
    target = _resolvable_target(patch.field_path, resolvable_fields)
    if not isinstance(tokens[-1], int) or target is None or target[2] is not None:
        return [f"field_path '{patch.field_path}' is not an element of a list of resolvable values"]
    if patch.value is not None:
        return [f"field_path '{patch.field_path}': a removal carries no value"]
    if _payload_value(domain_object.payload, patch.field_path) is _MISSING:
        return ["Edit an existing value."]
    return _override_scope_errors(domain_object, patch, patch.field_path, target[1], registry=registry)


def _resolvable_edit_errors(
    patch: EnvelopeFieldPatch,
    resolvable_fields: Mapping[str, ResolvableSpec],
) -> list[str]:
    """Curators edit a resolvable value's identity, never its paper wording or validation state."""

    target = _resolvable_target(patch.field_path, resolvable_fields)
    if target is None:
        return []
    _value_path, _spec, key = target
    if key is not None and _set_by_validation(key):
        return [
            f"field_path '{patch.field_path}' is set by extraction or validation; "
            "edit the value's identity instead"
        ]
    return []


def _current_before(
    payload: Mapping[str, Any], patch: EnvelopeFieldPatch, override: tuple[str, ResolvableSpec] | None,
) -> Any:
    """The current value a patch's ``before`` must match.

    For ``replace_identity`` that is the current value of each identity key
    the patch names; otherwise the value at ``field_path`` (None when absent).
    """

    if patch.operation is EnvelopeFieldPatchOperation.REPLACE_IDENTITY:
        if override is None or not isinstance(patch.value, Mapping):
            return None
        container = _payload_value(payload, override[0]) if override[0] else payload
        container = container if isinstance(container, Mapping) else {}
        return {key: container.get(key) for key in patch.value}
    before_value = _payload_value(payload, patch.field_path)
    return None if before_value is _MISSING else before_value


def _apply_resolvable_edit(
    payload: dict[str, Any],
    patch: EnvelopeFieldPatch,
    *,
    domain_pack: LoadedDomainPack,
    object_type: str,
    actor_id: str,
    actor_display_name: str,
    registry: DomainPackValidationRegistry,
) -> tuple[bool, dict[str, Any] | None]:
    """Apply a curator's edit of a declared resolvable value's identity as a validation override.

    Returns (handled, override audit record). Not handled means an ordinary
    field edit the caller sets; handled without a record means a whole-value
    edit that changed nothing. Declared mirror copies follow an override. An
    identity field declared as a number takes the curator's entry as that
    number (``typed_identity_input``).
    """

    resolvable_fields = declared_resolvable_fields(domain_pack.metadata, object_type)
    target = _resolvable_target(patch.field_path, resolvable_fields)
    if target is None:
        return False, None
    value_path, spec, key = target
    whole = patch.operation is EnvelopeFieldPatchOperation.REPLACE_IDENTITY or key is None
    if not whole and key not in spec.identity_keys:
        return False, None
    container = _payload_value(payload, value_path) if value_path else payload
    if not isinstance(container, dict):
        # A value stored before the contract as plain text keeps that text as its paper wording.
        text = str(container).strip() if isinstance(container, (str, int, float)) else ""
        set_payload_value(payload, value_path, {spec.mention_key: text} if text else {})
        container = _payload_value(payload, value_path)
    def typed(identity_key: str, value: Any) -> Any:
        definition = _field_definition_for(
            registry, object_type, f"{value_path}.{identity_key}" if value_path else identity_key,
        )
        if definition is None:
            return copy.deepcopy(value)
        return typed_identity_input(
            copy.deepcopy(value),
            value_type=definition.field_type.value,
            label=definition.display_name or identity_key,
        )

    if not whole:
        edits = {key: typed(key, patch.value)}
    else:
        # Other keys cannot change (_override_errors); only the identity is applied.
        new_value = dict(patch.value)
        edits = {
            identity_key: typed(identity_key, new_value[identity_key])
            for identity_key in spec.identity_keys
            if identity_key in new_value
        }
        if patch.verified_candidate_key is None and has_resolution_state(container) and all(
            item == container.get(identity_key) for identity_key, item in edits.items()
        ):
            # Nothing changes. A value stored before the contract is different: entering
            # its stored identity is the curator vouching for it, an override.
            return True, None
    audit = apply_curator_identity(
        container,
        edits,
        identity_keys=spec.identity_keys,
        id_key=spec.id_key,
        label_key=spec.label_key,
        actor_id=actor_id,
        actor_display_name=actor_display_name,
        at=datetime.now(timezone.utc).isoformat(),
    )
    if patch.verified_candidate_key is not None:
        provenance = {"verified_on_server": True, "selected_from": patch.verified_candidate_key}
        container[CURATOR_OVERRIDE_KEY].update(provenance)
        audit.update(provenance)
    _follow_declared_mirrors(payload, value_path, container, domain_pack, object_type, resolvable_fields)
    return True, {**audit, "value_path": value_path}


def _follow_declared_mirrors(
    payload: dict[str, Any],
    value_path: str,
    container: Mapping[str, Any],
    domain_pack: LoadedDomainPack,
    object_type: str,
    resolvable_fields: Mapping[str, ResolvableSpec],
) -> None:
    """Declared mirror copies (``materializes_to_field_paths``) take the curator's identity.

    A mirror that is itself a declared resolvable value also takes the
    state; a plain mirror (e.g. a name kept beside its term) takes the value.
    A list element's mirrors are matched through its bare declared path.
    """

    object_definition = next(
        (obj for obj in domain_pack.metadata.object_definitions if obj.object_type == object_type), None,
    )
    if object_definition is None:
        return
    bare_value_path = _bare_path(value_path)
    prefix = f"{bare_value_path}." if bare_value_path else ""
    mirror_values: set[str] = set()
    for field_definition in object_definition.fields:
        key = field_definition.field_path[len(prefix):] if field_definition.field_path.startswith(prefix) else ""
        if not key or "." in key or key not in container:
            continue
        for mirror in field_definition.metadata.get("materializes_to_field_paths") or []:
            mirror_path = _concrete_mirror_path(str(mirror).strip(), value_path)
            mirror_value_path = mirror_path.rpartition(".")[0]
            if mirror_value_path and declared_spec_for(
                resolvable_fields, parse_field_path(mirror_value_path)
            ) is not None:
                set_payload_value(payload, mirror_path, copy.deepcopy(container[key]))
                mirror_values.add(mirror_value_path)
            elif not mirror_value_path or isinstance(_payload_value(payload, mirror_value_path), dict):
                set_payload_value(payload, mirror_path, copy.deepcopy(container[key]))
    for mirror_value_path in mirror_values:
        mirror = _payload_value(payload, mirror_value_path)
        for contract_key in (RESOLUTION_STATE_KEY, LOOKUP_OUTCOME_KEY, CURATOR_OVERRIDE_KEY):
            if contract_key in container:
                mirror[contract_key] = copy.deepcopy(container[contract_key])
            else:
                mirror.pop(contract_key, None)


def _bare_path(field_path: str) -> str:
    """A concrete path with its list indexes dropped (``terms[1].curie`` -> ``terms.curie``)."""

    return ".".join(str(part) for part in parse_field_path(field_path) if isinstance(part, str)) if field_path else ""


def _concrete_mirror_path(mirror_path: str, value_path: str) -> str:
    """A declared mirror path with the list indexes of ``value_path`` where their lists recur."""

    indexes: dict[str, int] = {}
    bare: list[str] = []
    for part in parse_field_path(value_path) if value_path else ():
        if isinstance(part, int):
            indexes[".".join(bare)] = part
        else:
            bare.append(part)
    tokens = parse_field_path(mirror_path)
    concrete: list[str | int] = []
    bare = []
    for position, part in enumerate(tokens):
        concrete.append(part)
        if isinstance(part, int):
            continue
        bare.append(part)
        index = indexes.get(".".join(bare))
        following = tokens[position + 1] if position + 1 < len(tokens) else None
        if index is not None and not isinstance(following, int):
            concrete.append(index)
    return _format_path(concrete)


def _format_path(parts: Sequence[str | int]) -> str:
    text = ""
    for part in parts:
        text = f"{text}[{part}]" if isinstance(part, int) else (f"{text}.{part}" if text else part)
    return text


def _remove_list_element(
    payload: dict[str, Any], field_path: str, *, actor_id: str, actor_display_name: str,
) -> dict[str, Any]:
    """Remove one list element (validated by ``_removal_errors``); returns its audit record."""

    tokens = parse_field_path(field_path)
    list_path = _format_path(tokens[:-1])
    items = _payload_value(payload, list_path)
    removed = items.pop(tokens[-1])
    return {
        "action": "removed",
        "actor_id": actor_id,
        "actor_display_name": actor_display_name,
        "at": datetime.now(timezone.utc).isoformat(),
        "previous": copy.deepcopy(removed),
        "identity": None,
        "value_path": field_path,
    }


def settle_value_findings(
    envelope: DomainEnvelope,
    domain_object: CuratableObjectEnvelope,
    *,
    value_path: str,
    action: str,
    registry: DomainPackValidationRegistry,
    actor_id: str | None,
    picker_binding_id: str | None,
) -> DomainEnvelope:
    """Open findings follow a curator's decision on one value.

    An override resolves the value's open findings (validator results on it
    no longer block) and the binding-level validator findings whose every
    present written value is now overridden. Changing, clearing or restoring
    an override resolves an earlier disagreement warning on the value. A
    removed list element's findings are resolved and later elements'
    findings follow their new index. Replaying a verified picker decision
    settles only its identity and binding, without recording another edit.
    """

    from src.lib.domain_packs.materialization import (
        CURATOR_OVERRIDE_DISAGREEMENT_CODE,
        _materialized_field_path,
        expected_writes_settled_by_overrides,
    )
    from src.lib.domain_packs.validation_findings import _history_event_for_resolved_finding
    from src.lib.validation_history.assessments import FINDING_CODE as ASSESSMENT_CODE

    ref_keys = set(domain_object.ref_keys())
    resolvable_fields = declared_resolvable_fields(registry.domain_pack.metadata, domain_object.object_type)
    spec = declared_spec_for(resolvable_fields, parse_field_path(value_path) if value_path else ())
    identity_paths = (
        {f"{value_path}.{key}" if value_path else key for key in spec.identity_keys}
        if spec
        else set()
    )
    root_keys = set(CONTRACT_KEYS) | set(spec.identity_keys if spec is not None else ())
    object_definition = registry.object_definitions_by_type.get(domain_object.object_type)
    declared_fields = (
        {field.field_path: field for field in object_definition.fields}
        if object_definition is not None
        else {}
    )
    current_container = _payload_value(domain_object.payload, value_path) if value_path else domain_object.payload
    value_now_unresolved = action in {"cleared", "withdrawn"} and (
        not isinstance(current_container, Mapping)
        or current_container.get(RESOLUTION_STATE_KEY) != RESOLVED
    )

    def on_value(finding: ValidationFinding) -> bool:
        if finding.field_ref is None:
            return value_path == "" and finding.code == CURATOR_OVERRIDE_DISAGREEMENT_CODE
        field_path = finding.field_ref.field_path
        if value_path:
            return field_path == value_path or field_path.startswith((f"{value_path}.", f"{value_path}["))
        return str(parse_field_path(field_path)[0]) in root_keys

    def binding_targets_value(finding: ValidationFinding) -> bool:
        metadata = finding.details.get("validation_metadata")
        if isinstance(metadata, Mapping) and metadata.get("generated_from_expected_result_field"):
            return False
        request = finding.details.get("validation_request")
        expected = request.get("expected_result_fields") if isinstance(request, Mapping) else None
        if not isinstance(expected, Mapping) or not declared_fields:
            return False
        return any(
            (materialized := _materialized_field_path(raw_path, declared_fields=declared_fields)) is not None
            and _path_within_value(materialized, value_path=value_path, root_keys=root_keys)
            for raw_path in expected.values()
            if isinstance(raw_path, str) and raw_path.strip()
        )

    def settled_binding(finding: ValidationFinding) -> bool:
        request = finding.details.get("validation_request")
        expected = request.get("expected_result_fields") if isinstance(request, Mapping) else None
        if not isinstance(expected, Mapping):
            return False
        # Object-level findings must cover this concrete picker occurrence.
        if picker_binding_id is not None and not any(
            path in identity_paths for path in expected.values() if isinstance(path, str)
        ):
            return False
        result = finding.details.get("validation_result")
        statuses = result.get("field_resolution_statuses", {}) if isinstance(result, Mapping) else {}
        return (
            isinstance(statuses, Mapping)
            # A truncated record of composite decisions cannot settle the binding.
            and "__truncated_keys__" not in statuses
            and object_definition is not None
            and expected_writes_settled_by_overrides(
                domain_object.payload, expected,
                field_resolution_statuses=statuses,
                object_definition=object_definition, resolvable_fields=resolvable_fields,
            )
        )

    routed_route_paths: set[str] = set()
    picker_target_paths: set[str] = set()
    if picker_binding_id is not None:
        for binding in registry.bindings:
            if (
                binding.binding_id == picker_binding_id
                and domain_object.object_type in binding.object_types
            ):
                if binding.routes is not None and binding.route_by_path:
                    concrete_route_path = _concrete_mirror_path(binding.route_by_path, value_path)
                    current_route = _payload_value(domain_object.payload, concrete_route_path)
                    if isinstance(current_route, str) and current_route in binding.routes:
                        routed_route_paths.add(concrete_route_path)
                if binding.field_paths:
                    resolved_binding = binding.for_payload(domain_object.payload)
                    expected_dests = {
                        _concrete_mirror_path(dest, value_path)
                        for dest in resolved_binding.expected_result_fields.values()
                        if isinstance(dest, str)
                    }
                    if expected_dests and expected_dests.issubset(identity_paths):
                        for target_field in binding.field_paths:
                            picker_target_paths.add(_concrete_mirror_path(target_field, value_path))

    def picker_covers(finding: ValidationFinding, binding_id: str) -> bool:
        # A separate binding may check the same leaf. Review assessments
        # have their own acknowledgement rules at edit and replay time.
        metadata = finding.details.get("validation_metadata")
        owner = metadata.get("validator_binding_id") if isinstance(metadata, Mapping) else None
        if finding.code == ASSESSMENT_CODE or owner not in (None, binding_id):
            return False
        if finding.field_ref is not None:
            path = finding.field_ref.field_path
            return (
                path == value_path
                or path in identity_paths
                or path in routed_route_paths
                or (owner == binding_id and path in picker_target_paths)
            )
        return owner == binding_id and settled_binding(finding)

    findings: list[ValidationFinding] = []
    events: list[HistoryEvent] = []
    for finding in envelope.validation_findings:
        target = finding.field_ref.object_ref if finding.field_ref is not None else finding.object_ref
        if target is None or target.ref_key() not in ref_keys:
            findings.append(finding)
            continue
        on = on_value(finding)
        if action == "removed" and finding.field_ref is not None:
            # Every finding of the list, open or not, keeps a path that still exists: the
            # removed element's point at its list, later elements' follow their new index.
            finding = _removed_element_finding(finding, value_path) if on else _shifted_after_removal(
                finding, value_path,
            )
        if finding.status is not ValidationFindingStatus.OPEN:
            if (
                finding.status is ValidationFindingStatus.RESOLVED
                and value_now_unresolved
                and finding.code != ASSESSMENT_CODE
                and (on or binding_targets_value(finding))
            ):
                if finding.code in _CLEARED_REMOVABLE_FINDING_CODES:
                    continue
                if finding.code in _OVERRIDE_REOPENABLE_FINDING_CODES:
                    finding = finding.model_copy(update={"status": ValidationFindingStatus.OPEN})
            findings.append(finding)
            continue
        if action == "removed":
            resolve = on
        elif picker_binding_id is not None:
            resolve = picker_covers(finding, picker_binding_id)
        elif action == "override":
            resolve = on or settled_binding(finding)
        else:
            resolve = on and finding.code == CURATOR_OVERRIDE_DISAGREEMENT_CODE
        if resolve:
            finding = finding.model_copy(update={"status": ValidationFindingStatus.RESOLVED})
            if actor_id is not None:
                events.append(_history_event_for_resolved_finding(envelope=envelope, finding=finding, actor_id=actor_id))
        findings.append(finding)
    return envelope.model_copy(update={"validation_findings": findings, "history": [*envelope.history, *events]})


DEPENDENT_SCOPE_CHANGED_CODE = "domain_envelope.dependent_scope_changed"


def flag_dependent_scope_changes(
    envelope: DomainEnvelope,
    updated_object: CuratableObjectEnvelope,
    *,
    prior_payload: Mapping[str, Any],
    registry: DomainPackValidationRegistry,
    changed_paths: set[str],
) -> DomainEnvelope:
    """Require renewed verification when a companion edit changes a dependent binding's literal scope.

    Preserves the historical validated value untouched in the payload while emitting
    an open blocking finding owned by the dependent binding so submission blocks
    until the curator picks an option in the new scope or revalidates.
    """
    from src.lib.domain_packs.input_selectors import binding_literal_inputs

    if not changed_paths:
        return envelope
    changed_bare = {_bare_path(path) for path in changed_paths}
    dependent_binding_ids = {
        binding.binding_id
        for binding in registry.bindings
        if binding.state is ValidationBindingState.ACTIVE
        and updated_object.object_type in binding.object_types
        and any(
            selector.source == "payload_keyed_literal"
            and selector.path
            and _bare_path(selector.path) in changed_bare
            for selector in binding.input_fields.values()
        )
    }
    if not dependent_binding_ids:
        return envelope

    specs = declared_resolvable_fields(registry.domain_pack.metadata, updated_object.object_type)
    before_obj = updated_object.model_copy(update={"payload": copy.deepcopy(dict(prior_payload))})
    before_row = envelope.model_copy(update={"extracted_objects": [before_obj]})
    after_row = envelope.model_copy(update={"extracted_objects": [updated_object]})
    before_matches = {
        (m.binding.binding_id, m.field_path): m
        for m in registry.match_bindings(before_row, states=[ValidationBindingState.ACTIVE])
        if m.binding.binding_id in dependent_binding_ids and m.object_envelope is before_obj and m.field_path
    }
    after_matches = [
        m
        for m in registry.match_bindings(after_row, states=[ValidationBindingState.ACTIVE])
        if m.binding.binding_id in dependent_binding_ids and m.object_envelope is updated_object and m.field_path
    ]
    ref_keys = set(updated_object.ref_keys())
    findings = list(envelope.validation_findings)
    seen_targets: set[tuple[str, str]] = set()
    changed = False

    for after_match in after_matches:
        before_match = before_matches.get((after_match.binding.binding_id, after_match.field_path))
        before_scope = binding_literal_inputs(before_match) if before_match is not None else None
        after_scope = binding_literal_inputs(after_match)
        if before_scope == after_scope:
            continue
        target = _resolvable_target(after_match.field_path, specs)
        if target is None:
            continue
        dep_path, _, _ = target
        dedup = (after_match.binding.binding_id, dep_path)
        if dedup in seen_targets:
            continue
        seen_targets.add(dedup)

        # Maintain at most one active dependent-scope blocker per (object, binding, dep_path):
        # preserve its original verified previous_scope across intermediate route hops, and
        # resolve it cleanly if the original scope is restored.
        existing_idx: int | None = None
        for idx, existing in enumerate(findings):
            if (
                existing.status is ValidationFindingStatus.OPEN
                and existing.code == DEPENDENT_SCOPE_CHANGED_CODE
                and existing.field_ref is not None
                and existing.field_ref.object_ref.ref_key() in ref_keys
                and existing.field_ref.field_path == dep_path
                and (existing.details.get("validation_metadata") or {}).get("validator_binding_id")
                == after_match.binding.binding_id
            ):
                existing_idx = idx
                break
        if existing_idx is not None:
            existing = findings[existing_idx]
            if existing.details.get("previous_scope") == after_scope:
                findings[existing_idx] = existing.model_copy(
                    update={"status": ValidationFindingStatus.RESOLVED}
                )
            else:
                updated_details = {
                    **existing.details,
                    "validation_metadata": after_match.binding.identity_details(),
                    "changed_paths": sorted(changed_paths),
                    "current_scope": after_scope,
                }
                findings[existing_idx] = existing.model_copy(
                    update={
                        "message": (
                            f"{dep_path} must be re-verified after {', '.join(sorted(changed_paths))} changed."
                        ),
                        "details": updated_details,
                    }
                )
            changed = True
            continue

        dep_val = _payload_value(updated_object.payload, dep_path) if dep_path else updated_object.payload
        if not isinstance(dep_val, Mapping) or dep_val.get(RESOLUTION_STATE_KEY) != RESOLVED:
            continue

        # Do not add a duplicate dependent-scope blocker when this binding already has
        # an open blocking validation finding on the same object (for example, during
        # history replay when an out-of-scope verified pick no longer settles the base
        # unresolved findings).
        already_blocked = any(
            existing.status is ValidationFindingStatus.OPEN
            and existing.severity is ValidationFindingSeverity.BLOCKER
            and existing.code != DEPENDENT_SCOPE_CHANGED_CODE
            and existing.field_ref is not None
            and existing.field_ref.object_ref.ref_key() in ref_keys
            and (existing.details.get("validation_metadata") or {}).get("validator_binding_id")
            == after_match.binding.binding_id
            for existing in findings
        )
        if already_blocked:
            continue

        # If the dependent value is already a curator override verified against the new scope
        # (e.g. during history rebuild after the curator replaced the dependent relation), no
        # stale-scope blocker is needed.
        if is_curator_override(dep_val):
            from src.lib.curation_workspace.cv_lookup_service import picker_targets
            from src.lib.curation_workspace.typeahead_service import typeahead_targets

            already_verified_for_new_scope = any(
                picker.value_path == dep_path and picker.verified(dep_val)
                for picker in (
                    *picker_targets(registry, after_row, updated_object),
                    *typeahead_targets(registry, after_row, updated_object),
                )
            )
            if already_verified_for_new_scope:
                continue

        deterministic_id = (
            f"dependent-scope:{updated_object.object_id or updated_object.pending_ref_id}:"
            f"{after_match.binding.binding_id}:{dep_path}"
        )
        new_finding = ValidationFinding(
            finding_id=deterministic_id,
            code=DEPENDENT_SCOPE_CHANGED_CODE,
            severity=ValidationFindingSeverity.BLOCKER,
            status=ValidationFindingStatus.OPEN,
            field_ref=FieldRef(object_ref=updated_object.to_object_ref(), field_path=dep_path),
            message=(
                f"{dep_path} must be re-verified after {', '.join(sorted(changed_paths))} changed."
            ),
            details={
                "validation_metadata": after_match.binding.identity_details(),
                "changed_paths": sorted(changed_paths),
                "previous_scope": before_scope,
                "current_scope": after_scope,
            },
        )
        replaced_idx = next(
            (i for i, existing in enumerate(findings) if existing.finding_id == deterministic_id),
            None,
        )
        if replaced_idx is not None:
            findings[replaced_idx] = new_finding
        else:
            findings.append(new_finding)
        changed = True

    return envelope.model_copy(update={"validation_findings": findings}) if changed else envelope


def _removed_element_finding(finding: ValidationFinding, removed_path: str) -> ValidationFinding:
    """A finding on a removed element points at its list; its own path stays in the details."""

    assert finding.field_ref is not None
    return finding.model_copy(update={
        "field_ref": finding.field_ref.model_copy(
            update={"field_path": _format_path(parse_field_path(removed_path)[:-1])}
        ),
        "details": {**finding.details, "removed_value_path": finding.field_ref.field_path},
    })


def _shifted_after_removal(finding: ValidationFinding, removed_path: str) -> ValidationFinding:
    """A finding on a later element of the list follows that element to its new index."""

    removed = parse_field_path(removed_path)
    list_parts, removed_index = removed[:-1], removed[-1]
    assert finding.field_ref is not None
    parts = list(parse_field_path(finding.field_ref.field_path))
    if (
        len(parts) <= len(list_parts)
        or tuple(parts[: len(list_parts)]) != tuple(list_parts)
        or not isinstance(parts[len(list_parts)], int)
        or parts[len(list_parts)] <= removed_index
    ):
        return finding
    parts[len(list_parts)] -= 1
    return finding.model_copy(update={
        "field_ref": finding.field_ref.model_copy(update={"field_path": _format_path(parts)}),
    })


def _rejected_without_history(
    *,
    envelope: DomainEnvelope,
    status: EnvelopeFieldPatchStatus,
    errors: tuple[str, ...],
    before: Any,
    after: Any,
) -> EnvelopeFieldPatchResult:
    return EnvelopeFieldPatchResult(
        envelope=envelope,
        status=status,
        errors=errors,
        before=before,
        after=after,
        object_type=None,
        history_event_ids=(),
    )


def _with_rejection_history(
    *,
    envelope: DomainEnvelope,
    patch: EnvelopeFieldPatch,
    errors: tuple[str, ...],
    current_revision: int,
    actor_id: str,
    object_ref: ObjectRef | None,
    before: Any,
    object_type: str | None,
) -> DomainEnvelope:
    event = _curator_event(
        envelope=envelope,
        event_type=HistoryEventKind.CURATOR_FIELD_PATCH_REJECTED,
        actor_id=actor_id,
        message="Curator field patch rejected.",
        object_ref=object_ref,
        details={
            "patch_id": patch.patch_id,
            "status": EnvelopeFieldPatchStatus.REJECTED.value,
            "operation": patch.operation.value,
            "expected_revision": patch.expected_revision,
            "current_revision": current_revision,
            "object_id": patch.object_id,
            "object_type": object_type,
            "field_path": patch.field_path,
            "before": before,
            "after": patch.value,
            "reason": patch.reason,
            "errors": list(errors),
        },
    )
    return _validated_envelope(
        envelope.model_copy(update={"history": [*envelope.history, event]})
    )


def _field_definition_for(
    registry: DomainPackValidationRegistry,
    object_type: str,
    field_path: str,
) -> DomainPackFieldDefinition | None:
    object_definition = registry.object_definitions_by_type.get(object_type)
    if object_definition is None:
        return None
    by_path = {field.field_path: field for field in object_definition.fields}
    if field_path in by_path:
        return by_path[field_path]
    # One element of a multivalued list (e.g. ``codes[1].curie``) takes the declaration of
    # its bare path, but only when every indexed segment is a declared multivalued field.
    bare: list[str] = []
    for part in parse_field_path(field_path):
        if isinstance(part, int):
            prefix = by_path.get(".".join(bare))
            if prefix is None or not prefix.multivalued:
                return None
            continue
        bare.append(part)
    return by_path.get(".".join(bare))


def _field_editability(
    field_definition: DomainPackFieldDefinition,
) -> tuple[bool, dict[str, Any]]:
    metadata = field_definition.metadata
    protected = (
        _metadata_bool(metadata, "protected")
        or _nested_metadata_bool(metadata, "edit", "protected")
    )
    declared_editable = (
        _metadata_bool(metadata, "editable")
        or _nested_metadata_bool(metadata, "edit", "editable")
    )
    return (
        declared_editable and not protected,
        {
            "field_path": field_definition.field_path,
            "editable": declared_editable and not protected,
            "declared_editable": declared_editable,
            "protected": protected,
            "definition_state": field_definition.definition_state.value,
        },
    )


def _metadata_bool(metadata: Mapping[str, Any], key: str) -> bool:
    return metadata.get(key) is True


def _nested_metadata_bool(
    metadata: Mapping[str, Any], outer_key: str, inner_key: str
) -> bool:
    nested = metadata.get(outer_key)
    return isinstance(nested, Mapping) and nested.get(inner_key) is True


def _object_index_for_stable_id(
    envelope: DomainEnvelope,
    object_id: str,
) -> tuple[int | None, CuratableObjectEnvelope | None]:
    for index, domain_object in enumerate(envelope.extracted_objects):
        if object_id in {
            value
            for value in (domain_object.object_id, domain_object.pending_ref_id)
            if value is not None
        }:
            return index, domain_object
    return None, None


def _payload_value(payload: Mapping[str, Any], field_path: str) -> Any:
    current: Any = payload
    for part in parse_field_path(field_path):
        if isinstance(part, str):
            if not isinstance(current, Mapping) or part not in current:
                return _MISSING
            current = current[part]
            continue
        if (
            not isinstance(current, list)
            or isinstance(current, (str, bytes, bytearray))
            or part >= len(current)
        ):
            return _MISSING
        current = current[part]
    return current


def set_payload_value(payload: dict[str, Any], field_path: str, value: Any) -> None:
    """Set a canonical object/index path without coercion or sparse arrays."""
    _ensure_json_compatible(value, field_name="value")
    parts = parse_field_path(field_path)
    current: Any = payload
    for index, part in enumerate(parts[:-1]):
        next_part = parts[index + 1]
        if isinstance(part, str):
            if not isinstance(current, dict):
                raise ValueError(f"Cannot set '{field_path}' through non-object parent")
            if part not in current or current[part] is None:
                current[part] = [] if isinstance(next_part, int) else {}
            current = current[part]
            continue
        if not isinstance(current, list) or isinstance(
            current, (str, bytes, bytearray)
        ):
            raise ValueError(f"Cannot set '{field_path}' through non-array parent")
        if part == len(current):
            current.append([] if isinstance(next_part, int) else {})
        if part >= len(current):
            raise ValueError(
                f"Cannot set '{field_path}' because a list index is missing"
            )
        if current[part] is None:
            current[part] = [] if isinstance(next_part, int) else {}
        current = current[part]

    final_part = parts[-1]
    if isinstance(final_part, str):
        if not isinstance(current, dict):
            raise ValueError(f"Cannot set '{field_path}' on non-object parent")
        current[final_part] = value
        return

    if not isinstance(current, list) or isinstance(current, (str, bytes, bytearray)):
        raise ValueError(f"Cannot set '{field_path}' on non-array parent")
    if final_part == len(current):
        current.append(value)
        return
    if final_part >= len(current):
        raise ValueError(f"Cannot set '{field_path}' because a list index is missing")
    current[final_part] = value


def _curator_event(
    *,
    envelope: DomainEnvelope,
    event_type: HistoryEventKind,
    actor_id: str,
    message: str,
    details: Mapping[str, Any],
    object_ref: ObjectRef | None = None,
    field_ref: FieldRef | None = None,
) -> HistoryEvent:
    event_details = _jsonable(details)
    seed = {
        "envelope_id": envelope.envelope_id,
        "event_type": event_type.value,
        "actor_id": actor_id,
        "message": message,
        "details": event_details,
        "object_ref": object_ref.model_dump(mode="json") if object_ref else None,
        "field_ref": field_ref.model_dump(mode="json") if field_ref else None,
    }
    digest = sha256(json.dumps(seed, sort_keys=True).encode("utf-8")).hexdigest()
    return HistoryEvent(
        event_type=event_type,
        event_id=f"curator-field-patch:{digest}",
        timestamp=datetime.now(timezone.utc),
        actor_type=HistoryActorType.HUMAN,
        actor_id=actor_id,
        message=message,
        object_ref=object_ref,
        field_ref=field_ref,
        details=event_details,
    )


def _ensure_json_compatible(value: Any, *, field_name: str) -> None:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{field_name} must contain only JSON-compatible values"
        ) from exc


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _validated_envelope(envelope: DomainEnvelope) -> DomainEnvelope:
    return DomainEnvelope.model_validate(envelope.model_dump(mode="json"))


__all__ = [
    "EnvelopeFieldPatch",
    "EnvelopeFieldPatchOperation",
    "EnvelopeFieldPatchResult",
    "EnvelopeFieldPatchStatus",
    "apply_curator_field_patch",
]


def _apply_selected_withdrawal(payload, patch, domain_pack, object_type, *, profile, actor_id, actor_display_name):
    """Withdraw precedence while retaining the selected answer's full resolution state."""
    from src.lib.domain_packs.resolvable_values import VALIDATOR_EXPLANATION_KEY, VALIDATOR_CURATOR_MESSAGE_KEY
    if patch.selected_state is None:
        raise ValueError("Withdrawal requires server-resolved selected state")
    if profile is not None:
        from src.lib.agent_studio.profile_conformance import declared_value_path
        value_path = patch.field_path
        keys = profile.resolvable_objects()[declared_value_path(value_path)]
    else:
        value_path, spec, _ = _resolvable_target(patch.field_path, declared_resolvable_fields(domain_pack.metadata, object_type))
        keys = spec.identity_keys
    container = _payload_value(payload, value_path) if value_path else payload
    before = copy.deepcopy(container)
    allowed = {*keys, RESOLUTION_STATE_KEY, LOOKUP_OUTCOME_KEY, VALIDATOR_EXPLANATION_KEY, VALIDATOR_CURATOR_MESSAGE_KEY}
    for key in list(container):
        if key in allowed or key == CURATOR_OVERRIDE_KEY or key.startswith(OVERRULED_KEY_PREFIX):
            container.pop(key)
    container.update({key: copy.deepcopy(value) for key, value in patch.selected_state.items() if key in allowed})
    container.setdefault(RESOLUTION_STATE_KEY, "unresolved")
    container.setdefault(LOOKUP_OUTCOME_KEY, "not_validated")
    if profile is not None:
        profile.require_attributes(payload["attributes"])
    else:
        _follow_declared_mirrors(payload, value_path, container, domain_pack, object_type,
                                 declared_resolvable_fields(domain_pack.metadata, object_type))
    return {"action": "withdrawn", "value_path": value_path, "previous": before,
            "identity": {key: container.get(key) for key in keys}, "actor_id": actor_id,
            "actor_display_name": actor_display_name, "at": datetime.now(timezone.utc).isoformat()}
