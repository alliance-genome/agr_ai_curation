"""Shared contracts for package-owned domain validator agent results."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Literal, Optional, get_args, get_origin

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictStr,
    field_validator,
    model_validator,
)

DomainValidatorStatus = Literal["resolved", "unresolved"]


class DomainValidatorBaseModel(BaseModel):
    """Strict base model for validator result contracts."""

    model_config = ConfigDict(extra="forbid")


class ValidatorOutputProjection(DomainValidatorBaseModel):
    """Package-owned row projection contract for typed validator results."""

    row_list_field: StrictStr = Field(
        description="Result field containing the canonical projected rows"
    )
    identity_fields: tuple[StrictStr, ...] = Field(
        min_length=1,
        description="Ordered row fields used to derive stable object identities",
    )
    label_fields: tuple[StrictStr, ...] = Field(
        default=(),
        description="Ordered row or inherited fields used for display labels",
    )
    inherited_parent_fields: tuple[StrictStr, ...] = Field(
        default=(),
        description="Top-level result fields copied into each projected row",
    )

    @field_validator("row_list_field")
    @classmethod
    def _validate_row_list_field(cls, value: str) -> str:
        if not value or value != value.strip() or not value.isidentifier():
            raise ValueError("row_list_field must be a non-empty field name")
        return value

    @field_validator("identity_fields", "label_fields", "inherited_parent_fields")
    @classmethod
    def _validate_projection_fields(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(
            not field or field != field.strip() or not field.isidentifier()
            for field in value
        ):
            raise ValueError("projection entries must be non-empty field names")
        if len(set(value)) != len(value):
            raise ValueError("projection entries must be unique")
        return value


@dataclass(frozen=True)
class ValidatorPacketCandidateList:
    """Package-owned extra candidate list trimmed in compact review packets."""

    field_name: str
    identity_fields: tuple[str, ...]
    duplicates_top_level: bool = True
    omits_excluded: bool = False


@dataclass(frozen=True)
class ValidatorPacketComponentList:
    """Package-owned component validation list trimmed in compact review packets."""

    field_name: str
    status_field: str = "status"
    candidates_field: str = "candidates"
    resolved_values_field: str = "resolved_values"
    resolved_identity_fields: tuple[str, ...] = ()
    component_key_field: str | None = None
    resolved_identity_fields_by_key: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class ValidatorPacketContract:
    """Optional package-owned rules for trimming validator candidates in review packets."""

    candidate_lists: tuple[ValidatorPacketCandidateList, ...] = ()
    component_lists: tuple[ValidatorPacketComponentList, ...] = ()
    candidate_label_fields: tuple[str, ...] = ()
    candidate_detail_fields: tuple[str, ...] = ()


def _list_element_type(annotation: Any) -> Any:
    if get_origin(annotation) is list:
        args = get_args(annotation)
        return args[0] if len(args) == 1 else None
    return None


def _require_identifier(value: object, label: str) -> None:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or not value.isidentifier()
    ):
        raise ValueError(f"{label} must be a non-empty valid identifier")


def _validate_packet_contract(cls: type["DomainValidatorResultBase"]) -> None:
    contract = cls.__packet_contract__
    if not isinstance(contract, ValidatorPacketContract):
        raise TypeError(
            f"{cls.__name__}.__packet_contract__ must be a ValidatorPacketContract"
        )
    base_fields = set(DomainValidatorResultBase.model_fields)
    seen_fields: set[str] = set()
    for spec in contract.candidate_lists:
        _require_identifier(spec.field_name, "candidate_lists.field_name")
        if spec.field_name in base_fields:
            raise ValueError(
                f"{cls.__name__} packet contract field '{spec.field_name}' "
                "must be a validator-specific field"
            )
        if spec.field_name in seen_fields:
            raise ValueError(
                f"{cls.__name__} packet contract declares duplicate field "
                f"'{spec.field_name}'"
            )
        seen_fields.add(spec.field_name)
        field_info = cls.model_fields.get(spec.field_name)
        if field_info is None or get_origin(field_info.annotation) is not list:
            raise ValueError(
                f"{cls.__name__} packet contract field '{spec.field_name}' "
                "must name a list field"
            )
        if not spec.identity_fields:
            raise ValueError(
                f"{cls.__name__} packet contract field '{spec.field_name}' "
                "requires identity_fields"
            )
        for id_field in spec.identity_fields:
            _require_identifier(id_field, "candidate_lists.identity_fields")
        if len(set(spec.identity_fields)) != len(spec.identity_fields):
            raise ValueError(
                f"{cls.__name__} packet contract identity_fields for "
                f"'{spec.field_name}' must be unique"
            )
        element_type = _list_element_type(field_info.annotation)
        if isinstance(element_type, type) and issubclass(element_type, BaseModel):
            unknown = sorted(set(spec.identity_fields) - set(element_type.model_fields))
            if unknown:
                raise ValueError(
                    f"{cls.__name__} packet contract identity_fields for "
                    f"'{spec.field_name}' are not declared by "
                    f"{element_type.__name__}: {', '.join(unknown)}"
                )
    for spec in contract.component_lists:
        for attr in (
            "field_name",
            "status_field",
            "candidates_field",
            "resolved_values_field",
        ):
            _require_identifier(getattr(spec, attr), f"component_lists.{attr}")
        for id_field in spec.resolved_identity_fields:
            _require_identifier(id_field, "component_lists.resolved_identity_fields")
        if len(set(spec.resolved_identity_fields)) != len(spec.resolved_identity_fields):
            raise ValueError(
                f"{cls.__name__} packet contract resolved_identity_fields for "
                f"'{spec.field_name}' must be unique"
            )
        if spec.component_key_field is not None:
            _require_identifier(spec.component_key_field, "component_lists.component_key_field")
        if spec.resolved_identity_fields_by_key and spec.component_key_field is None:
            raise ValueError(
                f"{cls.__name__} packet contract resolved_identity_fields_by_key for "
                f"'{spec.field_name}' requires component_key_field"
            )
        seen_keys: set[str] = set()
        for comp_key, id_fields in spec.resolved_identity_fields_by_key:
            if not isinstance(comp_key, str) or not comp_key or comp_key != comp_key.strip():
                raise ValueError("component_lists.resolved_identity_fields_by_key keys must be non-empty strings")
            if comp_key in seen_keys:
                raise ValueError(
                    f"{cls.__name__} packet contract duplicate component key '{comp_key}' "
                    f"in '{spec.field_name}'"
                )
            seen_keys.add(comp_key)
            if not id_fields:
                raise ValueError(
                    f"{cls.__name__} packet contract component key '{comp_key}' "
                    f"in '{spec.field_name}' requires identity fields"
                )
            for id_field in id_fields:
                _require_identifier(id_field, "component_lists.resolved_identity_fields_by_key")
            if len(set(id_fields)) != len(id_fields):
                raise ValueError(
                    f"{cls.__name__} packet contract identity fields for component key "
                    f"'{comp_key}' in '{spec.field_name}' must be unique"
                )
        if spec.field_name in base_fields:
            raise ValueError(
                f"{cls.__name__} packet contract field '{spec.field_name}' "
                "must be a validator-specific field"
            )
        if spec.field_name in seen_fields:
            raise ValueError(
                f"{cls.__name__} packet contract declares duplicate field "
                f"'{spec.field_name}'"
            )
        seen_fields.add(spec.field_name)
        field_info = cls.model_fields.get(spec.field_name)
        if field_info is None or get_origin(field_info.annotation) is not list:
            raise ValueError(
                f"{cls.__name__} packet contract field '{spec.field_name}' "
                "must name a list field"
            )
        element_type = _list_element_type(field_info.annotation)
        if isinstance(element_type, type) and issubclass(element_type, BaseModel):
            required = {
                spec.status_field,
                spec.candidates_field,
                spec.resolved_values_field,
            }
            if spec.component_key_field is not None:
                required.add(spec.component_key_field)
            unknown = sorted(required - set(element_type.model_fields))
            if unknown:
                raise ValueError(
                    f"{cls.__name__} packet contract component fields for "
                    f"'{spec.field_name}' are not declared by "
                    f"{element_type.__name__}: {', '.join(unknown)}"
                )
    for group_name in ("candidate_label_fields", "candidate_detail_fields"):
        values = getattr(contract, group_name)
        for name in values:
            _require_identifier(name, group_name)
        if len(set(values)) != len(values):
            raise ValueError(
                f"{cls.__name__} packet contract {group_name} must be unique"
            )


class ValidatorAgentRef(DomainValidatorBaseModel):
    """Package-scoped validator agent identity."""

    package_id: StrictStr = Field(
        description="Owning package ID for the validator agent"
    )
    agent_id: StrictStr = Field(description="Package-local validator agent ID")


class ValidationTarget(DomainValidatorBaseModel):
    """Domain-envelope target inspected by a validator binding."""

    domain_pack_id: StrictStr = Field(description="Domain pack that owns the target")
    object_type: Optional[StrictStr] = Field(
        default=None, description="Target object type"
    )
    object_id: Optional[StrictStr] = Field(default=None, description="Target object ID")
    object_role: Optional[StrictStr] = Field(
        default=None, description="Target object role"
    )
    field_path: Optional[StrictStr] = Field(
        default=None, description="Target field path"
    )
    expected_fields: list[StrictStr] = Field(
        default_factory=list,
        description="Result fields the binding expected the validator to resolve",
    )
    optional_fields: Optional[list[StrictStr]] = Field(
        default=None,
        description="Result fields to fill only when the lookup confirms them; never required",
    )
    input_values: dict[str, Any] = Field(
        default_factory=dict,
        description="Binding input values supplied to the validator",
    )


class DomainValidationRequest(DomainValidatorBaseModel):
    """Dispatcher request built from one domain-pack validator binding match."""

    validation_guidance: Optional[StrictStr] = Field(
        default=None,
        description="Short extractor-authored advisory context for this target, not evidence or a validation decision",
    )
    request_id: StrictStr = Field(description="Stable request identity")
    validator_binding_id: StrictStr = Field(
        description="Domain-pack validator binding ID"
    )
    validator_agent: ValidatorAgentRef = Field(description="Agent that should validate")
    target: ValidationTarget = Field(
        description="Domain-envelope target being validated"
    )
    selected_inputs: dict[str, Any] = Field(
        default_factory=dict,
        description="Resolved scalar selector values keyed by binding input name",
    )
    input_selectors: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Selector declarations that produced selected_inputs",
    )
    evidence: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Evidence records deterministically attached to the target",
    )
    expected_result_fields: dict[str, Any] = Field(
        default_factory=dict,
        description="Domain-pack result fields expected from the validator",
    )
    optional_result_fields: Optional[dict[str, Any]] = Field(
        default=None,
        description="Domain-pack result fields written only when the validator returns them",
    )


class ValidatorCandidate(DomainValidatorBaseModel):
    """One candidate surfaced during validator lookup or disambiguation."""

    value: StrictStr = Field(description="Candidate identifier or canonical value")
    label: Optional[StrictStr] = Field(default=None, description="Curator-facing label")
    object_type: Optional[StrictStr] = Field(
        default=None, description="Candidate object type"
    )
    score: Optional[float] = Field(
        default=None, ge=0.0, le=1.0, description="Confidence score"
    )
    matched_fields: dict[str, Any] = Field(
        default_factory=dict,
        description="Fields from the candidate that matched the target",
    )
    details: dict[str, Any] = Field(
        default_factory=dict,
        description="Provider-owned candidate diagnostics",
    )


class CandidateSearchSummary(DomainValidatorBaseModel):
    """Bounded retrieval and assessment for a single validator request."""

    discovered_count: int = Field(ge=0, description="Distinct displayed candidates plus conservative undisplayed counts from unsuperseded capped scopes")
    displayed_count: int = Field(ge=0, description="Distinct candidate identifiers returned across allele attempts for this request")
    assessed_count: int = Field(ge=0, description="Distinct allele candidate identifiers with an explicit scientific assessment")
    retained_count: int = Field(ge=0, description="Distinct candidate identifiers selected or judged plausible")
    resolved_count: int = Field(ge=0, description="Distinct selected identifiers in a resolved scientific decision")
    search_incomplete: bool = Field(description="Discovery was bounded, failed, or returned rows lack assessments")

    @model_validator(mode="after")
    def check_accounting(self):
        if not (self.resolved_count <= self.retained_count <= self.assessed_count
                <= self.displayed_count <= self.discovered_count):
            raise ValueError("Candidate counts must follow discovery, display, assessment, retention and resolution")
        if self.assessed_count < self.discovered_count and not self.search_incomplete:
            raise ValueError("Search is incomplete while discovered rows remain unassessed")
        return self


class ValidatorLookupAttempt(DomainValidatorBaseModel):
    """One lookup attempted while resolving a validator target."""

    provider: StrictStr = Field(description="Lookup provider or data source")
    method: StrictStr = Field(description="Lookup method or endpoint")
    query: dict[str, Any] = Field(description="Lookup query payload")
    coverage: Optional[dict[str, Any]] = Field(
        default=None,
        description="Provider-returned discovery/display limits and truncation facts; copy from the lookup, never infer totals",
    )
    result_count: int = Field(
        default=0, ge=0, description="Number of returned candidates"
    )
    outcome: Literal[
        "success",
        "not_found",
        "ambiguous",
        "conflict",
        "blocked",
        "error",
    ] = Field(description="Outcome for this lookup attempt")
    message: Optional[StrictStr] = Field(
        default=None,
        description="Short curator- or developer-facing lookup note",
    )


class ValidatorFieldResolution(DomainValidatorBaseModel):
    """A composite validator's decision for one of the values it validated.

    Keyed in ``DomainValidatorResultBase.field_resolutions`` by an
    expected-result field or by the payload path of the resolvable value the
    decision covers (ALL-1299). ``lookup_outcome`` is a value of the shared
    ``LookupOutcome`` vocabulary: ``matched`` exactly when resolved.
    """

    status: DomainValidatorStatus = Field(description="Decision for this value")
    resolved_values: dict[str, Any] = Field(
        default_factory=dict,
        description="Resolved values for this value, keyed by binding expected-result field",
    )
    lookup_outcome: StrictStr = Field(description="Lookup outcome for this value")
    explanation: Optional[StrictStr] = Field(
        default=None, description="Validator explanation for this value",
    )
    curator_message: Optional[StrictStr] = Field(
        default=None, description="Curator-facing message for this value",
    )

    @model_validator(mode="after")
    def _validate_outcome(self) -> "ValidatorFieldResolution":
        from src.lib.domain_packs.resolvable_values import (
            LOOKUP_OUTCOMES,
            OUTCOME_MATCHED,
            STORED_UNRESOLVED_OUTCOMES,
        )

        if self.lookup_outcome not in LOOKUP_OUTCOMES:
            raise ValueError(
                f"lookup_outcome must be one of {LOOKUP_OUTCOMES}, got {self.lookup_outcome!r}"
            )
        if self.status == "resolved" and self.lookup_outcome != OUTCOME_MATCHED:
            raise ValueError("a resolved field resolution has lookup_outcome 'matched'")
        if self.status == "unresolved":
            if self.lookup_outcome not in STORED_UNRESOLVED_OUTCOMES:
                raise ValueError(
                    "an unresolved field resolution has a lookup_outcome in "
                    f"{STORED_UNRESOLVED_OUTCOMES}, got {self.lookup_outcome!r}"
                )
            if self.resolved_values:
                raise ValueError("an unresolved field resolution carries no resolved_values")
        return self


class DomainValidatorResultBase(DomainValidatorBaseModel):
    """Dispatcher-required base shape for agent-backed domain validators."""

    __packet_contract__: ClassVar[ValidatorPacketContract] = ValidatorPacketContract()

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        _validate_packet_contract(cls)

    # Set only by the program-owned compact assembler, never accepted from JSON.
    # Composite completeness concerns the values actually decided, not absent
    # components whose possible destination fields also appear in the binding.
    _assembled_field_completeness: bool = PrivateAttr(default=False)
    _execution_failure: str | None = PrivateAttr(default=None)
    _raw_output: dict | None = PrivateAttr(default=None)
    _history_ref: dict[str, Any] | None = PrivateAttr(default=None)

    status: DomainValidatorStatus = Field(
        description="Validator decision for the target; active validators only return resolved or unresolved",
    )
    request_id: StrictStr = Field(description="Validator request identity")
    validator_binding_id: StrictStr = Field(
        description="Domain-pack validator binding ID"
    )
    validator_agent: ValidatorAgentRef = Field(
        description="Agent that produced this result"
    )
    target: ValidationTarget = Field(
        description="Domain-envelope target being validated"
    )
    resolved_values: dict[str, Any] = Field(
        description="Resolved scalar values keyed by binding expected-result field",
    )
    resolved_objects: list[dict[str, Any]] = Field(
        description="Resolved provider objects or facts returned by the validator",
    )
    missing_expected_fields: list[StrictStr] = Field(
        description="Expected result fields that could not be resolved",
    )
    candidates: list[ValidatorCandidate] = Field(
        description="Ambiguous or alternate candidates considered by the validator",
    )
    lookup_attempts: list[ValidatorLookupAttempt] = Field(
        description="Lookup attempts performed while resolving the target",
    )
    curator_message: Optional[StrictStr] = Field(
        description="Concise curator-facing result message",
    )
    explanation: StrictStr = Field(
        description="Validator reasoning and decision explanation"
    )
    unresolved_questions: list[StrictStr] = Field(
        default_factory=list,
        description=(
            "Optional follow-up questions, notes or qualifications preserved for the caller's judgment about further investigation "
            "or redispatch; questions alone do not change status or output completeness."
        ),
    )
    field_resolutions: dict[str, ValidatorFieldResolution] = Field(
        default_factory=dict,
        description=(
            "Per-value decisions of a composite validator, keyed by expected-result "
            "field or resolvable-value payload path; values not listed are not written"
        ),
    )

    output_issues: list[StrictStr] = Field(
        default_factory=list,
        description="Structural output problems; separate from the validator scientific judgment",
    )

    @property
    def is_complete(self) -> bool:
        return not self.output_issues

    @property
    def is_resolved(self) -> bool:
        return self.status == "resolved" and self.is_complete

    @field_validator("status", mode="before")
    @classmethod
    def _reject_metadata_only_statuses(cls, value: object) -> object:
        if value == "under_development":
            raise ValueError(
                "under_development is metadata-only and is not a validator result status"
            )
        return value


def is_domain_validator_result_schema(schema: object) -> bool:
    """Return whether ``schema`` inherits from ``DomainValidatorResultBase``."""

    return (
        isinstance(schema, type)
        and issubclass(schema, BaseModel)
        and issubclass(schema, DomainValidatorResultBase)
    )
