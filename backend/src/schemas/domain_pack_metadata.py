"""Provider-agnostic metadata contracts for domain packs and fixture packs."""

from __future__ import annotations

import os
import re
from enum import Enum
from pathlib import PurePosixPath
from typing import Any, ClassVar, Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_serializer, model_validator

from src.schemas.validation_history import DecisionUnit
from .generic_extraction_profile import ValueSchema

from .domain_envelope import (
    DefinitionState,
    DomainEnvelope,
    SchemaRef,
    parse_field_path,
    validate_field_path_syntax,
)

_SEMVER_PATTERN = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_PACK_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_SYMBOLIC_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
_ENV_INT_REF_PATTERN = re.compile(
    r"^\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?::-(?P<default>-?\d+))?\}$"
)


def _validate_semver(value: str, field_name: str) -> str:
    if not _SEMVER_PATTERN.match(value):
        raise ValueError(f"{field_name} must use semantic version format like 1.2.3")
    return value


def _validate_pack_id(value: str, field_name: str) -> str:
    if not _PACK_ID_PATTERN.match(value):
        raise ValueError(
            f"{field_name} must start with a lowercase letter or digit and only use "
            "lowercase letters, digits, dots, underscores, or hyphens"
        )
    return value


def _validate_symbolic_name(value: str, field_name: str) -> str:
    if not _SYMBOLIC_NAME_PATTERN.match(value):
        raise ValueError(
            f"{field_name} must start with a letter or digit and only use letters, "
            "digits, dots, underscores, hyphens, or colons"
        )
    return value


def _resolve_env_backed_int(value: Any, field_name: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer, not a boolean")
    if value is None or isinstance(value, int):
        return value
    if not isinstance(value, str):
        return value

    text = value.strip()
    if text.lstrip("-").isdigit():
        return int(text)

    match = _ENV_INT_REF_PATTERN.match(text)
    if match is None:
        return value

    env_name = match.group("name")
    raw_value = os.environ.get(env_name)
    if raw_value is None or raw_value.strip() == "":
        raw_value = match.group("default")
    if raw_value is None:
        raise ValueError(
            f"{field_name} references unset environment variable {env_name} "
            "without a default"
        )
    try:
        return int(raw_value)
    except ValueError as exc:
        raise ValueError(
            f"{field_name} environment variable {env_name} must be an integer"
        ) from exc


def _validate_relative_pack_path(value: str, field_name: str) -> str:
    if not value or not value.strip():
        raise ValueError(f"{field_name} must not be empty")
    if "\\" in value:
        raise ValueError(f"{field_name} must use forward slashes")

    normalized = PurePosixPath(value)
    if normalized.is_absolute():
        raise ValueError(f"{field_name} must be relative to the domain pack root")
    if ".." in normalized.parts:
        raise ValueError(f"{field_name} must not traverse parent directories")
    if normalized.parts and normalized.parts[0] == ".":
        raise ValueError(f"{field_name} must not start with './'")

    return str(normalized)


def _require_unique(values: list[str], field_name: str) -> None:
    seen: set[str] = set()
    duplicates: list[str] = []
    for value in values:
        if value in seen and value not in duplicates:
            duplicates.append(value)
        seen.add(value)
    if duplicates:
        duplicate_list = ", ".join(sorted(duplicates))
        raise ValueError(f"{field_name} contains duplicate entries: {duplicate_list}")


class DomainPackMetadataBaseModel(BaseModel):
    """Strict base model for domain-pack metadata contracts.

    Loaded pack metadata is parsed once per process and shared by every
    registry, so instances are frozen against attribute assignment.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


class DomainPackStatus(str, Enum):
    """Lifecycle state for a domain pack."""

    ACTIVE = "active"
    IN_DEVELOPMENT = "in_development"
    DEPRECATED = "deprecated"


class DomainPackValidatorAgentRef(DomainPackMetadataBaseModel):
    """Package-scoped validator agent reference declared in validator metadata."""

    package_id: str
    agent_id: str

    @field_validator("package_id")
    @classmethod
    def _validate_package_id(cls, value: str) -> str:
        return _validate_pack_id(value, "validator_agent.package_id")

    @field_validator("agent_id")
    @classmethod
    def _validate_agent_id(cls, value: str) -> str:
        return _validate_symbolic_name(value, "validator_agent.agent_id")


class DomainPackValidatorAppliesTo(DomainPackMetadataBaseModel):
    """Target selector for one validator binding."""

    domain_pack_id: Optional[str] = None
    object_types: list[str] = Field(default_factory=list)
    object_roles: list[str] = Field(default_factory=list)
    field_paths: list[str] = Field(default_factory=list)
    field_types: list[str] = Field(default_factory=list)

    @field_validator("domain_pack_id")
    @classmethod
    def _validate_domain_pack_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _validate_pack_id(value, "applies_to.domain_pack_id")

    @field_validator("object_types", "object_roles")
    @classmethod
    def _validate_symbolic_lists(cls, value: list[str], info) -> list[str]:
        validated = [
            _validate_symbolic_name(item, f"applies_to.{info.field_name}")
            for item in value
        ]
        _require_unique(validated, f"applies_to.{info.field_name}")
        return validated

    @field_validator("field_paths")
    @classmethod
    def _validate_field_paths(cls, value: list[str]) -> list[str]:
        validated = [validate_field_path_syntax(item) for item in value]
        _require_unique(validated, "applies_to.field_paths")
        return validated

    @field_validator("field_types")
    @classmethod
    def _validate_field_types(cls, value: list[str]) -> list[str]:
        validated: list[str] = []
        for item in value:
            try:
                validated.append(DomainPackFieldType(item).value)
            except ValueError as exc:
                raise ValueError(f"Unknown domain-pack field type '{item}'") from exc
        _require_unique(validated, "applies_to.field_types")
        return validated


class DomainPackValidatorCuratorOverride(DomainPackMetadataBaseModel):
    """Curator override policy for one active validator binding."""

    allowed: bool = False


class DomainPackInputSelector(DomainPackMetadataBaseModel):
    """Deterministic selector for one validator input value."""

    _ALLOWED_FIELDS_BY_SOURCE: ClassVar[dict[str, set[str]]] = {
        "payload": {
            "source",
            "path",
            "required",
            "allow_multiple",
            "context_only",
        },
        "envelope_metadata": {
            "source",
            "path",
            "required",
            "allow_multiple",
            "context_only",
        },
        "object_metadata": {
            "source",
            "path",
            "required",
            "allow_multiple",
            "context_only",
        },
        "evidence_record": {
            "source",
            "path",
            "field_path",
            "record_id",
            "output",
            "required",
            "allow_multiple",
            "context_only",
        },
        "object_ref": {
            "source",
            "path",
            "field_path",
            "object_type",
            "required",
            "allow_multiple",
            "context_only",
        },
        "literal": {
            "source",
            "value",
            "required",
            "allow_multiple",
            "context_only",
        },
        # Value-dependent literal: reads a sibling field value at ``path`` and maps it
        # through ``key_map`` to produce a fixed literal input. Generic mechanism for a
        # subset (or any input) that depends on a sibling field's staged value — e.g. the
        # disease relation CV subset selected by the staged subject_type. Stays entirely in
        # binding config; no domain names in code.
        "payload_keyed_literal": {
            "source",
            "path",
            "key_map",
            "required",
            "allow_multiple",
            "context_only",
        },
    }

    source: Literal[
        "payload",
        "envelope_metadata",
        "object_metadata",
        "evidence_record",
        "object_ref",
        "literal",
        "payload_keyed_literal",
    ]
    path: Optional[str] = None
    field_path: Optional[str] = None
    object_type: Optional[str] = None
    record_id: Optional[str] = None
    output: Literal["value", "quote_bundle"] = Field(
        default="value",
        exclude_if=lambda value: value == "value",
    )
    value: Any = None
    key_map: Optional[Dict[str, Any]] = None
    required: bool = True
    allow_multiple: Optional[bool] = None
    context_only: bool = Field(default=False, exclude_if=lambda value: value is False)

    @model_serializer(mode="wrap")
    def serialize_selector(self, handler):
        result = handler(self)
        # A literal null is data, not an absent optional schema field.
        if self.source == "literal" and "value" not in result:
            result["value"] = None
        return result

    @field_validator("path", "field_path")
    @classmethod
    def _validate_optional_paths(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return validate_field_path_syntax(value)

    @field_validator("object_type")
    @classmethod
    def _validate_object_type(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _validate_symbolic_name(value, "input_fields.object_type")

    @field_validator("record_id")
    @classmethod
    def _validate_record_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("input_fields.record_id must not be empty")
        if value != value.strip():
            raise ValueError(
                "input_fields.record_id must not include surrounding whitespace"
            )
        return value

    @model_validator(mode="after")
    def _validate_selector_shape(self) -> "DomainPackInputSelector":
        allowed_fields = self._ALLOWED_FIELDS_BY_SOURCE[self.source]
        invalid_fields = sorted(self.model_fields_set - allowed_fields)
        if invalid_fields:
            field_list = ", ".join(invalid_fields)
            raise ValueError(
                f"{self.source} selectors do not support field(s): {field_list}"
            )
        if (
            self.source
            in {
                "payload",
                "envelope_metadata",
                "object_metadata",
            }
            and self.path is None
        ):
            raise ValueError(f"{self.source} selectors must provide path")
        if (
            self.source == "evidence_record"
            and self.output == "value"
            and self.path is None
        ):
            raise ValueError("evidence_record value selectors must provide path")
        if self.source == "literal" and "value" not in self.model_fields_set:
            raise ValueError("literal selectors must provide value")
        if self.source == "payload_keyed_literal":
            if self.path is None:
                raise ValueError("payload_keyed_literal selectors must provide path")
            if not self.key_map:
                raise ValueError(
                    "payload_keyed_literal selectors must provide a non-empty key_map"
                )
        if (
            self.source == "object_ref"
            and self.field_path is None
            and self.object_type is None
        ):
            raise ValueError(
                "object_ref selectors must provide field_path or object_type"
            )
        return self


class ReusableValidatorInput(DomainPackMetadataBaseModel):
    """Typed input; context selectors stay package-owned and immutable."""

    value_schema: ValueSchema
    nullable: bool = False
    required: bool = False
    allow_field: bool = True
    allow_constant: bool = False
    context_selector: Optional[DomainPackInputSelector] = None


class ReusableValidatorOutput(DomainPackMetadataBaseModel):
    value_schema: ValueSchema
    nullable: bool = False
    result_path: str

    @field_validator("result_path")
    @classmethod
    def valid_result_path(cls, value: str) -> str:
        return validate_field_path_syntax(value)


class ReusableValidatorPolicy(DomainPackMetadataBaseModel):
    unresolved_default: Literal["informational", "requires_curator_review", "error"]
    unresolved_allowed: list[Literal["informational", "requires_curator_review", "error"]]
    readiness_default: bool
    readiness_allowed: list[bool]

    @model_validator(mode="after")
    def valid_defaults(self):
        if self.unresolved_default not in self.unresolved_allowed:
            raise ValueError("Unresolved default must be allowed")
        if self.readiness_default not in self.readiness_allowed:
            raise ValueError("Readiness default must be allowed")
        return self


class CustomProfileValidatorReuse(DomainPackMetadataBaseModel):
    """Explicit opt-in; existing binding identity/implementation remains authoritative."""

    enabled: bool = False
    inputs: dict[str, ReusableValidatorInput]
    required_any_inputs: list[list[str]] = Field(default_factory=list)
    outputs: dict[str, ReusableValidatorOutput]
    policy: ReusableValidatorPolicy
    supports_whole_array: bool = False
    supports_element_fanout: bool = False
    requires_evidence: bool = False
    # Map existing scoped provider paths to named input slots, never drop them.
    provider_input_slots: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_provider_slots(self):
        if not set(self.provider_input_slots.values()) <= self.inputs.keys():
            raise ValueError("Provider paths must identify declared input slots")
        if any(not group or not set(group) <= self.inputs.keys() for group in self.required_any_inputs):
            raise ValueError("Required alternative input groups must identify declared slots")
        return self


class DomainPackValidatorBatchConfig(DomainPackMetadataBaseModel):
    """Optional active-validator batch dispatch opt-in."""

    enabled: bool = False
    family: Optional[str] = None
    max_size: Optional[int] = Field(default=None, ge=1)

    @field_validator("max_size", mode="before")
    @classmethod
    def _validate_max_size(cls, value: Any) -> Any:
        return _resolve_env_backed_int(value, "validator_bindings.batch.max_size")

    @field_validator("family")
    @classmethod
    def _validate_family(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _validate_symbolic_name(value, "validator_bindings.batch.family")


class DomainPackValidatorGroupScope(DomainPackMetadataBaseModel):
    """Authenticated-group eligibility and provider-payload consistency policy."""

    required_any_active_group: list[str] = Field(min_length=1)
    provider_value_field_paths: list[str] = Field(default_factory=list)
    allowed_provider_values: list[str] = Field(default_factory=list)
    allow_cross_provider: bool = False

    @field_validator("required_any_active_group")
    @classmethod
    def _validate_required_groups(cls, value: list[str]) -> list[str]:
        from src.lib.agent_access import normalize_allowed_group_ids

        return normalize_allowed_group_ids(
            value,
            field_name="validator_bindings.group_scope.required_any_active_group",
        )

    @field_validator("provider_value_field_paths")
    @classmethod
    def _validate_provider_paths(cls, value: list[str]) -> list[str]:
        normalized = [validate_field_path_syntax(path) for path in value]
        if len(set(normalized)) != len(normalized):
            raise ValueError(
                "validator_bindings.group_scope.provider_value_field_paths "
                "must not contain duplicates"
            )
        return normalized

    @field_validator("allowed_provider_values")
    @classmethod
    def _validate_provider_values(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for index, raw_value in enumerate(value):
            if not isinstance(raw_value, str) or not raw_value.strip():
                raise ValueError(
                    "validator_bindings.group_scope.allowed_provider_values"
                    f"[{index}] must be a non-empty string"
                )
            provider_value = raw_value.strip()
            if provider_value != raw_value:
                raise ValueError(
                    "validator_bindings.group_scope.allowed_provider_values"
                    f"[{index}] must not contain surrounding whitespace"
                )
            if provider_value.casefold() in {
                existing.casefold() for existing in normalized
            }:
                raise ValueError(
                    "validator_bindings.group_scope.allowed_provider_values "
                    "must not contain case-insensitive duplicates"
                )
            normalized.append(provider_value)
        return normalized

    @model_validator(mode="after")
    def _validate_provider_consistency_policy(self) -> "DomainPackValidatorGroupScope":
        if bool(self.provider_value_field_paths) != bool(self.allowed_provider_values):
            raise ValueError(
                "validator_bindings.group_scope.provider_value_field_paths and "
                "allowed_provider_values must be declared together"
            )
        return self


class DomainPackValidatorRouteSelector(DomainPackMetadataBaseModel):
    """The one target payload value whose text chooses a binding's route."""

    source: Literal["payload"]
    path: str

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        return validate_field_path_syntax(value)


class DomainPackValidatorRoute(DomainPackMetadataBaseModel):
    """The validator and its input/result mapping for one routing value."""

    validator_agent: DomainPackValidatorAgentRef
    input_fields: dict[str, DomainPackInputSelector] = Field(default_factory=dict)
    expected_result_fields: dict[str, Any] = Field(default_factory=dict)
    max_tool_calls: Optional[int] = Field(default=None, ge=0)

    @field_validator("max_tool_calls", mode="before")
    @classmethod
    def _validate_max_tool_calls(cls, value: Any) -> Any:
        return _resolve_env_backed_int(value, "validator_bindings.routes.max_tool_calls")

    @model_validator(mode="after")
    def _validate_dispatch_contract(self) -> "DomainPackValidatorRoute":
        if not self.input_fields or not self.expected_result_fields:
            raise ValueError(
                "validator_bindings.routes entries must declare input_fields and "
                "expected_result_fields"
            )
        return self


def _validate_binding_routes(binding: Any) -> None:
    """A routed binding chooses its validator and mappings per routing value.

    The validator, inputs and results then live only on the routes, and an
    unrouted value never falls back to another route.
    """

    if not binding.routes:
        raise ValueError("validator_bindings.routes must not be empty")
    for route_value in binding.routes:
        if not route_value.strip() or route_value != route_value.strip():
            raise ValueError(
                "validator_bindings.routes keys must be non-empty and carry no "
                "surrounding whitespace"
            )
    # The value that chose the route is never a validator result: a write-back
    # there would send the next run to another validator.
    route_path = _unindexed_path(binding.route_by.path)
    written = [
        (f"routes.{route_value}.expected_result_fields.{result_field}", field_path)
        for route_value, route in binding.routes.items()
        for result_field, field_path in route.expected_result_fields.items()
    ] + [
        (f"optional_result_fields.{result_field}", field_path)
        for result_field, field_path in (getattr(binding, "optional_result_fields", None) or {}).items()
    ]
    for location, field_path in written:
        if not isinstance(field_path, str):
            continue
        target = _unindexed_path(field_path)
        if target == route_path or target.startswith(f"{route_path}."):
            raise ValueError(
                f"validator_bindings {location} writes '{field_path}', the route_by "
                f"path '{binding.route_by.path}'; the routing value is never a validator result"
            )


def _unindexed_path(field_path: str) -> str:
    return re.sub(r"\[\d+\]", "", field_path.strip())


class _ActiveValidatorBindingBase(DomainPackMetadataBaseModel):
    """Executable package-scoped validator binding metadata."""

    binding_id: str
    display_name: Optional[str] = None
    description: str = ""
    curator_label: Optional[str] = Field(
        default=None,
        description=(
            "One curator-voice sentence naming what the check confirms and "
            "against what; shown as the switch sentence in flow configuration"
        ),
    )
    when_off: Optional[str] = Field(
        default=None,
        description=(
            "One curator-voice sentence on the consequence of turning the check "
            "off; only allowed on bindings that set allow_opt_out"
        ),
    )
    definition_notes: list[str] = Field(default_factory=list)
    applies_to: DomainPackValidatorAppliesTo
    decision_units: list[DecisionUnit] | None = Field(default=None, exclude_if=lambda value: value is None)
    optional_result_fields: Optional[dict[str, str]] = Field(
        default=None,
        description=(
            "Result fields the validator fills only when its lookup confirms them "
            "(result field -> payload path); a missing one never demotes the result"
        ),
    )
    runs_after: Optional[list[str]] = Field(
        default=None,
        description=(
            "Binding IDs in the same pack whose results this binding reads; it runs "
            "once their results are written"
        ),
    )
    preflight_policy: Optional[
        Literal["provider_taxon_mapping_required"]
    ] = None
    required: bool = False
    blocking: bool = False
    allow_opt_out: bool = False
    group_scope: Optional[DomainPackValidatorGroupScope] = None
    batch: DomainPackValidatorBatchConfig = Field(
        default_factory=DomainPackValidatorBatchConfig
    )
    allow_protected_picker: bool = Field(
        default=False, exclude_if=lambda value: not value,
        description="Allow server-verified catalogue selection on an otherwise protected identity.",
    )
    curator_override: DomainPackValidatorCuratorOverride = Field(
        default_factory=DomainPackValidatorCuratorOverride
    )
    definition_state: DefinitionState = DefinitionState.STABLE

    @model_validator(mode="after")
    def decision_coverage(self):
        if self.decision_units:
            keys = [unit.key for unit in self.decision_units]
            fields = [field for unit in self.decision_units for field in unit.fields]
            coverages = [set(getattr(self, "expected_result_fields", {})) | set(self.optional_result_fields or {})]
            if getattr(self, "routes", None):
                coverages = [set(route.expected_result_fields) | set(self.optional_result_fields or {}) for route in self.routes.values()]
            if len(set(keys)) != len(keys) or len(set(fields)) != len(fields) or any(set(fields) != coverage for coverage in coverages):
                raise ValueError("Decision units must partition the binding result coverage")
        return self

    @field_validator("binding_id")
    @classmethod
    def _validate_binding_id(cls, value: str) -> str:
        return _validate_symbolic_name(value, "validator_bindings.binding_id")

    @field_validator("curator_label", "when_off")
    @classmethod
    def _validate_curator_text(cls, value: Optional[str], info) -> Optional[str]:
        if value is None:
            return None
        if not value.strip():
            raise ValueError(
                f"validator_bindings.active {info.field_name} must not be empty"
            )
        if value != value.strip():
            raise ValueError(
                f"validator_bindings.active {info.field_name} must not include "
                "surrounding whitespace"
            )
        return value

    @field_validator("definition_notes")
    @classmethod
    def _validate_definition_notes(cls, value: list[str]) -> list[str]:
        for note in value:
            if not note.strip():
                raise ValueError(
                    "validator_bindings.active definition_notes must not contain "
                    "empty entries"
                )
        return value

    @field_validator("runs_after")
    @classmethod
    def _validate_runs_after(cls, value: Optional[list[str]]) -> Optional[list[str]]:
        if value is None:
            return None
        if not value:
            raise ValueError("validator_bindings.runs_after must list at least one binding_id")
        for binding_id in value:
            _validate_symbolic_name(binding_id, "validator_bindings.runs_after")
        _require_unique(value, "validator_bindings.runs_after")
        return value

    @field_validator("optional_result_fields")
    @classmethod
    def _validate_optional_result_fields(
        cls, value: Optional[dict[str, str]],
    ) -> Optional[dict[str, str]]:
        if value is None:
            return None
        if not value:
            raise ValueError("validator_bindings.optional_result_fields must name at least one field")
        for result_field, field_path in value.items():
            if not str(result_field).strip() or not str(field_path).strip():
                raise ValueError(
                    "validator_bindings.optional_result_fields maps non-empty result fields "
                    "to non-empty field paths"
                )
        return value

    @model_validator(mode="after")
    def validate_optional_result_fields_are_not_expected(self) -> "_ActiveValidatorBindingBase":
        expected = set(getattr(self, "expected_result_fields", {}))
        for route in (getattr(self, "routes", None) or {}).values():
            expected.update(route.expected_result_fields)
        overlap = sorted(set(self.optional_result_fields or {}) & expected)
        if overlap:
            raise ValueError(
                "validator_bindings.optional_result_fields cannot repeat expected_result_fields: "
                + ", ".join(overlap)
            )
        return self

    @model_validator(mode="after")
    def validate_blocking_policy(self) -> "_ActiveValidatorBindingBase":
        """Require blocking validator policy to also be required."""

        if self.blocking and not self.required:
            raise ValueError(
                "validator_bindings.active entries cannot set blocking: true "
                "unless required: true"
            )
        return self

    @model_validator(mode="after")
    def validate_when_off_policy(self) -> "_ActiveValidatorBindingBase":
        """Only bindings a curator may turn off can describe that consequence."""

        if self.when_off is not None and not self.allow_opt_out:
            raise ValueError(
                "validator_bindings.active entries cannot set when_off "
                "unless allow_opt_out: true"
            )
        return self


class DomainPackActiveValidatorBinding(_ActiveValidatorBindingBase):
    """An active direct binding has exactly one configured specialist."""

    validator_agent: DomainPackValidatorAgentRef
    custom_profile_reuse: Optional[CustomProfileValidatorReuse] = None
    input_fields: dict[str, DomainPackInputSelector] = Field(default_factory=dict)
    expected_result_fields: dict[str, Any] = Field(default_factory=dict)
    max_tool_calls: Optional[int] = Field(default=None, ge=0)

    @field_validator("max_tool_calls", mode="before")
    @classmethod
    def _validate_max_tool_calls(cls, value: Any) -> Any:
        return _resolve_env_backed_int(value, "validator_bindings.max_tool_calls")


class DomainPackActiveRoutedValidatorBinding(_ActiveValidatorBindingBase):
    """An active routed binding declares execution fields only on its routes."""

    route_by: DomainPackValidatorRouteSelector
    routes: dict[str, DomainPackValidatorRoute]

    @model_validator(mode="after")
    def validate_routes(self):
        _validate_binding_routes(self)
        return self


class _UnderDevelopmentValidatorBindingBase(DomainPackMetadataBaseModel):
    """Informational validator capability that must not affect runtime policy."""

    binding_id: str
    display_name: str = Field(min_length=1)
    description: str = ""
    state_explanation: str = Field(min_length=1)
    applies_to: Optional[DomainPackValidatorAppliesTo] = None
    group_scope: Optional[DomainPackValidatorGroupScope] = None
    definition_state: DefinitionState = DefinitionState.IN_DEVELOPMENT

    @field_validator("binding_id")
    @classmethod
    def _validate_binding_id(cls, value: str) -> str:
        return _validate_symbolic_name(value, "validator_bindings.binding_id")

    @field_validator("display_name")
    @classmethod
    def _validate_display_name(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("display_name must not include surrounding whitespace")
        return value

    @field_validator("state_explanation")
    @classmethod
    def _validate_state_explanation(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError(
                "state_explanation must not include surrounding whitespace"
            )
        return value


class DomainPackUnderDevelopmentValidatorBinding(_UnderDevelopmentValidatorBindingBase):
    """Informational direct binding; its specialist may still be unimplemented."""

    validator_agent: Optional[DomainPackValidatorAgentRef] = None
    custom_profile_reuse: Optional[CustomProfileValidatorReuse] = None
    input_fields: dict[str, DomainPackInputSelector] = Field(default_factory=dict)
    expected_result_fields: dict[str, Any] = Field(default_factory=dict)
    max_tool_calls: Optional[int] = Field(default=None, ge=0)

    @field_validator("max_tool_calls", mode="before")
    @classmethod
    def _validate_max_tool_calls(cls, value: Any) -> Any:
        return _resolve_env_backed_int(value, "validator_bindings.max_tool_calls")


class DomainPackUnderDevelopmentRoutedValidatorBinding(_UnderDevelopmentValidatorBindingBase):
    """Informational routed binding, never an executable declaration."""

    route_by: DomainPackValidatorRouteSelector
    routes: dict[str, DomainPackValidatorRoute]

    @model_validator(mode="after")
    def validate_routes(self):
        _validate_binding_routes(self)
        return self


class DomainPackValidatorBindings(DomainPackMetadataBaseModel):
    """Target validator-binding bucket contract."""

    active: list[DomainPackActiveValidatorBinding | DomainPackActiveRoutedValidatorBinding] = Field(default_factory=list)
    under_development: list[DomainPackUnderDevelopmentValidatorBinding | DomainPackUnderDevelopmentRoutedValidatorBinding] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def _validate_unique_binding_ids(self) -> "DomainPackValidatorBindings":
        _require_unique(
            [item.binding_id for item in [*self.active, *self.under_development]],
            "validator_bindings",
        )
        return self


_DISPLAY_ROLES = ("label", "id", "state", "mention")
_DISPLAY_KEYS = frozenset(
    {*_DISPLAY_ROLES, "resolved_states", "compose", "separator", "validated", "benchmark_id", "value_labels"}
)


def _validate_display_spec(display: Any, where: str) -> None:
    """A ``metadata.display`` declaration (see ``src.lib.flows.value_display``).

    Roles are single leaf paths, never fallback lists; ``compose`` joins
    declared parts and cannot be mixed with roles; ``value_labels`` maps
    scalar values (such as boolean ``"false"``/``"true"`` or controlled
    vocabulary codes) to human-readable labels. A ``mention`` role declares
    a resolvable value (``src.lib.domain_packs.resolvable_values``): its
    mention, label and id are keys of the value itself, and its state is the
    contract's ``resolution_state``, so it takes no ``state`` role. An
    optional ``benchmark_id`` names the key the benchmark catalog treats as the
    value's identifier when it differs from the display ``id`` (e.g. a
    reference's CURIE); nothing else reads it. Checked when a pack loads.
    """

    if not isinstance(display, dict) or not display:
        raise ValueError(f"{where} must be a non-empty mapping")
    unknown = sorted(set(display) - _DISPLAY_KEYS)
    if unknown:
        raise ValueError(f"{where} has unknown display key(s): {', '.join(unknown)}")
    if "value_labels" in display:
        extra = sorted(set(display) - {"value_labels"})
        if extra:
            raise ValueError(
                f"{where}.value_labels cannot be combined with {', '.join(extra)}"
            )
        labels = display["value_labels"]
        if not isinstance(labels, dict) or not labels:
            raise ValueError(f"{where}.value_labels must be a non-empty mapping")
        for raw_key, raw_label in labels.items():
            if not isinstance(raw_key, str) or not raw_key.strip():
                raise ValueError(f"{where}.value_labels keys must be non-empty strings")
            if not isinstance(raw_label, str) or not raw_label.strip():
                raise ValueError(
                    f"{where}.value_labels[{raw_key!r}] must be a non-empty string"
                )
        return
    for role in _DISPLAY_ROLES:
        if role in display and not (isinstance(display[role], str) and display[role].strip()):
            raise ValueError(
                f"{where}.{role} must be a single leaf path string; fallback lists are not supported"
            )
    if "separator" in display and not isinstance(display["separator"], str):
        raise ValueError(f"{where}.separator must be a string")
    if "compose" in display:
        if any(
            key in display
            for key in (*_DISPLAY_ROLES, "resolved_states", "validated", "benchmark_id")
        ):
            raise ValueError(f"{where}.compose cannot be combined with label, id or state roles")
        compose = display["compose"]
        if not isinstance(compose, list) or not compose:
            raise ValueError(f"{where}.compose must list at least one child path")
        for index, entry in enumerate(compose):
            entry_where = f"{where}.compose[{index}]"
            if isinstance(entry, str) and entry.strip():
                continue
            if not isinstance(entry, dict) or set(entry) - {"path", "display"} or not entry:
                raise ValueError(
                    f"{entry_where}: a compose entry is a child path or a mapping of path and display"
                )
            path = entry.get("path")
            if path is not None and not (isinstance(path, str) and path.strip()):
                raise ValueError(f"{entry_where}: a compose entry path must be a non-empty string")
            if "display" in entry:
                _validate_display_spec(entry["display"], f"{entry_where}.display")
            if path is None and not (
                isinstance(entry.get("display"), dict)
                and (entry["display"].get("label") or entry["display"].get("id"))
            ):
                raise ValueError(
                    f"{entry_where}: a compose entry without a path reads the value itself "
                    "and needs a display with a label or id role"
                )
        return
    if not (display.get("label") or display.get("id")):
        raise ValueError(f"{where} needs a label, id or compose declaration")
    if "benchmark_id" in display:
        benchmark_id = display["benchmark_id"]
        if not (isinstance(benchmark_id, str) and benchmark_id.strip() and "." not in benchmark_id):
            raise ValueError(f"{where}.benchmark_id must be a key of the value itself")
        if benchmark_id == display.get("id"):
            raise ValueError(f"{where}.benchmark_id repeats the display id")
    if "mention" in display:
        if "state" in display or "resolved_states" in display:
            raise ValueError(
                f"{where}: a resolvable value (mention role) reads its state from resolution_state; "
                "it takes no state or resolved_states"
            )
        for role in ("label", "id", "mention"):
            if "." in str(display.get(role) or ""):
                raise ValueError(
                    f"{where}.{role}: a resolvable value's mention, label and id are keys of the value itself"
                )
    if "validated" in display:
        validated = display["validated"]
        if "mention" not in display:
            raise ValueError(f"{where}.validated is only for a resolvable value (a mention role)")
        roles = {display.get(role) for role in ("label", "id", "mention")}
        if (
            not isinstance(validated, list)
            or not validated
            or not all(isinstance(key, str) and key.strip() and "." not in key for key in validated)
            or len(set(validated)) != len(validated)
            or roles.intersection(validated)
        ):
            raise ValueError(
                f"{where}.validated must list distinct keys of the value itself, "
                "other than its label, id and mention"
            )
    if "state" in display:
        states = display.get("resolved_states")
        if not isinstance(states, list) or not states or not all(
            isinstance(state, str) and state.strip() for state in states
        ):
            raise ValueError(f"{where}.state needs a non-empty resolved_states list of strings")
    elif "resolved_states" in display:
        raise ValueError(f"{where}.resolved_states needs a state role")


def _validate_metadata_mapping(value: dict[str, Any]) -> dict[str, Any]:
    if "display" in value:
        _validate_display_spec(value["display"], "metadata.display")
    raw_bindings = value.get("validator_bindings")
    if raw_bindings is None:
        return value
    validated_bindings = DomainPackValidatorBindings.model_validate(raw_bindings)
    return {
        **value,
        "validator_bindings": validated_bindings.model_dump(
            mode="json",
            exclude_none=True,
        ),
    }


class DomainPackFieldType(str, Enum):
    """Provider-neutral value types for declared object fields."""

    STRING = "string"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"
    OBJECT = "object"
    ARRAY = "array"
    ENUM = "enum"
    OBJECT_REF = "object_ref"
    FIELD_REF = "field_ref"
    ANY = "any"


class DomainPackEnumValue(DomainPackMetadataBaseModel):
    """One allowed value in a domain-pack enum."""

    value: str = Field(min_length=1)
    label: Optional[str] = None
    description: str = ""

    @field_validator("value", "label")
    @classmethod
    def _validate_non_empty_optional(cls, value: Optional[str], info) -> Optional[str]:
        if value is None:
            return None
        if not value.strip():
            raise ValueError(f"{info.field_name} must not be empty")
        if value != value.strip():
            raise ValueError(
                f"{info.field_name} must not include surrounding whitespace"
            )
        return value


class DomainPackEnumDefinition(DomainPackMetadataBaseModel):
    """Provider-neutral enum definition exposed by a domain pack."""

    enum_id: str
    display_name: str = Field(min_length=1)
    description: str = ""
    values: list[DomainPackEnumValue] = Field(min_length=1)
    definition_state: DefinitionState = DefinitionState.STABLE
    definition_notes: list[str] = Field(default_factory=list)

    @field_validator("enum_id")
    @classmethod
    def _validate_enum_id(cls, value: str) -> str:
        return _validate_symbolic_name(value, "enum_id")

    @model_validator(mode="after")
    def _validate_values(self) -> "DomainPackEnumDefinition":
        _require_unique(
            [item.value for item in self.values], f"enum {self.enum_id} values"
        )
        return self


class DomainPackModelDefinition(DomainPackMetadataBaseModel):
    """Provider-neutral model/contract definition exposed by a domain pack."""

    model_id: str
    display_name: str = Field(min_length=1)
    description: str = ""
    schema_ref: Optional[SchemaRef] = None
    definition_state: DefinitionState = DefinitionState.STABLE
    definition_notes: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("model_id")
    @classmethod
    def _validate_model_id(cls, value: str) -> str:
        return _validate_symbolic_name(value, "model_id")

    @field_validator("metadata")
    @classmethod
    def _validate_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _validate_metadata_mapping(value)


class DomainPackFieldDefinition(DomainPackMetadataBaseModel):
    """Field declaration for a provider-neutral curatable object type."""

    field_path: str
    field_type: DomainPackFieldType = DomainPackFieldType.ANY
    display_name: Optional[str] = None
    description: str = ""
    required: bool = False
    enum_ref: Optional[str] = Field(
        default=None,
        description="enum_id for enum-valued fields",
    )
    model_ref: Optional[str] = Field(
        default=None,
        description="model_id for nested object payload contracts",
    )
    object_type_ref: Optional[str] = Field(
        default=None,
        description="object_type targeted by object_ref or field_ref fields",
    )
    definition_state: DefinitionState = DefinitionState.STABLE
    definition_notes: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("field_path")
    @classmethod
    def _validate_field_path(cls, value: str) -> str:
        return validate_field_path_syntax(value)

    @field_validator("metadata")
    @classmethod
    def _validate_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _validate_metadata_mapping(value)

    @field_validator("enum_ref", "model_ref", "object_type_ref")
    @classmethod
    def _validate_optional_refs(cls, value: Optional[str], info) -> Optional[str]:
        if value is None:
            return None
        return _validate_symbolic_name(value, info.field_name)

    @property
    def multivalued(self) -> bool:
        """Whether this field declares per-element validation fan-out.

        A ``multivalued: true`` field holds a list whose every present element is
        validated/materialized at ``field[i]`` (rather than only the legacy ``field[0]``
        slot). The flag lives in the freeform field ``metadata`` mapping so packs opt in
        per field; the validation engine reads it to fan a single binding match out into
        one match per list element.
        """

        return bool(self.metadata.get("multivalued"))

    @model_validator(mode="after")
    def _validate_ref_shape(self) -> "DomainPackFieldDefinition":
        raw_multivalued = self.metadata.get("multivalued")
        if raw_multivalued is not None:
            if not isinstance(raw_multivalued, bool):
                raise ValueError("field metadata 'multivalued' must be a boolean")
            if raw_multivalued and any(
                isinstance(part, int) for part in parse_field_path(self.field_path)
            ):
                raise ValueError(
                    "multivalued fields must declare a bare field_path without a list "
                    f"index; got {self.field_path!r}"
                )
        if self.field_type is DomainPackFieldType.ENUM and self.enum_ref is None:
            raise ValueError("enum fields must provide enum_ref")
        if (
            self.field_type is not DomainPackFieldType.ENUM
            and self.enum_ref is not None
        ):
            raise ValueError("enum_ref is only valid for enum fields")
        if (
            self.field_type
            not in {DomainPackFieldType.OBJECT, DomainPackFieldType.ARRAY}
            and self.model_ref is not None
        ):
            raise ValueError("model_ref is only valid for object or array fields")
        if (
            self.field_type
            not in {DomainPackFieldType.OBJECT_REF, DomainPackFieldType.FIELD_REF}
            and self.object_type_ref is not None
        ):
            raise ValueError(
                "object_type_ref is only valid for object_ref or field_ref fields"
            )
        raw_free_text = self.metadata.get("free_text")
        if raw_free_text is not None:
            if not isinstance(raw_free_text, bool):
                raise ValueError("field metadata 'free_text' must be a boolean")
            text_list = self.field_type is DomainPackFieldType.ARRAY and not (
                self.model_ref or self.object_type_ref
            )
            if raw_free_text and self.field_type is not DomainPackFieldType.STRING and not text_list:
                raise ValueError(
                    "field metadata 'free_text' is only valid on string fields or lists of text"
                )
        raw_system_filled = self.metadata.get("system_filled")
        if raw_system_filled is not None:
            if not isinstance(raw_system_filled, bool):
                raise ValueError("field metadata 'system_filled' must be a boolean")
            if raw_system_filled and self.field_type in {
                DomainPackFieldType.OBJECT, DomainPackFieldType.OBJECT_REF,
            }:
                raise ValueError("field metadata 'system_filled' is not valid on an object")
        return self


class DomainPackObjectDefinition(DomainPackMetadataBaseModel):
    """Curatable object type declared by a domain pack."""

    object_type: str
    display_name: str = Field(min_length=1)
    description: str = ""
    model_ref: Optional[str] = None
    schema_ref: Optional[SchemaRef] = None
    fields: list[DomainPackFieldDefinition] = Field(default_factory=list)
    definition_state: DefinitionState = DefinitionState.STABLE
    definition_notes: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("object_type", "model_ref")
    @classmethod
    def _validate_optional_refs(cls, value: Optional[str], info) -> Optional[str]:
        if value is None:
            return None
        return _validate_symbolic_name(value, info.field_name)

    @field_validator("metadata")
    @classmethod
    def _validate_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        for key in ("workspace_display", "supervisor_manifest"):
            config = value.get(key)
            if isinstance(config, dict) and "primary_label_fields" in config:
                # A label chain fills an item's label from another field when the
                # first is empty; the label is one declared field (ALL-1283).
                raise ValueError(
                    f"metadata.{key} declares primary_label_fields; "
                    "declare a single primary_label_field instead"
                )
        return _validate_metadata_mapping(value)

    @model_validator(mode="after")
    def _validate_unique_fields(self) -> "DomainPackObjectDefinition":
        _require_unique(
            [field.field_path for field in self.fields],
            f"object {self.object_type} fields",
        )
        paths = [field.field_path for field in self.fields]
        for field in self.fields:
            if field.field_type is DomainPackFieldType.ARRAY and field.metadata.get("free_text"):
                prefixes = (field.field_path + ".", field.field_path + "[")
                if any(path.startswith(prefixes) for path in paths):
                    raise ValueError(
                        f"object {self.object_type} field {field.field_path} declares parts, "
                        "so it is not free text"
                    )
        return self


class DomainPackRecordKindFamily(DomainPackMetadataBaseModel):
    """Curatable record kinds a curator may choose together ("all kinds") for benchmarks."""

    id: str
    label: str = Field(min_length=1)
    fallback_object_type: str
    object_types: list[str] = Field(min_length=2)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        return _validate_symbolic_name(value, "record_kind_families.id")

    @model_validator(mode="after")
    def _validate_members(self) -> "DomainPackRecordKindFamily":
        _require_unique(self.object_types, f"record_kind_families.{self.id}.object_types")
        if self.fallback_object_type not in self.object_types:
            raise ValueError(
                f"record_kind_families.{self.id}.fallback_object_type must be one of its object_types"
            )
        return self


def _record_kind_family_errors(metadata: "DomainPackMetadata") -> list[str]:
    """Families name curatable units of this pack; each unit belongs to at most one family."""

    raw = metadata.metadata.get("record_kind_families")
    if raw is None:
        return []
    if not isinstance(raw, list):
        return ["metadata.record_kind_families must be a list"]
    configured = metadata.metadata.get("object_role_key")
    role_key = configured.strip() if isinstance(configured, str) and configured.strip() else "object_role"
    roles = {}
    for obj in metadata.object_definitions:
        role = obj.metadata.get(role_key)
        roles[obj.object_type] = role.strip() if isinstance(role, str) else None
    errors: list[str] = []
    seen_ids: set[str] = set()
    owner: dict[str, str] = {}
    for index, item in enumerate(raw):
        try:
            family = DomainPackRecordKindFamily.model_validate(item)
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = "".join(f".{part}" for part in first["loc"])
            errors.append(f"metadata.record_kind_families[{index}]{loc}: {first['msg']}")
            continue
        where = f"metadata.record_kind_families.{family.id}"
        if family.id in seen_ids:
            errors.append(f"{where} is declared twice")
        seen_ids.add(family.id)
        for object_type in family.object_types:
            if object_type not in roles:
                errors.append(f"{where} references unknown object_type '{object_type}'")
            elif roles[object_type] != "curatable_unit":
                errors.append(f"{where}: '{object_type}' is not a curatable unit")
            if object_type in owner and owner[object_type] != family.id:
                errors.append(
                    f"{where}: '{object_type}' belongs to both '{owner[object_type]}' and '{family.id}'"
                )
            owner.setdefault(object_type, family.id)
    return errors


class DomainPackFixturePackRef(DomainPackMetadataBaseModel):
    """Metadata for a provider-neutral fixture pack bundled with a domain pack."""

    fixture_pack_id: str
    display_name: str = Field(min_length=1)
    path: str = Field(
        description="Path to fixture-pack YAML relative to domain pack root"
    )
    description: str = ""
    object_types: list[str] = Field(default_factory=list)
    definition_state: DefinitionState = DefinitionState.STABLE
    definition_notes: list[str] = Field(default_factory=list)

    @field_validator("fixture_pack_id")
    @classmethod
    def _validate_fixture_pack_id(cls, value: str) -> str:
        return _validate_symbolic_name(value, "fixture_pack_id")

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        return _validate_relative_pack_path(value, "fixture_packs.path")

    @field_validator("object_types")
    @classmethod
    def _validate_object_types(cls, value: list[str]) -> list[str]:
        validated = [
            _validate_symbolic_name(item, "fixture_packs.object_types")
            for item in value
        ]
        _require_unique(validated, "fixture_packs.object_types")
        return validated


def _resolvable_vocabulary_errors(metadata: "DomainPackMetadata") -> list[str]:
    """A resolvable value's resolution_state and lookup_outcome leaves (including
    those of a resolvable object root) are enums whose values are exactly the
    shared controlled vocabularies (ALL-1283)."""

    from src.lib.domain_packs.resolvable_values import (
        LOOKUP_OUTCOME_KEY,
        LOOKUP_OUTCOMES,
        RESOLUTION_STATE_KEY,
        RESOLUTION_STATES,
    )

    vocabularies = {RESOLUTION_STATE_KEY: RESOLUTION_STATES, LOOKUP_OUTCOME_KEY: LOOKUP_OUTCOMES}
    enums = {item.enum_id: [value.value for value in item.values] for item in metadata.enum_definitions}
    models = {item.model_id: item for item in metadata.model_definitions}
    object_models = {item.object_type: item.model_ref for item in metadata.object_definitions}

    def display(field: "DomainPackFieldDefinition") -> Any:
        if field.metadata.get("display"):
            return field.metadata["display"]
        model_ref = field.model_ref or (
            object_models.get(field.object_type_ref) if field.object_type_ref else None
        )
        model = models.get(model_ref) if model_ref else None
        return model.metadata.get("display") if model is not None else None

    errors: list[str] = []
    for object_definition in metadata.object_definitions:
        by_path = {field.field_path: field for field in object_definition.fields}
        root_model = models.get(object_definition.model_ref) if object_definition.model_ref else None
        for field in object_definition.fields:
            parent_path, _, key = field.field_path.rpartition(".")
            if key not in vocabularies:
                continue
            # Only a resolvable value's own leaves: under a declared field, or
            # top-level leaves of an object whose root is declared resolvable.
            if parent_path:
                parent = by_path.get(parent_path)
                parent_display = display(parent) if parent is not None else None
            else:
                parent_display = root_model.metadata.get("display") if root_model is not None else None
            if not (isinstance(parent_display, dict) and parent_display.get("mention")):
                continue
            allowed = list(vocabularies[key])
            if field.field_type is not DomainPackFieldType.ENUM or enums.get(field.enum_ref or "") != allowed:
                errors.append(
                    f"object_definitions.{object_definition.object_type}.fields.{field.field_path} "
                    f"must be an enum field whose enum lists exactly {allowed}"
                )
    return errors


def _resolvable_validated_key_errors(metadata: "DomainPackMetadata") -> list[str]:
    """Each ``validated`` key of a declared resolvable value is a declared leaf of it."""

    from src.lib.domain_packs.resolvable_values import declared_resolvable_fields

    errors: list[str] = []
    for object_definition in metadata.object_definitions:
        declared_paths = {field.field_path for field in object_definition.fields}
        for field_path, spec in declared_resolvable_fields(metadata, object_definition.object_type).items():
            for key in spec.validated_keys:
                leaf = f"{field_path}.{key}" if field_path else key
                if leaf not in declared_paths:
                    errors.append(
                        f"object_definitions.{object_definition.object_type}: validated key "
                        f"'{key}' of '{field_path or '<object root>'}' is not a declared field ({leaf})"
                    )
    return errors


class DomainPackMetadata(DomainPackMetadataBaseModel):
    """Top-level metadata contract for a provider-neutral domain pack."""

    pack_id: str
    display_name: str = Field(min_length=1)
    version: str
    metadata_api_version: str
    description: str = ""
    status: DomainPackStatus = DomainPackStatus.ACTIVE
    schema_refs: list[SchemaRef] = Field(default_factory=list)
    enum_definitions: list[DomainPackEnumDefinition] = Field(default_factory=list)
    model_definitions: list[DomainPackModelDefinition] = Field(default_factory=list)
    object_definitions: list[DomainPackObjectDefinition] = Field(default_factory=list)
    fixture_packs: list[DomainPackFixturePackRef] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("pack_id")
    @classmethod
    def _validate_pack_id(cls, value: str) -> str:
        return _validate_pack_id(value, "pack_id")

    @field_validator("version", "metadata_api_version")
    @classmethod
    def _validate_versions(cls, value: str, info) -> str:
        return _validate_semver(value, info.field_name)

    @field_validator("metadata")
    @classmethod
    def _validate_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _validate_metadata_mapping(value)

    @model_validator(mode="after")
    def _validate_references(self) -> "DomainPackMetadata":
        enum_ids = [item.enum_id for item in self.enum_definitions]
        model_ids = [item.model_id for item in self.model_definitions]
        object_types = [item.object_type for item in self.object_definitions]
        fixture_pack_ids = [item.fixture_pack_id for item in self.fixture_packs]

        _require_unique([item.schema_id for item in self.schema_refs], "schema_refs")
        _require_unique(enum_ids, "enum_definitions")
        _require_unique(model_ids, "model_definitions")
        _require_unique(object_types, "object_definitions")
        _require_unique(fixture_pack_ids, "fixture_packs")

        enum_id_set = set(enum_ids)
        model_id_set = set(model_ids)
        object_type_set = set(object_types)
        errors: list[str] = []

        for object_definition in self.object_definitions:
            if (
                object_definition.model_ref is not None
                and object_definition.model_ref not in model_id_set
            ):
                errors.append(
                    f"object_definitions.{object_definition.object_type}.model_ref "
                    f"references unknown model '{object_definition.model_ref}'"
                )

            for field_definition in object_definition.fields:
                field_location = (
                    f"object_definitions.{object_definition.object_type}."
                    f"fields.{field_definition.field_path}"
                )
                if (
                    field_definition.enum_ref is not None
                    and field_definition.enum_ref not in enum_id_set
                ):
                    errors.append(
                        f"{field_location}.enum_ref references unknown enum "
                        f"'{field_definition.enum_ref}'"
                    )
                if (
                    field_definition.model_ref is not None
                    and field_definition.model_ref not in model_id_set
                ):
                    errors.append(
                        f"{field_location}.model_ref references unknown model "
                        f"'{field_definition.model_ref}'"
                    )
                if (
                    field_definition.object_type_ref is not None
                    and field_definition.object_type_ref not in object_type_set
                ):
                    errors.append(
                        f"{field_location}.object_type_ref references unknown object_type "
                        f"'{field_definition.object_type_ref}'"
                    )

        errors.extend(_resolvable_vocabulary_errors(self))
        errors.extend(_resolvable_validated_key_errors(self))
        errors.extend(_record_kind_family_errors(self))

        for fixture_pack in self.fixture_packs:
            for object_type in fixture_pack.object_types:
                if object_type not in object_type_set:
                    errors.append(
                        f"fixture_packs.{fixture_pack.fixture_pack_id}.object_types "
                        f"references unknown object_type '{object_type}'"
                    )

        if errors:
            raise ValueError("; ".join(errors))
        return self


class DomainFixture(DomainPackMetadataBaseModel):
    """One named envelope fixture bundled in a fixture pack."""

    name: str
    description: str = ""
    envelope: DomainEnvelope

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_symbolic_name(value, "fixtures.name")


class DomainFixturePack(DomainPackMetadataBaseModel):
    """Provider-neutral fixture pack with concrete domain envelope examples."""

    fixture_pack_id: str
    domain_pack_id: str
    fixtures_api_version: str
    display_name: str = Field(min_length=1)
    description: str = ""
    fixtures: list[DomainFixture] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("fixture_pack_id")
    @classmethod
    def _validate_fixture_pack_id(cls, value: str) -> str:
        return _validate_symbolic_name(value, "fixture_pack_id")

    @field_validator("domain_pack_id")
    @classmethod
    def _validate_domain_pack_id(cls, value: str) -> str:
        return _validate_pack_id(value, "domain_pack_id")

    @field_validator("fixtures_api_version")
    @classmethod
    def _validate_fixture_version(cls, value: str) -> str:
        return _validate_semver(value, "fixtures_api_version")

    @model_validator(mode="after")
    def _validate_fixture_envelopes(self) -> "DomainFixturePack":
        _require_unique([fixture.name for fixture in self.fixtures], "fixtures")

        errors: list[str] = []
        for fixture in self.fixtures:
            if fixture.envelope.domain_pack_id != self.domain_pack_id:
                errors.append(
                    f"fixtures.{fixture.name}.envelope.domain_pack_id "
                    f"'{fixture.envelope.domain_pack_id}' does not match fixture pack "
                    f"domain_pack_id '{self.domain_pack_id}'"
                )
        if errors:
            raise ValueError("; ".join(errors))
        return self


__all__ = [
    "DomainFixture",
    "DomainFixturePack",
    "DomainPackEnumDefinition",
    "DomainPackEnumValue",
    "DomainPackFieldDefinition",
    "DomainPackFieldType",
    "DomainPackFixturePackRef",
    "DomainPackMetadata",
    "DomainPackModelDefinition",
    "DomainPackObjectDefinition",
    "DomainPackStatus",
    "DomainPackActiveValidatorBinding",
    "DomainPackActiveRoutedValidatorBinding",
    "DomainPackValidatorGroupScope",
    "DomainPackUnderDevelopmentValidatorBinding",
    "DomainPackUnderDevelopmentRoutedValidatorBinding",
    "DomainPackValidatorAgentRef",
    "DomainPackValidatorAppliesTo",
    "DomainPackValidatorBindings",
    "DomainPackValidatorBatchConfig",
    "DomainPackValidatorCuratorOverride",
    "DomainPackInputSelector",
]
