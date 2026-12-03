"""Curation window layout field qualification, validation, and row-hide matching."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from src.lib.agent_studio.authoring_validation import AuthoringValidationFinding
from src.lib.executable_flow_graph import ExecutableFlowGraph, project_executable_flow_graph
from src.schemas.flows import CurationLayoutHideRule, FlowCurationLayout, FlowDefinition

CURATION_HANDOFF_AGENT_ID = "curation_handoff"
CURATION_LAYOUT_BUILT_IN_UNSUPPORTED_REASON = (
    "Not available for built-in agents yet. This step keeps its full view."
)
CURATION_LAYOUT_UNPROFILED_UNSUPPORTED_REASON = (
    "This step does not use a saved output structure. It keeps its full view."
)
CURATION_LAYOUT_FIX_HINT = (
    "Open the Curation Handoff step and update the Curation window layout."
)

# Metadata attached to field catalog entries for the Flow Builder picker.
# Excluded from catalog_fingerprint so existing file-output layouts never go stale.
CURATION_LAYOUT_FIELD_META_KEYS = frozenset(
    {
        "curation_column_eligible",
        "curation_rule_eligible",
        "curation_locked",
        "curation_lock_reason",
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


def is_fixed_choice_field(field: Mapping[str, Any]) -> bool:
    """Detect fixed-choice fields from schema_kind or enum_values."""

    return field.get("schema_kind") == "enum" or bool(field.get("enum_values"))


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
                        "custom-profile extraction step in this flow. Open the Curation Handoff step and update the layout."
                    ),
                )
                continue

            kind = source_kinds.get(source_id)
            if kind is None:
                add_finding(
                    handoff.id,
                    "curation_layout_invalid_source",
                    (
                        f"The Curation window layout refers to '{source_label}', which is not a custom-profile "
                        "extraction step. Open the Curation Handoff step and update the layout."
                    ),
                )
                continue
            if kind == "built_in":
                add_finding(
                    handoff.id,
                    "curation_layout_unsupported_source",
                    (
                        f"The Curation window layout includes '{source_label}', which is not a custom-profile "
                        f"extraction step. {CURATION_LAYOUT_BUILT_IN_UNSUPPORTED_REASON} "
                        "Open the Curation Handoff step and update the layout."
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
                            "text and fixed-choice fields can have hide rules. Open the Curation Handoff step and update the layout."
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
                        str(choice).strip().casefold()
                        for choice in (field_spec.get("enum_values") or ())
                        if isinstance(choice, str) and choice.strip()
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
            source_kinds[node_id] = "custom_profile"
        elif supported is False:
            source_kinds[node_id] = "built_in"
        elif catalog.get("fields") and any(
            isinstance(field, Mapping) and field.get("curation_column_eligible")
            for field in catalog.get("fields") or ()
        ):
            source_kinds[node_id] = "custom_profile"
    return curation_layout_findings(
        definition,
        graph=graph,
        source_catalogs=catalogs,
        source_kinds=source_kinds,
    )


def matches_hide_rule_value(candidate_value: Any, rule_values: Sequence[str]) -> str | None:
    """Return the matched rule value when ``candidate_value`` matches exactly (trimmed, casefolded).

    Empty, null, list, object, and non-string values never match.
    """

    if not isinstance(candidate_value, str):
        return None
    normalized_candidate = candidate_value.strip().casefold()
    if not normalized_candidate:
        return None
    for rule_value in rule_values:
        if not isinstance(rule_value, str):
            continue
        stripped_rule = rule_value.strip()
        if stripped_rule and normalized_candidate == stripped_rule.casefold():
            return stripped_rule
    return None


def candidate_field_display_value(
    candidate_metadata: Mapping[str, Any] | None,
    draft_fields: Sequence[Mapping[str, Any]] | None,
    field_path: str,
) -> tuple[Any, str | None]:
    """Read the display value the curator sees for ``field_path`` and its label.

    Reads from ``candidate_metadata["review_row_metadata"]["workspace_fields"]`` when
    present, otherwise ``candidate_metadata["summary_fields"]``, falling back to
    ``draft_fields``. Uses ``resolution.display_text`` when a resolution is present,
    otherwise the stored ``value``.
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
            resolution = raw_field.get("resolution")
            if isinstance(resolution, Mapping):
                value = resolution.get("display_text")
            else:
                value = raw_field.get("value")
            raw_label = raw_field.get("label")
            label = str(raw_label).strip() if isinstance(raw_label, str) and raw_label.strip() else None
            return value, label

    for raw_draft in draft_fields or ():
        if not isinstance(raw_draft, Mapping):
            continue
        if raw_draft.get("field_key") != field_path:
            continue
        raw_label = raw_draft.get("label")
        label = str(raw_label).strip() if isinstance(raw_label, str) and raw_label.strip() else None
        return raw_draft.get("value"), label

    return None, None


def evaluate_hide_rules_for_candidate(
    candidate_metadata: Mapping[str, Any] | None,
    draft_fields: Sequence[Mapping[str, Any]] | None,
    hide_rules: Sequence[CurationLayoutHideRule],
    *,
    field_paths_by_ref: Mapping[str, str] | None = None,
    field_labels_by_ref: Mapping[str, str] | None = None,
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
        candidate_value, row_label = candidate_field_display_value(
            candidate_metadata,
            draft_fields,
            field_path,
        )
        matched_value = matches_hide_rule_value(candidate_value, rule.values)
        if matched_value is not None:
            field_label = (
                (field_labels_by_ref.get(field_ref) if field_labels_by_ref is not None else None)
                or row_label
                or field_path.removeprefix("attributes.")
            )
            return {"field_label": field_label, "value": matched_value}
    return None
