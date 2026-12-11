"""Curation window layout field qualification, validation, and row-hide matching."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from src.lib.agent_studio.authoring_validation import AuthoringValidationFinding
from src.lib.executable_flow_graph import ExecutableFlowGraph, project_executable_flow_graph
from src.schemas.domain_envelope import parse_field_path
from src.schemas.flows import CurationLayoutHideRule, FlowCurationLayout, FlowDefinition

CURATION_HANDOFF_AGENT_ID = "curation_handoff"
CURATION_LAYOUT_UNPROFILED_UNSUPPORTED_REASON = (
    "This step does not use a saved output structure. It keeps its full view."
)
CURATION_LAYOUT_FIX_HINT = (
    "Open the Curation Handoff step and update the Curation window layout."
)

HORIZONTAL_GRID_RATIONALE_FIELD_PATH = "rationale"
DEFAULT_BOOLEAN_HIDE_CHOICES: tuple[str, str] = ("Yes", "No")

# Metadata attached to field catalog entries for the Flow Builder picker.
# Excluded from catalog_fingerprint so existing file-output layouts never go stale.
CURATION_LAYOUT_FIELD_META_KEYS = frozenset(
    {
        "curation_column_eligible",
        "curation_rule_eligible",
        "curation_locked",
        "curation_lock_reason",
        "curation_choices",
    }
)

CURATION_LAYOUT_ERROR_CODES = frozenset(
    {
        "curation_layout_multiple_handoffs",
        "curation_layout_invalid_source",
        "curation_layout_duplicate_source",
        "curation_layout_unsupported_source",
        "curation_layout_source_unavailable",
        "curation_layout_empty_field",
        "curation_layout_duplicate_field",
        "curation_layout_field_unavailable",
        "curation_layout_field_ineligible",
        "curation_layout_locked_field_removed",
        "curation_layout_rule_field_ineligible",
        "curation_layout_empty_rule_value",
        "curation_layout_choice_unavailable",
    }
)


def is_top_level_profile_path(profile_path: str | None) -> bool:
    """True for top-level custom profile attributes (no nested '.' or '[')."""

    if not isinstance(profile_path, str) or not profile_path.startswith("attributes."):
        return False
    remainder = profile_path.removeprefix("attributes.")
    return bool(remainder) and "." not in remainder and "[" not in remainder


def fixed_choice_values(field: Mapping[str, Any]) -> list[str]:
    """Return allowed display choices for fixed-choice (enum or boolean) fields."""

    raw_curation = field.get("curation_choices")
    if isinstance(raw_curation, Sequence) and not isinstance(raw_curation, (str, bytes)):
        choices = [str(v).strip() for v in raw_curation if isinstance(v, str) and v.strip()]
        if choices:
            return choices
    raw_enum = field.get("enum_values")
    if isinstance(raw_enum, Sequence) and not isinstance(raw_enum, (str, bytes)):
        choices = [str(v).strip() for v in raw_enum if isinstance(v, str) and v.strip()]
        if choices:
            return choices
    if field.get("schema_kind") == "boolean":
        return list(DEFAULT_BOOLEAN_HIDE_CHOICES)
    return []


def is_fixed_choice_field(field: Mapping[str, Any]) -> bool:
    """Detect fixed-choice fields from schema_kind, enum_values, or curation_choices."""

    return (
        field.get("schema_kind") in {"enum", "boolean"}
        or bool(field.get("enum_values"))
        or bool(field.get("curation_choices"))
    )


def boolean_value_labels_from_field(field_def: Any) -> dict[str, str]:
    """Extract normalized ``{'true': label, 'false': label}`` from a domain pack field."""

    metadata = getattr(field_def, "metadata", None)
    if not isinstance(metadata, Mapping):
        return {}
    display = metadata.get("display")
    if not isinstance(display, Mapping):
        return {}
    raw_labels = display.get("value_labels")
    if not isinstance(raw_labels, Mapping):
        return {}
    result: dict[str, str] = {}
    for raw_key, raw_label in raw_labels.items():
        key = str(raw_key).strip().lower()
        label = str(raw_label).strip() if raw_label is not None else ""
        if key in {"true", "false"} and label:
            result[key] = label
    return result


def boolean_choices_from_labels(value_labels: Mapping[str, str] | None) -> list[str]:
    """Return ordered curator-facing choices for a boolean field."""

    if value_labels:
        ordered = [
            str(label).strip()
            for label in value_labels.values()
            if isinstance(label, str) and label.strip()
        ]
        if ordered:
            return ordered
    return list(DEFAULT_BOOLEAN_HIDE_CHOICES)


@dataclass(frozen=True)
class DomainPackCurationColumn:
    """One deduplicated table-visible column for a built-in domain pack."""

    ref: str
    object_type: str
    field_path: str
    label: str
    schema_kind: str
    multivalued: bool
    rule_eligible: bool
    choices: tuple[str, ...]
    boolean_value_labels: Mapping[str, str]


@dataclass(frozen=True)
class DomainPackCurationLayoutSpec:
    """Single source of truth for built-in pack curation layout columns & roles."""

    primary_object_types: tuple[str, ...]
    supporting_object_types: frozenset[str]
    supporting_display_names: Mapping[str, str]
    columns: tuple[DomainPackCurationColumn, ...]

    @property
    def column_by_ref(self) -> dict[str, DomainPackCurationColumn]:
        return {col.ref: col for col in self.columns}

    @property
    def column_by_path(self) -> dict[str, DomainPackCurationColumn]:
        return {col.field_path: col for col in self.columns}

    @property
    def has_supporting_rows(self) -> bool:
        return bool(self.supporting_object_types)


def _review_policy_allows_field(
    review_policy: Mapping[str, Any] | None,
    *,
    field_path: str,
    group_id: str | None,
) -> bool:
    if not isinstance(review_policy, Mapping):
        return True
    mode = review_policy.get("mode")
    if mode == "all":
        return True
    if mode == "groups":
        groups = review_policy.get("decision_groups") or ()
        return group_id is not None and group_id in groups
    if mode == "fields":
        fields = review_policy.get("decision_fields") or ()
        return field_path in fields
    return True


def _divergence_target_path(field_def: Any, field_path: str) -> str | None:
    metadata = getattr(field_def, "metadata", None)
    if not isinstance(metadata, Mapping) or metadata.get("render_as") != "divergence":
        return None
    segments = field_path.split(".")
    leaf = segments[-1] if segments else ""
    if not leaf.startswith("proposed_"):
        return None
    segments[-1] = leaf.removeprefix("proposed_")
    return ".".join(segments)


def _resolvable_leaf_owner_path(
    field_path: str,
    resolvable_specs: Mapping[tuple[str | int, ...], Any],
    value_leaf_keys: frozenset[str],
) -> tuple[tuple[str | int, ...] | None, bool]:
    """Return ``(spec_path, is_non_identity_leaf)`` mirroring ``_ReviewValueReader``."""

    try:
        tokens = parse_field_path(field_path)
    except ValueError:
        return None, False
    if not tokens:
        return None, False
    key = tokens[-1]
    parent_tokens = tuple(tokens[:-1])
    spec = resolvable_specs.get(parent_tokens)
    if spec is not None and isinstance(key, str):
        if key in spec.identity_keys:
            return parent_tokens, False
        if key == spec.mention_key or key in value_leaf_keys:
            return parent_tokens, True
    for spec_path in resolvable_specs:
        if spec_path[: len(tokens)] == tuple(tokens):
            return spec_path, False
    return None, False


def domain_pack_curation_layout_spec(domain_pack: Any) -> DomainPackCurationLayoutSpec:
    """Compute deduplicated table-visible columns, rule eligibility, and supporting roles."""

    from src.lib.domain_packs.materialization import (
        _VALUE_LEAF_KEYS,
        _definition_object_role,
        _object_role_key,
    )
    from src.lib.domain_packs.resolvable_values import declared_resolvable_fields

    metadata = domain_pack.metadata
    role_key = _object_role_key(metadata)
    enums = {enum.enum_id: [value.value for value in enum.values] for enum in metadata.enum_definitions}

    curatable_defs = []
    non_metadata_defs = []
    supporting_types: set[str] = set()
    supporting_display_names: dict[str, str] = {}

    for obj in metadata.object_definitions:
        role = _definition_object_role(obj, object_role_key=role_key)
        if role == "curatable_unit":
            curatable_defs.append(obj)
            non_metadata_defs.append(obj)
        elif role != "metadata_only":
            non_metadata_defs.append(obj)
            if role in {"validated_reference", "supporting_reference"}:
                supporting_types.add(obj.object_type)
                supporting_display_names[obj.object_type] = obj.display_name or obj.object_type

    # Packs with explicit curatable_unit definitions treat validated/supporting
    # references as supporting rows; packs without curatable_unit definitions
    # (such as gene) treat their non-metadata objects as primary review rows.
    if curatable_defs:
        primary_defs = curatable_defs
        effective_supporting = frozenset(supporting_types)
    else:
        primary_defs = non_metadata_defs
        effective_supporting = frozenset()
        supporting_display_names = {}

    columns: list[DomainPackCurationColumn] = []
    seen_field_paths: set[str] = set()

    for obj in primary_defs:
        wd = obj.metadata.get("workspace_display")
        if not isinstance(wd, Mapping):
            continue
        raw_groups = wd.get("groups")
        if not isinstance(raw_groups, Sequence):
            continue
        review_policy = wd.get("review_policy")
        by_path = {field.field_path: field for field in obj.fields}
        raw_resolvables = declared_resolvable_fields(metadata, obj.object_type)
        resolvable_specs: dict[tuple[str | int, ...], Any] = {}
        for path_str, spec in raw_resolvables.items():
            if not path_str:
                resolvable_specs[()] = spec
            else:
                try:
                    resolvable_specs[tuple(parse_field_path(path_str))] = spec
                except ValueError:
                    continue

        # Pass 1: collect decision-eligible fields in group order.
        decision_paths: list[str] = []
        seen_obj_paths: set[str] = set()
        for group in raw_groups:
            if not isinstance(group, Mapping):
                continue
            group_id = group.get("id")
            group_id_str = str(group_id) if isinstance(group_id, str) and group_id.strip() else None
            for raw_fp in group.get("fields") or ():
                if not isinstance(raw_fp, str) or not raw_fp.strip():
                    continue
                fp = raw_fp.strip()
                if fp in seen_obj_paths or fp == HORIZONTAL_GRID_RATIONALE_FIELD_PATH:
                    continue
                field_def = by_path.get(fp)
                if field_def is None or field_def.metadata.get("exported") is False:
                    continue
                if not _review_policy_allows_field(
                    review_policy if isinstance(review_policy, Mapping) else None,
                    field_path=fp,
                    group_id=group_id_str,
                ):
                    continue
                seen_obj_paths.add(fp)
                decision_paths.append(fp)

        decision_path_set = set(decision_paths)
        # Pass 2: drop divergence proposed_* comparisons that pair with a visible canonical field.
        non_divergence_paths: list[str] = []
        for fp in decision_paths:
            target_path = _divergence_target_path(by_path[fp], fp)
            if target_path is not None and target_path in decision_path_set:
                continue
            non_divergence_paths.append(fp)

        # Pass 3: identify resolvable specs owned by a non-leaf visible column, then drop covered leaves.
        owned_spec_paths: set[tuple[str | int, ...]] = set()
        leaf_info: dict[str, tuple[tuple[str | int, ...] | None, bool]] = {}
        for fp in non_divergence_paths:
            spec_path, is_leaf = _resolvable_leaf_owner_path(fp, resolvable_specs, _VALUE_LEAF_KEYS)
            leaf_info[fp] = (spec_path, is_leaf)
            if spec_path is not None and not is_leaf:
                owned_spec_paths.add(spec_path)

        for fp in non_divergence_paths:
            spec_path, is_leaf = leaf_info[fp]
            if is_leaf and spec_path is not None and spec_path in owned_spec_paths:
                continue
            if fp in seen_field_paths:
                continue
            seen_field_paths.add(fp)
            field_def = by_path[fp]
            schema_kind = field_def.field_type.value
            multivalued = bool(field_def.multivalued)
            value_labels = boolean_value_labels_from_field(field_def) if schema_kind == "boolean" else {}
            rule_eligible = (
                "[" not in fp
                and not multivalued
                and schema_kind in {"string", "enum", "boolean"}
            )
            if schema_kind == "boolean":
                choices = tuple(boolean_choices_from_labels(value_labels))
            elif field_def.enum_ref is not None and field_def.enum_ref in enums:
                choices = tuple(enums[field_def.enum_ref])
            else:
                choices = ()
            label = field_def.display_name or fp.replace("_", " ")
            columns.append(
                DomainPackCurationColumn(
                    ref=f"object.pack.{obj.object_type}.{fp}",
                    object_type=obj.object_type,
                    field_path=fp,
                    label=label,
                    schema_kind=schema_kind,
                    multivalued=multivalued,
                    rule_eligible=rule_eligible,
                    choices=choices,
                    boolean_value_labels=value_labels,
                )
            )

    return DomainPackCurationLayoutSpec(
        primary_object_types=tuple(obj.object_type for obj in primary_defs),
        supporting_object_types=effective_supporting,
        supporting_display_names=supporting_display_names,
        columns=tuple(columns),
    )


def annotate_packaged_export_fields(
    export_fields: list[dict[str, Any]],
    *,
    domain_pack: Any,
) -> list[dict[str, Any]]:
    """Attach curation-layout eligibility metadata to built-in domain pack export fields."""

    spec = domain_pack_curation_layout_spec(domain_pack)
    col_by_ref = spec.column_by_ref
    annotated: list[dict[str, Any]] = []
    for field in export_fields:
        col = col_by_ref.get(str(field.get("ref") or ""))
        if col is not None:
            entry: dict[str, Any] = {
                **field,
                "curation_column_eligible": True,
                "curation_rule_eligible": col.rule_eligible,
                "curation_locked": False,
                "curation_lock_reason": None,
            }
            if col.schema_kind == "boolean" and col.choices:
                entry["curation_choices"] = list(col.choices)
            annotated.append(entry)
        else:
            annotated.append(
                {
                    **field,
                    "curation_column_eligible": False,
                    "curation_rule_eligible": False,
                    "curation_locked": False,
                    "curation_lock_reason": None,
                }
            )
    return annotated


def profile_path_from_field_ref(field_ref: str) -> str | None:
    """Translate an ``object.attribute.<key>`` catalog ref to ``attributes.<key>``."""

    if not isinstance(field_ref, str) or not field_ref.startswith("object.attribute."):
        return None
    remainder = field_ref.removeprefix("object.attribute.")
    return f"attributes.{remainder}" if remainder else None


def _mapping_top_level_key(field_path: str | None) -> str | None:
    if not isinstance(field_path, str):
        return None
    trimmed = field_path.strip()
    if not trimmed:
        return None
    if trimmed.startswith("attributes."):
        trimmed = trimmed.removeprefix("attributes.")
    first = trimmed.split(".", 1)[0].split("[", 1)[0].strip()
    return first or None


def _schema_has_required_non_nullable_part(schema: Any) -> bool:
    kind = getattr(schema, "kind", None)
    if kind == "object":
        for child in getattr(schema, "fields", ()) or ():
            if bool(getattr(child, "required", False)) and not bool(getattr(child, "nullable", False)):
                return True
            if _schema_has_required_non_nullable_part(getattr(child, "value_schema", None)):
                return True
    elif kind == "array":
        return _schema_has_required_non_nullable_part(getattr(schema, "items", None))
    return False


def _contract_nested_required_keys(contract: Any) -> set[str]:
    if contract is None:
        return set()
    keys: set[str] = set()
    for field in getattr(contract, "fields", ()) or ():
        if _schema_has_required_non_nullable_part(getattr(field, "value_schema", None)):
            key = getattr(field, "key", None)
            if isinstance(key, str) and key:
                keys.add(key)
    return keys


def _contract_validator_locked_keys(contract: Any) -> set[str]:
    if contract is None:
        return set()
    keys: set[str] = set()
    for mapping in getattr(contract, "validator_mappings", ()) or ():
        inputs = getattr(mapping, "inputs", None) or {}
        for inp in inputs.values():
            if getattr(inp, "source", None) == "field":
                key = _mapping_top_level_key(getattr(inp, "field_path", None))
                if key:
                    keys.add(key)
        outputs = getattr(mapping, "outputs", None) or {}
        for out_path in outputs.values():
            key = _mapping_top_level_key(out_path)
            if key:
                keys.add(key)
    return keys


def annotate_profile_export_fields(
    export_fields: list[dict[str, Any]],
    *,
    contract: Any = None,
) -> list[dict[str, Any]]:
    """Attach curation-layout eligibility and lock metadata to profile export fields."""

    validator_locked_keys = _contract_validator_locked_keys(contract)
    nested_required_keys = _contract_nested_required_keys(contract)
    annotated: list[dict[str, Any]] = []
    for field in export_fields:
        profile_path = field.get("profile_path")
        if is_top_level_profile_path(profile_path):
            top_key = profile_path.removeprefix("attributes.")
            schema_kind = str(field.get("schema_kind") or "")
            column_eligible = True
            rule_eligible = schema_kind in {"string", "enum"}
            has_validator = top_key in validator_locked_keys
            is_direct_required = bool(field.get("required")) and not bool(field.get("nullable"))
            has_nested_required = top_key in nested_required_keys
            locked = has_validator or is_direct_required or has_nested_required
            if has_validator and (is_direct_required or has_nested_required):
                lock_reason = "Required and used by a validator"
            elif has_validator:
                lock_reason = "Used by a validator"
            elif is_direct_required:
                lock_reason = "Required field"
            elif has_nested_required:
                lock_reason = "Contains a required field"
            else:
                lock_reason = None
        else:
            column_eligible = False
            rule_eligible = False
            locked = False
            lock_reason = None

        annotated.append(
            {
                **field,
                "curation_column_eligible": column_eligible,
                "curation_rule_eligible": rule_eligible,
                "curation_locked": locked,
                "curation_lock_reason": lock_reason,
            }
        )
    return annotated


def curation_layout_findings(
    definition: FlowDefinition,
    *,
    graph: ExecutableFlowGraph,
    source_catalogs: Mapping[str, Mapping[str, Any]],
    source_kinds: Mapping[str, str],
) -> list[AuthoringValidationFinding]:
    """Validate every Curation Handoff curation_layout in ``definition``."""

    nodes = {node.id: node for node in definition.nodes}
    handoffs_with_layout = [
        node
        for node in definition.nodes
        if node.data.agent_id == CURATION_HANDOFF_AGENT_ID
        and node.data.curation_layout is not None
    ]
    if not handoffs_with_layout:
        return []

    findings: list[AuthoringValidationFinding] = []

    def add_finding(handoff_id: str, code: str, message: str) -> None:
        findings.append(
            AuthoringValidationFinding(
                code=code,
                severity="error",
                node_id=handoff_id,
                path=f"flow_definition.nodes.{handoff_id}.data.curation_layout",
                message=message,
                fix_hint=CURATION_LAYOUT_FIX_HINT,
            )
        )

    if len(handoffs_with_layout) > 1:
        for handoff in handoffs_with_layout:
            add_finding(
                handoff.id,
                "curation_layout_multiple_handoffs",
                (
                    "Only one Curation Handoff step in a flow can set a Curation window layout. "
                    "Open the extra Curation Handoff step and switch it back to all records and fields."
                ),
            )

    ordered_control = list(graph.ordered_control_node_ids)
    for handoff in handoffs_with_layout:
        layout: FlowCurationLayout = handoff.data.curation_layout  # type: ignore[assignment]
        if handoff.id in ordered_control:
            earlier_ids = set(ordered_control[: ordered_control.index(handoff.id)])
        else:
            earlier_ids = set()

        seen_sources: set[str] = set()
        for source in layout.sources:
            raw_source_id = source.source_node_id
            source_id = raw_source_id.strip() if isinstance(raw_source_id, str) else ""
            if not source_id:
                add_finding(
                    handoff.id,
                    "curation_layout_invalid_source",
                    (
                        "The Curation window layout has a blank source step. "
                        "Open the Curation Handoff step and update the layout."
                    ),
                )
                continue

            source_node = nodes.get(source_id)
            source_label = (
                source_node.data.agent_display_name
                if source_node is not None and source_node.data.agent_display_name
                else source_id
            )

            if source_id in seen_sources:
                add_finding(
                    handoff.id,
                    "curation_layout_duplicate_source",
                    (
                        f"The Curation window layout lists '{source_label}' more than once. "
                        "Open the Curation Handoff step and update the layout."
                    ),
                )
                continue
            seen_sources.add(source_id)

            if source_id not in earlier_ids:
                add_finding(
                    handoff.id,
                    "curation_layout_invalid_source",
                    (
                        f"The Curation window layout refers to '{source_label}', which is not an earlier "
                        "extraction step in this flow. Open the Curation Handoff step and update the layout."
                    ),
                )
                continue

            kind = source_kinds.get(source_id)
            if kind is None:
                add_finding(
                    handoff.id,
                    "curation_layout_invalid_source",
                    (
                        f"The Curation window layout refers to '{source_label}', which is not a supported "
                        "extraction step. Open the Curation Handoff step and update the layout."
                    ),
                )
                continue
            if kind == "unprofiled_generic":
                add_finding(
                    handoff.id,
                    "curation_layout_unsupported_source",
                    (
                        f"The Curation window layout includes '{source_label}'. "
                        f"{CURATION_LAYOUT_UNPROFILED_UNSUPPORTED_REASON} "
                        "Open the Curation Handoff step and update the layout."
                    ),
                )
                continue
            if kind == "custom_profile_unavailable":
                add_finding(
                    handoff.id,
                    "curation_layout_source_unavailable",
                    (
                        f"The Curation window layout refers to '{source_label}', whose saved output structure "
                        "is unavailable. Fix that step and update the layout."
                    ),
                )
                continue

            catalog = source_catalogs.get(source_id) or {}
            catalog_fields = catalog.get("fields") or []
            fields_by_ref = {
                str(field["ref"]): field
                for field in catalog_fields
                if isinstance(field, Mapping) and field.get("ref")
            }

            if source.visible_fields is not None:
                seen_refs: set[str] = set()
                for raw_ref in source.visible_fields:
                    field_ref = raw_ref.strip() if isinstance(raw_ref, str) else ""
                    if not field_ref:
                        add_finding(
                            handoff.id,
                            "curation_layout_empty_field",
                            (
                                f"The Curation window layout has a blank field name for '{source_label}'. "
                                "Open the Curation Handoff step and update the layout."
                            ),
                        )
                        continue
                    if field_ref in seen_refs:
                        add_finding(
                            handoff.id,
                            "curation_layout_duplicate_field",
                            (
                                f"The Curation window layout lists field '{field_ref}' more than once "
                                f"for '{source_label}'. Open the Curation Handoff step and update the layout."
                            ),
                        )
                        continue
                    seen_refs.add(field_ref)
                    field_spec = fields_by_ref.get(field_ref)
                    if field_spec is None:
                        add_finding(
                            handoff.id,
                            "curation_layout_field_unavailable",
                            (
                                f"The Curation window layout includes field '{field_ref}', which is no longer "
                                f"available on '{source_label}'. Open the Curation Handoff step and update the layout."
                            ),
                        )
                        continue
                    if not field_spec.get("curation_column_eligible"):
                        field_label = str(field_spec.get("label") or field_ref)
                        add_finding(
                            handoff.id,
                            "curation_layout_field_ineligible",
                            (
                                f"Field '{field_label}' on '{source_label}' cannot be selected as a Curation "
                                "window column. Open the Curation Handoff step and update the layout."
                            ),
                        )

                for field_ref, field_spec in fields_by_ref.items():
                    if field_spec.get("curation_locked") and field_ref not in seen_refs:
                        field_label = str(field_spec.get("label") or field_ref)
                        reason = str(field_spec.get("curation_lock_reason") or "required").lower()
                        add_finding(
                            handoff.id,
                            "curation_layout_locked_field_removed",
                            (
                                f"Field '{field_label}' on '{source_label}' cannot be removed from the "
                                f"Curation window layout ({reason}). Open the Curation Handoff step and keep it visible."
                            ),
                        )

            for rule in source.hide_rules:
                raw_field = rule.field
                field_ref = raw_field.strip() if isinstance(raw_field, str) else ""
                if not field_ref:
                    add_finding(
                        handoff.id,
                        "curation_layout_empty_field",
                        (
                            f"A hide rule for '{source_label}' has a blank field name. "
                            "Open the Curation Handoff step and update the layout."
                        ),
                    )
                    continue

                field_spec = fields_by_ref.get(field_ref)
                if field_spec is None:
                    add_finding(
                        handoff.id,
                        "curation_layout_field_unavailable",
                        (
                            f"The Curation window layout has a hide rule on '{field_ref}', which is no longer "
                            f"available on '{source_label}'. Open the Curation Handoff step and update the layout."
                        ),
                    )
                    continue

                field_label = str(field_spec.get("label") or field_ref)
                if not field_spec.get("curation_rule_eligible"):
                    add_finding(
                        handoff.id,
                        "curation_layout_rule_field_ineligible",
                        (
                            f"Hide rules cannot use '{field_label}' on '{source_label}'. Only single-value "
                            "text, choice, and yes/no fields can have hide rules. Open the Curation Handoff step and update the layout."
                        ),
                    )
                    continue

                if not rule.values or any(
                    not isinstance(value, str) or not value.strip() for value in rule.values
                ):
                    add_finding(
                        handoff.id,
                        "curation_layout_empty_rule_value",
                        (
                            f"A hide rule on {field_label} has an empty value. "
                            "Open the Curation Handoff step and add a value or remove the rule."
                        ),
                    )
                    continue

                if is_fixed_choice_field(field_spec):
                    allowed_choices = {
                        choice.strip().casefold()
                        for choice in fixed_choice_values(field_spec)
                        if choice.strip()
                    }
                    for raw_value in rule.values:
                        if raw_value.strip().casefold() not in allowed_choices:
                            add_finding(
                                handoff.id,
                                "curation_layout_choice_unavailable",
                                (
                                    f"The Curation window layout hides '{raw_value}', but {field_label} "
                                    "no longer offers that choice. Open the Curation Handoff step and update the layout."
                                ),
                            )

    return findings


def validate_curation_layout_against_catalogs(
    definition: FlowDefinition,
    catalogs: Mapping[str, Mapping[str, Any]],
) -> list[AuthoringValidationFinding]:
    """Validate curation_layout entries using pre-resolved catalogs (e.g. during re-pinning)."""

    graph = project_executable_flow_graph(definition, raise_on_invalid=False)
    source_kinds: dict[str, str] = {}
    for node_id, catalog in catalogs.items():
        supported = catalog.get("curation_layout_supported")
        if supported is True:
            source_kinds[node_id] = "supported"
        elif supported is False:
            source_kinds[node_id] = "unprofiled_generic"
        elif catalog.get("fields") and any(
            isinstance(field, Mapping) and field.get("curation_column_eligible")
            for field in catalog.get("fields") or ()
        ):
            source_kinds[node_id] = "supported"
    return curation_layout_findings(
        definition,
        graph=graph,
        source_catalogs=catalogs,
        source_kinds=source_kinds,
    )


def _boolean_match_tokens(
    value: bool,
    value_labels: Mapping[str, str] | None = None,
) -> set[str]:
    tokens = {"true", "yes"} if value else {"false", "no"}
    if value_labels:
        label = value_labels.get("true" if value else "false")
        if isinstance(label, str) and label.strip():
            tokens.add(label.strip().casefold())
    return tokens


def matches_hide_rule_value(
    candidate_value: Any,
    rule_values: Sequence[str],
    *,
    boolean_value_labels: Mapping[str, str] | None = None,
) -> str | None:
    """Return the matched rule value when ``candidate_value`` matches exactly (trimmed, casefolded).

    Supports scalar strings and booleans (with optional ``value_labels``).
    Empty, null, list, and object values never match.
    """

    if isinstance(candidate_value, bool):
        tokens = _boolean_match_tokens(candidate_value, boolean_value_labels)
        for rule_value in rule_values:
            if not isinstance(rule_value, str):
                continue
            stripped_rule = rule_value.strip()
            if stripped_rule and stripped_rule.casefold() in tokens:
                return stripped_rule
        return None

    if not isinstance(candidate_value, str):
        return None
    normalized_candidate = candidate_value.strip().casefold()
    if not normalized_candidate:
        return None
    # Also support stringified booleans if a review row serialized bool as text.
    candidate_tokens = {normalized_candidate}
    if boolean_value_labels:
        for bool_key, bool_label in boolean_value_labels.items():
            if normalized_candidate in {bool_key.casefold(), bool_label.strip().casefold()}:
                candidate_tokens.update(_boolean_match_tokens(bool_key == "true", boolean_value_labels))
    for rule_value in rule_values:
        if not isinstance(rule_value, str):
            continue
        stripped_rule = rule_value.strip()
        if stripped_rule and stripped_rule.casefold() in candidate_tokens:
            return stripped_rule
    return None


def _candidate_field_scalar_values_and_label(
    candidate_metadata: Mapping[str, Any] | None,
    draft_fields: Sequence[Mapping[str, Any]] | None,
    field_path: str,
) -> tuple[list[Any], str | None]:
    """Read scalar candidate values and display label for ``field_path``.

    Extracts ``resolution.display_text``, scalar identity parts from
    ``resolution.values[0].stored_identity`` (so hide rules stay resilient to
    coupled Name+ID display formatting), and raw stored field values.
    """

    metadata = candidate_metadata if isinstance(candidate_metadata, Mapping) else {}
    review_row_meta = metadata.get("review_row_metadata")
    review_fields: Sequence[Any] | None = None
    if isinstance(review_row_meta, Mapping) and isinstance(
        review_row_meta.get("workspace_fields"), list
    ):
        review_fields = review_row_meta["workspace_fields"]
    elif isinstance(metadata.get("summary_fields"), list):
        review_fields = metadata["summary_fields"]

    if review_fields is not None:
        for raw_field in review_fields:
            if not isinstance(raw_field, Mapping):
                continue
            if raw_field.get("field_path") != field_path:
                continue
            values: list[Any] = []
            resolution = raw_field.get("resolution")
            if isinstance(resolution, Mapping):
                disp = resolution.get("display_text")
                if disp is not None:
                    values.append(disp)
                res_values = resolution.get("values")
                if (
                    isinstance(res_values, list)
                    and len(res_values) == 1
                    and isinstance(res_values[0], Mapping)
                    and res_values[0].get("resolution_state") == "resolved"
                ):
                    stored_identity = res_values[0].get("stored_identity")
                    if isinstance(stored_identity, Mapping):
                        leaf_key = field_path.rsplit(".", 1)[-1]
                        id_key = res_values[0].get("id_key")
                        label_key = res_values[0].get("label_key")
                        value_path = res_values[0].get("value_path")
                        pair_keys = tuple(
                            key
                            for key in (id_key, label_key)
                            if isinstance(key, str) and key
                        )
                        if pair_keys and (
                            (isinstance(value_path, str) and field_path == value_path)
                            or leaf_key in pair_keys
                        ):
                            candidate_keys = dict.fromkeys((leaf_key, *pair_keys))
                        else:
                            candidate_keys = {leaf_key: None}
                        for part_key in candidate_keys:
                            part_val = stored_identity.get(part_key)
                            if isinstance(part_val, (str, bool)):
                                values.append(part_val)
            else:
                raw_val = raw_field.get("value")
                if isinstance(raw_val, (str, bool)):
                    values.append(raw_val)
            raw_label = raw_field.get("label")
            label = str(raw_label).strip() if isinstance(raw_label, str) and raw_label.strip() else None
            return values, label

    for raw_draft in draft_fields or ():
        if not isinstance(raw_draft, Mapping):
            continue
        if raw_draft.get("field_key") != field_path:
            continue
        raw_label = raw_draft.get("label")
        label = str(raw_label).strip() if isinstance(raw_label, str) and raw_label.strip() else None
        raw_val = raw_draft.get("value")
        return ([raw_val] if raw_val is not None else []), label

    return [], None


def evaluate_hide_rules_for_candidate(
    candidate_metadata: Mapping[str, Any] | None,
    draft_fields: Sequence[Mapping[str, Any]] | None,
    hide_rules: Sequence[CurationLayoutHideRule],
    *,
    field_paths_by_ref: Mapping[str, str] | None = None,
    field_labels_by_ref: Mapping[str, str] | None = None,
    boolean_value_labels_by_ref: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, str] | None:
    """Return ``{"field_label": ..., "value": ...}`` for the first matching rule, else None."""

    for rule in hide_rules:
        field_ref = rule.field.strip()
        field_path = (
            field_paths_by_ref.get(field_ref)
            if field_paths_by_ref is not None
            else None
        ) or profile_path_from_field_ref(field_ref)
        if not field_path:
            continue
        candidate_values, row_label = _candidate_field_scalar_values_and_label(
            candidate_metadata,
            draft_fields,
            field_path,
        )
        bool_labels = (
            boolean_value_labels_by_ref.get(field_ref)
            if boolean_value_labels_by_ref is not None
            else None
        )
        matched_value = None
        for candidate_value in candidate_values:
            matched_value = matches_hide_rule_value(
                candidate_value,
                rule.values,
                boolean_value_labels=bool_labels,
            )
            if matched_value is not None:
                break
        if matched_value is not None:
            field_label = (
                (field_labels_by_ref.get(field_ref) if field_labels_by_ref is not None else None)
                or row_label
                or field_path.removeprefix("attributes.")
            )
            return {"field_label": field_label, "value": matched_value}
    return None
