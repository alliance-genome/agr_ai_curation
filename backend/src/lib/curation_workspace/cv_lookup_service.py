"""Resolve review picker options from the same binding and row used by validation."""

from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from time import monotonic
from typing import Any, Iterator, Mapping
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.orm import Session

from src.lib.curation_workspace.adapter_registry import (
    CVProvider, CVScopeLabelResolver, load_curation_adapter_registry, resolve_curation_domain_pack_by_id,
)
from src.lib.curation_workspace.lookup_read import load_lookup_target
from src.lib.domain_envelopes.patches import _bare_path, _resolvable_target, curator_override_allowed
from src.lib.domain_packs.input_selectors import _value_at_path, binding_literal_inputs
from src.lib.domain_packs.resolvable_values import (
    RESOLVED, ResolvableSpec, declared_resolvable_fields, effective_resolution,
    is_curator_override, value_covered_by_validator,
)
from src.lib.domain_packs.validation_registry import (
    DomainPackValidationRegistry, ValidationBindingState, ValidatorBindingMatch,
)
from src.lib.openai_agents.config import get_workspace_cv_cache_ttl_seconds, get_workspace_cv_query_timeout_seconds
from src.schemas.curation_workspace import (
    CurationCVOption,
    CurationCVOptionPresentation,
    CurationCVOptionsResponse,
)
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope


@dataclass(frozen=True)
class PickerTarget:
    match: ValidatorBindingMatch
    provider: CVProvider
    value_path: str
    spec: ResolvableSpec
    outputs: dict[str, str]
    option_presentation: CurationCVOptionPresentation | None = None
    scope_label_resolver: CVScopeLabelResolver | None = None

    def candidate_key(self, scope: Mapping[str, Any], identity: Mapping[str, Any]) -> str:
        # Include the derived scope even when two subsets share a term.
        data = [self.match.envelope.domain_pack_id, self.match.binding.binding_id, scope, identity]
        return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def verified(self, value: Mapping[str, Any]) -> bool:
        if not is_curator_override(value):
            return False
        override = value.get("curator_override")
        if not isinstance(override, Mapping) or override.get("verified_on_server") is not True:
            return False
        scope = binding_literal_inputs(self.match)
        identity = {key: value.get(key) for key in self.spec.identity_keys}
        return scope is not None and override.get("selected_from") == self.candidate_key(scope, identity)


def picker_targets(
    registry: DomainPackValidationRegistry, envelope: DomainEnvelope, obj: CuratableObjectEnvelope,
) -> Iterator[PickerTarget]:
    """Match concrete list elements and translate provider outputs through expected_result_fields."""
    specs = declared_resolvable_fields(registry.domain_pack.metadata, obj.object_type)
    if not specs:
        return
    fields = {field.field_path: field for field in registry.object_definitions_by_type[obj.object_type].fields}
    # Only this row supplies inputs. Avoid repeating the entire envelope fan-out per object.
    row = envelope.model_copy(update={"extracted_objects": [obj]})
    seen: set[tuple[str, str]] = set()
    for match in registry.match_bindings(row, states=[ValidationBindingState.ACTIVE]):
        if match.object_envelope is not obj or not match.field_path:
            continue
        agent = match.binding.validator_agent
        if agent is None:
            continue
        adapters = load_curation_adapter_registry()
        provider = adapters.get_cv_provider(agent.package_id, agent.agent_id)
        if provider is None:
            continue
        option_presentation = adapters.get_cv_provider_option_presentation(agent.package_id, agent.agent_id)
        scope_label_resolver = adapters.get_cv_provider_scope_label_resolver(agent.package_id, agent.agent_id)
        target = _resolvable_target(match.field_path, specs)
        if target is None:
            continue
        path, spec, _ = target
        if not path:
            continue  # Catalogue fields are embedded identities, not entire records.
        dedup_key = (match.binding.binding_id, path)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        if not (
            match.binding.allow_protected_picker
            or curator_override_allowed(fields, path, spec)["overridable"]
        ):
            continue
        outputs = {
            dest.rpartition(".")[2]: name
            for name, dest in match.binding.expected_result_fields.items()
            if isinstance(dest, str) and match.resolve_input_path(dest).rpartition(".")[0] == path
        }
        if set(outputs) != set(spec.identity_keys):
            raise ValueError(f"Incomplete picker binding {match.binding.binding_id}")
        yield PickerTarget(match, provider, path, spec, outputs, option_presentation, scope_label_resolver)


def require_picker(
    registry: DomainPackValidationRegistry, envelope: DomainEnvelope,
    obj: CuratableObjectEnvelope, field_path: str,
) -> PickerTarget:
    matches = [
        target for target in picker_targets(registry, envelope, obj)
        if field_path == target.value_path or field_path in {
            f"{target.value_path}.{key}" for key in target.spec.identity_keys
        }
    ]
    if len(matches) != 1:
        raise HTTPException(422, "Field does not have a unique vocabulary picker in this row")
    return matches[0]


def reject_manual_picker_edit(
    registry: DomainPackValidationRegistry,
    object_type: str,
    path: str,
    *,
    envelope: DomainEnvelope | None = None,
    obj: CuratableObjectEnvelope | None = None,
) -> None:
    """Cover leaf, tuple and parent collection writes, including currently empty arrays."""
    bare = _bare_path(path)
    specs = declared_resolvable_fields(registry.domain_pack.metadata, object_type)
    target = _resolvable_target(path, specs)
    is_identity_edit = target is not None and (target[2] is None or target[2] in target[1].identity_keys)
    if is_identity_edit and target is not None and target[0]:
        bare = _bare_path(target[0])
    adapters = load_curation_adapter_registry()

    def _ta_target_scopes(ta_target: Any) -> list[Any]:
        if ta_target.routes:
            return [ta_target.resolve_scope(route_choice=r.route_value) for r in ta_target.routes]
        return [ta_target.resolve_scope()]

    # Mirrored identities (e.g. an association mirroring a linked mention's validator binding)
    # resolve their typeahead provider through typeahead_targets() on the concrete envelope.
    if is_identity_edit and envelope is not None and obj is not None:
        from src.lib.curation_workspace.typeahead_service import typeahead_targets

        assert target is not None
        target_value_path = target[0]
        matching_targets = [
            ta_target
            for ta_target in typeahead_targets(registry, envelope, obj)
            if ta_target.value_path == target_value_path
        ]
        if matching_targets:
            all_scopes = [scope for ta_target in matching_targets for scope in _ta_target_scopes(ta_target)]
            if all(not scope.supported for scope in all_scopes):
                binding = matching_targets[0].match.binding
                if binding.curator_override_allowed and not binding.allow_protected_picker:
                    return
                reason = next(
                    (scope.unsupported_reason for scope in all_scopes if scope.unsupported_reason),
                    None,
                )
                raise HTTPException(
                    422,
                    reason
                    or "Live lookup is not supported for this field scope and manual overrides are not allowed",
                )
            raise HTTPException(422, "Select a candidate_key to replace this lookup identity")

    # Also enforce mirrored bindings when called without a concrete envelope/obj.
    if is_identity_edit and target is not None:
        obj_def = registry.object_definitions_by_type.get(object_type)
        field_defs = {f.field_path: f for f in (obj_def.fields if obj_def else ())}
        prefix = f"{_bare_path(target[0])}." if target[0] else ""
        mirrored_ids = {
            field_defs[f"{prefix}{k}"].metadata.get("validation_result_binding_id")
            if f"{prefix}{k}" in field_defs
            else None
            for k in target[1].identity_keys
        }
        if len(mirrored_ids) == 1 and None not in mirrored_ids:
            mirrored_binding_id = next(iter(mirrored_ids))
            mirrored_binding = next(
                (
                    b
                    for b in registry.bindings
                    if b.binding_id == mirrored_binding_id and b.state == ValidationBindingState.ACTIVE
                ),
                None,
            )
            if mirrored_binding is not None and mirrored_binding.validator_agent is not None:
                if adapters.get_typeahead_provider(
                    mirrored_binding.validator_agent.package_id,
                    mirrored_binding.validator_agent.agent_id,
                ):
                    raise HTTPException(422, "Select a candidate_key to replace this lookup identity")

    for binding in registry.bindings:
        if binding.state != ValidationBindingState.ACTIVE:
            continue
        if object_type not in binding.object_types:
            continue
        effective_bindings = (
            [binding.for_route(route_key) for route_key in binding.routes]
            if binding.routes is not None
            else [binding]
        )
        matching_agents = []
        for eff in effective_bindings:
            agent = eff.validator_agent
            if not agent:
                continue
            dest_paths = (
                *eff.expected_result_fields.values(),
                *(eff.optional_result_fields or {}).values(),
            )
            if not any(
                isinstance(dest, str) and (dest == bare or dest.startswith(bare + "."))
                for dest in dest_paths
            ):
                continue
            matching_agents.append(agent)
        if not matching_agents:
            continue
        if binding.field_paths:
            if not any(binding in registry.bindings_for_field(object_type, p) for p in binding.field_paths):
                continue
            overlaps_target = any(
                _bare_path(p) == bare
                or _bare_path(p).startswith(bare + ".")
                or bare.startswith(_bare_path(p) + ".")
                for p in binding.field_paths
            )
            backs_mirrored_picker = any(
                other_field.metadata.get("validation_result_binding_id") == binding.binding_id
                and other_field.metadata.get("validation_result_field")
                for other_obj in registry.domain_pack.metadata.object_definitions
                for other_field in other_obj.fields
            )
            if not overlaps_target and not backs_mirrored_picker:
                continue
        elif not (is_identity_edit and target is not None and target[0] == ""):
            continue
        if any(adapters.get_cv_provider(agent.package_id, agent.agent_id) for agent in matching_agents):
            raise HTTPException(422, "Select a candidate_key to replace this vocabulary identity")
        if any(adapters.get_typeahead_provider(agent.package_id, agent.agent_id) for agent in matching_agents):
            # Only permit manual edits on unsupported row scopes when the binding
            # permits free-text curator overrides; bindings requiring verified options
            # must reject manual edits cleanly rather than trapping submission later.
            if envelope is not None and obj is not None:
                from src.lib.curation_workspace.typeahead_service import typeahead_targets

                concrete = [
                    ta_target
                    for ta_target in typeahead_targets(registry, envelope, obj)
                    if ta_target.match.binding.binding_id == binding.binding_id
                    and (
                        (ta_target.value_path == "" and path in set(ta_target.spec.identity_keys))
                        or (
                            ta_target.value_path != ""
                            and (path == ta_target.value_path or path.startswith(ta_target.value_path + "."))
                        )
                    )
                ]
                if concrete:
                    scopes = [scope for ta_target in concrete for scope in _ta_target_scopes(ta_target)]
                    if all(not scope.supported for scope in scopes):
                        if binding.curator_override_allowed and not binding.allow_protected_picker:
                            continue
                        reason = next(
                            (scope.unsupported_reason for scope in scopes if scope.unsupported_reason),
                            None,
                        )
                        raise HTTPException(
                            422,
                            reason
                            or "Live lookup is not supported for this field scope and manual overrides are not allowed",
                        )
            raise HTTPException(422, "Select a candidate_key to replace this lookup identity")


# Only package literal scopes, never row contents or client keys, enter the cache.
_cache: dict[tuple[CVProvider, str], tuple[float, list[dict[str, Any]]]] = {}
_cache_lock = Lock()


def _rows(provider: CVProvider, scope: dict[str, Any], *, fresh: bool) -> list[dict[str, Any]]:
    key = (provider, json.dumps(scope, sort_keys=True))
    ttl = get_workspace_cv_cache_ttl_seconds()
    with _cache_lock:
        cached = _cache.get(key)
        if not fresh and cached and monotonic() - cached[0] < ttl:
            return cached[1]
    rows = provider(scope, get_workspace_cv_query_timeout_seconds())
    if ttl:
        with _cache_lock:
            _cache[key] = (monotonic(), rows)
    return rows


def options(target: PickerTarget, *, fresh: bool = False) -> Iterator[tuple[CurationCVOption, dict[str, Any]]]:
    scope = binding_literal_inputs(target.match)
    if scope is None:
        raise HTTPException(422, "Cannot determine the vocabulary scope for this row")
    for row in _rows(target.provider, scope, fresh=fresh):
        identity = {key: row[name] for key, name in target.outputs.items()}
        if any(value is None for value in identity.values()):
            raise ValueError("Incomplete catalogue identity")
        yield CurationCVOption(
            candidate_key=target.candidate_key(scope, identity), label=row["label"],
            details={key: value for key, value in row.items() if key != "label"},
        ), identity


def resolve_selection(target: PickerTarget, candidate_key: str) -> dict[str, Any]:
    identities = [identity for option, identity in options(target, fresh=True) if option.candidate_key == candidate_key]
    if len(identities) != 1:
        raise HTTPException(422, "Unknown or out-of-scope vocabulary candidate")
    obj = target.match.object_envelope
    assert obj is not None
    current, _ = _value_at_path(obj.payload, target.value_path)
    before = {key: current.get(key) if isinstance(current, Mapping) else None for key in target.spec.identity_keys}
    return {
        "field_path": f"{target.value_path}.{target.spec.identity_keys[0]}",
        "before": before,
        "value": identities[0],
        "verified_candidate_key": candidate_key,
        "verified_binding_id": target.match.binding.binding_id,
    }


def _identity_values_equal(stored: Any, candidate: Any) -> bool:
    if isinstance(stored, bool) or isinstance(candidate, bool):
        return type(stored) is type(candidate) and stored == candidate
    if isinstance(stored, str) and isinstance(candidate, str):
        return stored.strip() == candidate.strip()
    if isinstance(stored, (int, str)) and isinstance(candidate, (int, str)):
        return str(stored).strip() == str(candidate).strip()
    return stored == candidate


def _matching_candidate_key(
    target: PickerTarget,
    obj: CuratableObjectEnvelope,
    resolved_options: list[tuple[CurationCVOption, dict[str, Any]]],
) -> str | None:
    current_value, _ = _value_at_path(obj.payload, target.value_path)
    if not isinstance(current_value, Mapping):
        return None
    resolution_state, _ = effective_resolution(
        current_value,
        identity_keys=target.spec.identity_keys,
        covered_by_validator=value_covered_by_validator(obj.metadata, target.value_path, target.spec),
    )
    if resolution_state != RESOLVED:
        return None
    primary_keys = tuple(key for key in (target.spec.id_key, target.spec.label_key) if key)
    populated = {
        key: current_value.get(key)
        for key in target.spec.identity_keys
        if current_value.get(key) is not None
        and (not isinstance(current_value.get(key), str) or current_value.get(key).strip() != "")
    }
    if not any(key in populated for key in primary_keys):
        return None
    matches = [
        option.candidate_key
        for option, identity in resolved_options
        if all(_identity_values_equal(value, identity.get(key)) for key, value in populated.items())
    ]
    return matches[0] if len(matches) == 1 else None


def get_cv_options(
    db: Session, session_id: UUID, envelope_id: str, object_id: str, field_path: str,
) -> CurationCVOptionsResponse:
    """The route enforces session ownership. Require a visible projection of this exact object."""
    row_revision, _, obj, target = load_lookup_target(
        db, session_id, envelope_id, object_id, field_path,
        lookup_kind="vocabulary",
        resolve_domain_pack=resolve_curation_domain_pack_by_id,
        require_picker=require_picker,
        release_read_tx=True,
    )
    resolved_options = list(options(target))
    scope_label: str | None = None
    if target.scope_label_resolver is not None:
        scope = binding_literal_inputs(target.match)
        if scope is not None:
            raw_scope_label = target.scope_label_resolver(scope)
            if isinstance(raw_scope_label, str) and raw_scope_label.strip():
                scope_label = raw_scope_label.strip()
    return CurationCVOptionsResponse(
        envelope_revision=row_revision,
        current_candidate_key=_matching_candidate_key(target, obj, resolved_options),
        scope_label=scope_label,
        option_presentation=target.option_presentation,
        options=[option for option, _ in resolved_options],
    )
