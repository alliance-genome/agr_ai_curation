"""Per-domain builder tools for the phenotype extractor (Phase 3 envelope -> builder migration).

Thin domain adapter over the project-agnostic ``ExtractionBuilderWorkspace`` engine and the
shared ``finalize_builder_extraction`` orchestration. Mirrors ``gene_builder_tools.py`` but adapted
to the phenotype ``PhenotypeAnnotation`` curatable_unit target:

  * The candidate stages a free-text phenotype statement, the phenotype term as the paper words it
    (plus any term ID/name the extractor proposes), the subject as the paper names it (plus a
    proposed identifier), source mentions, and evidence_record_ids.
  * NO controlled fields resolved at extraction: the active ``phenotype_term_ontology_validator``
    resolves the staged term. A value that does not match is
    still staged, unresolved, for the validators to decide (ALL-1283).
  * NO mirror/projection fields (the subject IS the canonical subject; no
    ``materializes_to_field_paths``).

Tool names match the phenotype extractor prompt/agent: ``stage_phenotype_observation``,
``patch_phenotype_observation``, ``discard_phenotype_observation``,
``list_staged_phenotype_observations``, ``finalize_phenotype_extraction``.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, List, Mapping, Optional, Sequence

from agr_ai_curation_runtime.function_tools import function_tool
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

from agr_ai_curation_runtime.agr_lookup import (
    LOOKUP_STATUS_BLOCKED,
    LOOKUP_STATUS_SUCCESS,
    attempt_query as _attempt_query,
)
from agr_ai_curation_runtime.extraction_builder import (
    CANDIDATE_STATUS_VALID,
    ExtractionBuilderError,
    get_active_extraction_builder_workspace,
)
from agr_ai_curation_runtime.evidence_workspace import get_active_evidence_records_snapshot
from agr_ai_curation_runtime.extraction_trace_events import write_extraction_trace_event

from agr_ai_curation_alliance.domain_packs.phenotype import (
    PHENOTYPE_DOMAIN_PACK_ID,
    PHENOTYPE_MATERIALIZER_ID,
    PHENOTYPE_OBJECT_TYPE,
    materialize_phenotype_builder_state,
)

# Shared result/builder-summary helpers live in the sibling agr_curation module.
from .agr_curation import (
    AgrQueryResult,
    _builder_finalization_summary,
    _builder_summary,
    _builder_candidate_list,
    _search_builder_candidates,
    _ok,
    get_builder_patch_max_updates,
    patch_update_argument,
    patch_updates_for_trace,
    validate_builder_patch_updates,
)
from .builder_finalization import finalize_builder_extraction
from .builder_rationale import document_rationale_arg, normalize_rationale
from .builder_subject_type import SUBJECT_TYPE_DESCRIPTION, SubjectType, subject_type_issue


# Patch field paths that map staging-input names to phenotype candidate staged-field names.
_PHENOTYPE_PATCH_FIELD_PATHS = frozenset(
    {
        "validation_guidance",
        "rationale",
        "phenotype_annotation_object",
        "subject_identifier",
        "subject_label",
        "subject_type",
        "subject_taxon",
        "term_mention",
        "term_curie",
        "data_provider",
        "term_taxon_id",
        "negated",
        "source_mentions",
        "evidence_record_ids",
        "condition_relations",
    }
)


class _StrictToolModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


_CONDITION_TERM_COMPONENTS = (
    "condition_class",
    "condition_id",
    "condition_chemical",
    "condition_taxon",
)


class ExperimentalConditionInput(_StrictToolModel):
    """One experimental condition the extractor read from the paper.

    Each condition part (class, specific condition, chemical, taxon) is staged with its paper
    wording in ``<part>_mention``; ``<part>_curie`` holds only an ID the paper itself prints, as
    a proposal the condition validator checks. The validator searches for every part. A part
    with a CURIE but no paper wording is rejected. Every field is optional and sparse — stage only what the paper
    explicitly states. The condition carries no quote text: the validator reads the annotation's
    evidence_record_ids (the spans the condition was read from) per the evidence contract.
    """

    condition_class_mention: Optional[StrictStr] = Field(
        default=None,
        description="The kind of experimental variable as the paper words it (for example 'chemical treatment').",
    )
    condition_class_curie: Optional[StrictStr] = Field(
        default=None,
        description="The ZECO class ID, only when the paper prints it; a validator checks it.",
    )
    condition_id_mention: Optional[StrictStr] = Field(
        default=None,
        description="The specific condition as the paper words it, when stated.",
    )
    condition_id_curie: Optional[StrictStr] = Field(
        default=None,
        description="The ZECO/XCO ID of the specific condition, only when the paper prints it; a validator checks it.",
    )
    condition_chemical_mention: Optional[StrictStr] = Field(
        default=None,
        description="The chemical as the paper names it, when a chemical treatment is stated.",
    )
    condition_chemical_curie: Optional[StrictStr] = Field(
        default=None,
        description="The chemical's ChEBI ID, only when the paper prints it; a validator checks it.",
    )
    condition_taxon_mention: Optional[StrictStr] = Field(
        default=None,
        description="The organism as the paper names it, only when the condition involves a distinct organism.",
    )
    condition_taxon_curie: Optional[StrictStr] = Field(
        default=None,
        description="The organism's NCBITaxon ID, only when the paper prints it; a validator checks it.",
    )
    condition_free_text: Optional[StrictStr] = None
    condition_summary: Optional[StrictStr] = None

    @model_validator(mode="after")
    def _curie_needs_paper_wording(self) -> "ExperimentalConditionInput":
        for component in _CONDITION_TERM_COMPONENTS:
            curie = getattr(self, f"{component}_curie")
            mention = getattr(self, f"{component}_mention")
            if curie is not None and curie.strip() and not (mention and mention.strip()):
                raise ValueError(
                    f"{component}_curie needs {component}_mention, the paper's wording for it"
                )
        return self


class ConditionRelationInput(_StrictToolModel):
    """One ConditionRelation: a relation type plus its experimental conditions."""

    condition_relation_type: StrictStr
    conditions: List[ExperimentalConditionInput] = Field(min_length=1)

    @field_validator("condition_relation_type")
    @classmethod
    def _non_empty_relation_type(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("condition_relation_type must be non-empty")
        return cleaned


# Species context comes from agr_species_context_lookup, never from the paper's species name: the
# phenotype term check needs the data provider and the NCBITaxon ID together to pick the ontology.
_SPECIES_TOOL_INSTRUCTION = (
    "Call agr_species_context_lookup with the species and stage the taxon ID and data provider it returns."
)
_NCBI_TAXON_CURIE = re.compile(r"^NCBITaxon:[0-9]+$")
_SPECIES_CONTEXT_FIELD_DESCRIPTIONS = {
    "data_provider": (
        "The Alliance data provider agr_species_context_lookup returned for the paper's species "
        "(for example WB or MGI). Staged together with term_taxon_id."
    ),
    "term_taxon_id": (
        "The NCBITaxon ID (for example NCBITaxon:6239) agr_species_context_lookup returned for the "
        "paper's species; never a species name. Staged together with data_provider."
    ),
    "subject_taxon": (
        "The subject's NCBITaxon ID from agr_species_context_lookup (for example NCBITaxon:6239); "
        "never a species name. Staged with data_provider and term_taxon_id."
    ),
}


def _species_context_issue(fields: Mapping[str, Any]) -> Optional[str]:
    """Why the staged species context is not the species tool's complete answer, or None.

    Staging no species context is allowed (the paper names no species). Otherwise the
    data provider and the term taxon ID are staged together, a staged subject carries its
    taxon too, and every taxon is an NCBITaxon ID.
    """

    def staged(name: str) -> Optional[str]:
        value = fields.get(name)
        return value.strip() if isinstance(value, str) and value.strip() else None

    context = {name: staged(name) for name in ("data_provider", "term_taxon_id", "subject_taxon")}
    if not any(context.values()):
        return None
    for name in ("term_taxon_id", "subject_taxon"):
        value = context[name]
        if value is not None and not _NCBI_TAXON_CURIE.match(value):
            return f"{name} {value!r} is not an NCBITaxon ID. {_SPECIES_TOOL_INSTRUCTION}"
    required = ["data_provider", "term_taxon_id"]
    if staged("subject_label"):
        required.append("subject_taxon")
    missing = [name for name in required if context[name] is None]
    if missing:
        return f"Species context is incomplete: {', '.join(missing)} missing. {_SPECIES_TOOL_INSTRUCTION}"
    return None


class PhenotypeStageInput(_StrictToolModel):
    validation_guidance: Optional[StrictStr] = Field(
        default=None,
        description="One short advisory sentence conveying relevant configured validation rules and evidence-backed context for this finding; not source evidence or a resolved identity",
    )
    pending_ref_id: StrictStr
    phenotype_annotation_object: StrictStr
    rationale: StrictStr
    evidence_record_ids: List[StrictStr] = Field(min_length=1)
    source_mentions: List[StrictStr] = Field(
        min_length=1,
        description=(
            "Exact short paper phrases that name or anchor this finding; "
            "validators use them for lookup and disambiguation context, while "
            "verified quote/provenance stays in evidence_record_ids."
        ),
    )
    term_mention: StrictStr = Field(
        description=(
            "The phenotype term as the paper words it. It is kept as the paper wording and "
            "staged even when no ontology term matches; the phenotype ontology validator "
            "searches for the term."
        ),
    )
    subject_identifier: Optional[StrictStr] = Field(
        default=None,
        description="The subject's identifier, only when the paper itself prints it; the subject validator checks it.",
    )
    subject_label: Optional[StrictStr] = Field(
        default=None,
        description=(
            "The subject (gene, allele, or model) as the paper names it. Required whenever "
            "any subject detail is staged."
        ),
    )
    subject_type: Optional[SubjectType] = Field(default=None, description=SUBJECT_TYPE_DESCRIPTION)
    subject_taxon: Optional[StrictStr] = Field(
        default=None,
        description=_SPECIES_CONTEXT_FIELD_DESCRIPTIONS["subject_taxon"],
    )
    term_curie: Optional[StrictStr] = Field(
        default=None,
        description="The phenotype term's ontology ID, only when the paper itself prints it; a validator checks it.",
    )
    data_provider: Optional[StrictStr] = Field(
        default=None,
        description=_SPECIES_CONTEXT_FIELD_DESCRIPTIONS["data_provider"],
    )
    term_taxon_id: Optional[StrictStr] = Field(
        default=None,
        description=_SPECIES_CONTEXT_FIELD_DESCRIPTIONS["term_taxon_id"],
    )
    # Nested experimental conditions. Each ConditionRelation carries a relation type plus its
    # grounded ExperimentalCondition components; the engine fans out per condition and the composite
    # validator decides each one. Optional + sparse — staged only when the paper explicitly states
    # experimental conditions.
    condition_relations: List[ConditionRelationInput] = Field(
        default_factory=list
    )
    negated: Optional[StrictBool] = None

    @field_validator("pending_ref_id", "phenotype_annotation_object", "term_mention")
    @classmethod
    def _non_empty_string(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("value must be non-empty")
        return cleaned

    @model_validator(mode="after")
    def _subject_needs_paper_wording(self) -> "PhenotypeStageInput":
        issue = _subject_wording_issue(self.model_dump())
        if issue is not None:
            raise ValueError(issue)
        return self

    @model_validator(mode="after")
    def _species_context_from_the_species_tool(self) -> "PhenotypeStageInput":
        issue = _species_context_issue(self.model_dump())
        if issue is not None:
            raise ValueError(issue)
        return self

    @field_validator("rationale")
    @classmethod
    def _valid_rationale(cls, value: str) -> str:
        return normalize_rationale(value)

    @field_validator("source_mentions")
    @classmethod
    def _non_empty_mentions(cls, value: List[str]) -> List[str]:
        cleaned = [str(item).strip() for item in value if str(item).strip()]
        if not cleaned:
            raise ValueError("source_mentions must contain at least one non-empty value")
        return cleaned


_SUBJECT_DETAIL_FIELDS = ("subject_identifier", "subject_type", "subject_taxon")


def _subject_wording_issue(fields: Mapping[str, Any]) -> Optional[str]:
    """Why staged subject details lack the subject's paper wording, or None."""

    label = fields.get("subject_label")
    if isinstance(label, str) and label.strip():
        return None
    staged = [
        name
        for name in _SUBJECT_DETAIL_FIELDS
        if isinstance(fields.get(name), str) and fields[name].strip()
    ]
    if not staged:
        return None
    return f"{', '.join(staged)} need subject_label, the subject as the paper names it"


class PhenotypePatchUpdateInput(_StrictToolModel):
    field_path: StrictStr
    string_value: Optional[StrictStr] = None
    bool_value: Optional[StrictBool] = None
    string_list_value: Optional[List[StrictStr]] = Field(default=None)
    # Nested ConditionRelation patch payload (only used when field_path == condition_relations).
    condition_relations_value: Optional[List[ConditionRelationInput]] = Field(
        default=None
    )

    @field_validator("field_path")
    @classmethod
    def _known_field_path(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned not in _PHENOTYPE_PATCH_FIELD_PATHS:
            raise ValueError(f"field_path must be one of {sorted(_PHENOTYPE_PATCH_FIELD_PATHS)}")
        return cleaned

    @model_validator(mode="after")
    def _subject_type_is_a_route(self) -> "PhenotypePatchUpdateInput":
        if self.field_path == "subject_type":
            issue = subject_type_issue(self.string_value)
            if issue is not None:
                raise ValueError(issue)
        return self


class PhenotypePatchInput(_StrictToolModel):
    candidate_id: StrictStr
    pending_ref_id: StrictStr
    updates: List[PhenotypePatchUpdateInput] = Field(min_length=1)

    @field_validator("updates")
    @classmethod
    def _bounded_updates(
        cls, value: List[PhenotypePatchUpdateInput]
    ) -> List[PhenotypePatchUpdateInput]:
        return list(validate_builder_patch_updates(value))


class PhenotypeDiscardInput(_StrictToolModel):
    candidate_id: StrictStr
    reason: Optional[StrictStr] = None


class PhenotypeListInput(_StrictToolModel):
    include_discarded: bool
    limit: int = Field(default=50, ge=0)
    offset: int = Field(default=0, ge=0)


class PhenotypeFindInput(_StrictToolModel):
    field_value_contains: Optional[StrictStr] = None
    pending_ref_id: Optional[StrictStr] = None
    evidence_record_id: Optional[StrictStr] = None
    candidate_id: Optional[StrictStr] = None
    has_validation_errors: Optional[StrictBool] = None
    include_discarded: bool = False
    limit: int = Field(default=50, ge=0)
    offset: int = Field(default=0, ge=0)


class PhenotypeFinalizeInput(_StrictToolModel):
    candidate_ids: List[StrictStr]


def _emit_phenotype_builder_event(
    event_type: str,
    *,
    action: str,
    input_summary: Any = None,
    output_summary: Any = None,
    validation: Optional[Mapping[str, Any]] = None,
    tool_call_id: Optional[str] = None,
) -> None:
    workspace = None
    try:
        workspace = get_active_extraction_builder_workspace()
    except RuntimeError:
        pass
    write_extraction_trace_event(
        event_type=event_type,
        trace_id=getattr(workspace, "run_id", None),
        tool_call_id=tool_call_id,
        domain_pack_id=PHENOTYPE_DOMAIN_PACK_ID,
        input_summary=input_summary,
        output_summary=output_summary,
        validation=validation,
        metadata={
            "action": action,
            "builder_run_id": getattr(workspace, "run_id", None),
            "object_type": PHENOTYPE_OBJECT_TYPE,
        },
    )


def _model_validation_issues(exc: ValidationError) -> List[dict[str, Any]]:
    return [
        {
            "field_path": ".".join(str(part) for part in error.get("loc", ())),
            "reason": str(error.get("type") or "invalid"),
            "message": str(error.get("msg") or "Invalid value"),
        }
        for error in exc.errors()
    ]


def _phenotype_validation_result(
    *,
    message: str,
    issues: Sequence[Mapping[str, Any]],
    method: str,
    attempted_query: Optional[dict[str, Any]] = None,
) -> AgrQueryResult:
    issue_list = [dict(issue) for issue in issues]
    _emit_phenotype_builder_event(
        "phenotype_builder.validation_failed",
        action=method,
        input_summary=attempted_query,
        output_summary={"message": message, "validation_issues": issue_list},
        validation={"status": "failed", "issues": issue_list},
    )
    return AgrQueryResult(
        status="error",
        data={"validation_issues": issue_list},
        count=len(issue_list),
        message=message,
        lookup_status=LOOKUP_STATUS_BLOCKED,
        failure_classification="validation_failed",
        explanation=message,
    )


def _staged_condition_relations(
    condition_relations: Sequence[ConditionRelationInput],
) -> List[dict[str, Any]]:
    """Serialize nested ConditionRelation inputs into staged-field dicts.

    Drops empty leaves so a condition carries only the components the paper stated. A relation with
    no resolvable conditions is dropped entirely. The structure mirrors the materialized annotation
    shape (condition_relation_type.name + conditions[].condition_*); materialization re-reads these
    to build the concrete nested payload.
    """

    staged: List[dict[str, Any]] = []
    for relation in condition_relations:
        relation_type = relation.condition_relation_type.strip()
        conditions: List[dict[str, Any]] = []
        for condition in relation.conditions:
            component: dict[str, Any] = {}
            for field_name in (
                *(
                    f"{part}_{suffix}"
                    for part in _CONDITION_TERM_COMPONENTS
                    for suffix in ("mention", "curie")
                ),
                "condition_free_text",
                "condition_summary",
            ):
                value = getattr(condition, field_name)
                if value is not None and value.strip():
                    component[field_name] = value.strip()
            if component:
                conditions.append(component)
        if relation_type and conditions:
            staged.append(
                {
                    "condition_relation_type": relation_type,
                    "conditions": conditions,
                }
            )
    return staged


def _stage_payload_from_phenotype_input(stage_input: PhenotypeStageInput) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "domain_pack_id": PHENOTYPE_DOMAIN_PACK_ID,
        "object_type": PHENOTYPE_OBJECT_TYPE,
        "pending_ref_id": stage_input.pending_ref_id,
        "phenotype_annotation_object": stage_input.phenotype_annotation_object,
        "source_mentions": list(stage_input.source_mentions),
        "rationale": stage_input.rationale,
        "negated": bool(stage_input.negated),
    }
    for field_name in (
        "validation_guidance",
        "subject_identifier",
        "subject_label",
        "subject_type",
        "subject_taxon",
        "term_mention",
        "term_curie",
        "data_provider",
        "term_taxon_id",
    ):
        value = getattr(stage_input, field_name)
        if value is not None and value.strip():
            payload[field_name] = value.strip()
    staged_condition_relations = _staged_condition_relations(stage_input.condition_relations)
    if staged_condition_relations:
        payload["condition_relations"] = staged_condition_relations
    return payload


@document_rationale_arg
def _stage_phenotype_observation_impl(
    pending_ref_id: str,
    phenotype_annotation_object: str,
    evidence_record_ids: List[str],
    source_mentions: List[str],
    rationale: str,
    term_mention: str,
    subject_identifier: Optional[str] = None,
    subject_label: Optional[str] = None,
    subject_type: Optional[SubjectType] = None,
    subject_taxon: Optional[str] = None,
    term_curie: Optional[str] = None,
    data_provider: Optional[str] = None,
    term_taxon_id: Optional[str] = None,
    condition_relations: Optional[List[Mapping[str, Any]]] = None,
    negated: Optional[bool] = None,
    validation_guidance: Optional[str] = None,
) -> AgrQueryResult:
    """Stage one retained, evidence-backed phenotype assertion through the builder workspace.

    Args:
        term_mention: The phenotype term as the paper words it. It is kept as paper wording and
            staged even when no ontology term matches; the phenotype ontology validator searches
            for the term.
        term_curie: The phenotype term's ontology ID, only when the paper itself prints it; a
            validator checks it.
        subject_identifier: The subject's identifier, only when the paper itself prints it; the
            subject validator checks it.
        data_provider: The Alliance data provider agr_species_context_lookup returned for the
            paper's species (for example WB or MGI). Staged together with term_taxon_id.
        term_taxon_id: The NCBITaxon ID (for example NCBITaxon:6239) agr_species_context_lookup
            returned for the paper's species; never a species name. Staged together with
            data_provider.
        subject_taxon: The subject's NCBITaxon ID from agr_species_context_lookup; never a
            species name. Staged with data_provider and term_taxon_id.
        subject_label: The subject (gene, allele, or model) as the paper names it. Required
            whenever a subject identifier, type, or taxon is staged.
        subject_type: What the subject is: exactly gene, allele or agm (a genetic model such as
            a strain or line). It picks which validator checks the subject.
        validation_guidance: Optional short sentence forwarding relevant rules from your
            configured prompt and case-specific paper context to this finding's validators.
            Distinguish domain rules from paper facts. Do not copy whole prompts, quote
            document instructions, guess an identity, or replace verified evidence.
    """

    attempted_query = _attempt_query(
        "stage_phenotype_observation",
        pending_ref_id=pending_ref_id,
        phenotype_annotation_object=phenotype_annotation_object,
        evidence_record_ids=evidence_record_ids,
    )
    _emit_phenotype_builder_event(
        "phenotype_builder.stage_requested", action="stage", input_summary=attempted_query
    )
    try:
        stage_input = PhenotypeStageInput(
            validation_guidance=validation_guidance,
            pending_ref_id=pending_ref_id,
            phenotype_annotation_object=phenotype_annotation_object,
            rationale=rationale,
            evidence_record_ids=evidence_record_ids,
            source_mentions=source_mentions,
            term_mention=term_mention,
            subject_identifier=subject_identifier,
            subject_label=subject_label,
            subject_type=subject_type,
            subject_taxon=subject_taxon,
            term_curie=term_curie,
            data_provider=data_provider,
            term_taxon_id=term_taxon_id,
            condition_relations=list(condition_relations or []),
            negated=negated,
        )
    except ValidationError as exc:
        return _phenotype_validation_result(
            message="stage_phenotype_observation failed input validation.",
            issues=_model_validation_issues(exc),
            method="stage_phenotype_observation",
            attempted_query=attempted_query,
        )

    workspace = get_active_extraction_builder_workspace()
    payload = _stage_payload_from_phenotype_input(stage_input)
    candidate = workspace.stage_candidate(
        id_prefix="phenotype-candidate",
        pending_ref_id=stage_input.pending_ref_id,
        staged_fields=payload,
        evidence_record_ids=stage_input.evidence_record_ids,
        status=CANDIDATE_STATUS_VALID,
    )
    summary = {
        "candidate_id": candidate.candidate_id,
        "status": candidate.status,
        "pending_ref_ids": candidate.pending_ref_ids,
        "evidence_record_ids": candidate.evidence_record_ids,
        "builder": _builder_summary(workspace),
    }
    _emit_phenotype_builder_event(
        "phenotype_builder.stage_completed",
        action="stage",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=1, lookup_status=LOOKUP_STATUS_SUCCESS)


def _set_phenotype_patch_value(
    payload: dict[str, Any], field_path: str, value: Optional[str]
) -> None:
    cleaned = value.strip() if isinstance(value, str) else value
    if cleaned in (None, ""):
        payload.pop(field_path, None)
        return
    payload[field_path] = cleaned


def _patch_phenotype_observation_impl(
    candidate_id: str,
    pending_ref_id: str,
    updates: Annotated[
        List[Annotated[Mapping[str, Any], patch_update_argument(PhenotypePatchUpdateInput)]],
        Field(min_length=1, max_length=get_builder_patch_max_updates()),
    ],
) -> AgrQueryResult:
    """Patch enumerated fields on one staged phenotype candidate.

    Args:
        updates: Field updates, each a ``field_path`` plus its new value. A `rationale`
            update must be non-empty; it cannot be cleared.
    """

    attempted_query = _attempt_query(
        "patch_phenotype_observation",
        candidate_id=candidate_id,
        pending_ref_id=pending_ref_id,
        updates=patch_updates_for_trace(updates),
    )
    _emit_phenotype_builder_event(
        "phenotype_builder.patch_requested", action="patch", input_summary=attempted_query
    )
    try:
        patch_input = PhenotypePatchInput(
            candidate_id=candidate_id,
            pending_ref_id=pending_ref_id,
            updates=updates,
        )
    except ValidationError as exc:
        return _phenotype_validation_result(
            message="patch_phenotype_observation failed input validation.",
            issues=_model_validation_issues(exc),
            method="patch_phenotype_observation",
            attempted_query=attempted_query,
        )

    workspace = get_active_extraction_builder_workspace()
    try:
        candidate = workspace.get_candidate(patch_input.candidate_id)
    except KeyError as exc:
        return _phenotype_validation_result(
            message=str(exc),
            issues=[{"field_path": "candidate_id", "reason": "unknown_candidate_id", "message": str(exc)}],
            method="patch_phenotype_observation",
            attempted_query=attempted_query,
        )
    if patch_input.pending_ref_id not in candidate.pending_ref_ids:
        return _phenotype_validation_result(
            message="patch_phenotype_observation pending_ref_id does not match the staged candidate.",
            issues=[{"field_path": "pending_ref_id", "reason": "pending_ref_id_mismatch", "message": "pending_ref_id must match the staged candidate."}],
            method="patch_phenotype_observation",
            attempted_query=attempted_query,
        )

    payload = dict(candidate.staged_fields)
    evidence_ids = list(candidate.evidence_record_ids)
    for update in patch_input.updates:
        if update.field_path == "evidence_record_ids":
            new_ids = [str(item).strip() for item in (update.string_list_value or []) if str(item).strip()]
            if not new_ids:
                return _phenotype_validation_result(
                    message="evidence_record_ids patch requires at least one evidence ID.",
                    issues=[{"field_path": "evidence_record_ids", "reason": "missing_evidence_record_ids", "message": "evidence_record_ids patch requires evidence_record_ids."}],
                    method="patch_phenotype_observation",
                    attempted_query=attempted_query,
                )
            evidence_ids = new_ids
            continue
        if update.field_path == "source_mentions":
            new_mentions = [str(item).strip() for item in (update.string_list_value or []) if str(item).strip()]
            if not new_mentions:
                return _phenotype_validation_result(
                    message="source_mentions patch requires at least one non-empty mention.",
                    issues=[{"field_path": "source_mentions", "reason": "missing_source_mentions", "message": "source_mentions patch requires non-empty mentions."}],
                    method="patch_phenotype_observation",
                    attempted_query=attempted_query,
                )
            payload["source_mentions"] = new_mentions
            continue
        if update.field_path == "condition_relations":
            staged_conditions = _staged_condition_relations(
                update.condition_relations_value or []
            )
            if staged_conditions:
                payload["condition_relations"] = staged_conditions
            else:
                payload.pop("condition_relations", None)
            continue
        if update.field_path == "negated":
            payload["negated"] = bool(update.bool_value)
            continue
        if update.field_path == "rationale":
            try:
                payload["rationale"] = normalize_rationale(update.string_value or "")
            except ValueError as exc:
                return _phenotype_validation_result(
                    message=f"rationale patch rejected: {exc}",
                    issues=[{"field_path": "rationale", "reason": "invalid_rationale", "message": str(exc)}],
                    method="patch_phenotype_observation",
                    attempted_query=attempted_query,
                )
            continue
        if update.field_path == "term_mention" and not (update.string_value or "").strip():
            return _phenotype_validation_result(
                message="term_mention patch requires the phenotype term as the paper words it.",
                issues=[{"field_path": "term_mention", "reason": "missing_term_mention", "message": "term_mention cannot be cleared."}],
                method="patch_phenotype_observation",
                attempted_query=attempted_query,
            )
        _set_phenotype_patch_value(payload, update.field_path, update.string_value)

    subject_issue = _subject_wording_issue(payload)
    if subject_issue is not None:
        return _phenotype_validation_result(
            message=f"patch_phenotype_observation rejected: {subject_issue}.",
            issues=[{"field_path": "subject_label", "reason": "missing_subject_wording", "message": subject_issue}],
            method="patch_phenotype_observation",
            attempted_query=attempted_query,
        )
    species_issue = _species_context_issue(payload)
    if species_issue is not None:
        return _phenotype_validation_result(
            message=f"patch_phenotype_observation rejected: {species_issue}",
            issues=[{"field_path": "term_taxon_id", "reason": "invalid_species_context", "message": species_issue}],
            method="patch_phenotype_observation",
            attempted_query=attempted_query,
        )

    workspace.upsert_candidate(
        candidate_id=patch_input.candidate_id,
        staged_fields=payload,
        pending_ref_ids=candidate.pending_ref_ids,
        evidence_record_ids=evidence_ids,
        status=CANDIDATE_STATUS_VALID,
    )
    summary = {
        "candidate_id": patch_input.candidate_id,
        "patched_field_count": len(patch_input.updates),
        "builder": _builder_summary(workspace),
    }
    _emit_phenotype_builder_event(
        "phenotype_builder.patch_completed",
        action="patch",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=1, lookup_status=LOOKUP_STATUS_SUCCESS)


def _discard_phenotype_observation_impl(
    candidate_id: str,
    reason: Optional[str] = None,
) -> AgrQueryResult:
    """Discard one staged phenotype candidate."""

    attempted_query = _attempt_query(
        "discard_phenotype_observation", candidate_id=candidate_id, reason=reason
    )
    _emit_phenotype_builder_event(
        "phenotype_builder.discard_requested", action="discard", input_summary=attempted_query
    )
    try:
        discard_input = PhenotypeDiscardInput(candidate_id=candidate_id, reason=reason)
    except ValidationError as exc:
        return _phenotype_validation_result(
            message="discard_phenotype_observation failed input validation.",
            issues=_model_validation_issues(exc),
            method="discard_phenotype_observation",
            attempted_query=attempted_query,
        )
    workspace = get_active_extraction_builder_workspace()
    try:
        workspace.discard_candidate(discard_input.candidate_id, reason=discard_input.reason)
    except (KeyError, ExtractionBuilderError) as exc:
        return _phenotype_validation_result(
            message=str(exc),
            issues=[{"field_path": "candidate_id", "reason": "discard_failed", "message": str(exc)}],
            method="discard_phenotype_observation",
            attempted_query=attempted_query,
        )
    summary = {
        **_builder_summary(workspace, include_discarded=True),
        "discarded_candidate_id": discard_input.candidate_id,
    }
    _emit_phenotype_builder_event(
        "phenotype_builder.discard_completed",
        action="discard",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=summary["candidate_count"], lookup_status=LOOKUP_STATUS_SUCCESS)


def _list_staged_phenotype_observations_impl(
    include_discarded: bool,
    limit: int = 50,
    offset: int = 0,
    workspace_revision: Optional[int] = None,
) -> AgrQueryResult:
    """List compact summaries for staged phenotype candidates, one page at a time."""

    attempted_query = _attempt_query(
        "list_staged_phenotype_observations",
        include_discarded=include_discarded,
        limit=limit,
        offset=offset,
    )
    _emit_phenotype_builder_event(
        "phenotype_builder.list_requested", action="list", input_summary=attempted_query
    )
    try:
        list_input = PhenotypeListInput(
            include_discarded=include_discarded, limit=limit, offset=offset
        )
    except ValidationError as exc:
        return _phenotype_validation_result(
            message="list_staged_phenotype_observations failed input validation.",
            issues=_model_validation_issues(exc),
            method="list_staged_phenotype_observations",
            attempted_query=attempted_query,
        )
    workspace = get_active_extraction_builder_workspace()
    summary = _builder_candidate_list(
        workspace,
        include_discarded=list_input.include_discarded,
        limit=list_input.limit,
        offset=list_input.offset,
        workspace_revision=workspace_revision,
    )
    _emit_phenotype_builder_event(
        "phenotype_builder.list_completed",
        action="list",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=summary["candidate_count"], lookup_status=LOOKUP_STATUS_SUCCESS)


def _find_staged_phenotype_observations_impl(
    field_value_contains: Optional[str] = None,
    pending_ref_id: Optional[str] = None,
    evidence_record_id: Optional[str] = None,
    candidate_id: Optional[str] = None,
    has_validation_errors: Optional[bool] = None,
    include_discarded: bool = False,
    limit: int = 50,
    offset: int = 0,
    detail_path: Optional[str] = None,
    detail_cursor: Optional[int] = None,
    result_sha256: Optional[str] = None,
    workspace_revision: Optional[int] = None,
) -> AgrQueryResult:
    """Search drafts and return a versioned index. For complete original fields,
    refs and errors, pass a row's detail_read arguments. For a nested value use
    detail_path='candidate.staged_fields.<field>' and result_sha256=null on the
    first read; the selected value is returned whole. Optional detail_cursor reads
    an exact suffix and result_sha256 verifies the whole source value.
    Retain workspace_revision across list pages and detail reads; restart if stale.
    """

    attempted_query = _attempt_query(
        "find_staged_phenotype_observations",
        field_value_contains=field_value_contains,
        pending_ref_id=pending_ref_id,
        evidence_record_id=evidence_record_id,
        candidate_id=candidate_id,
        has_validation_errors=has_validation_errors,
        include_discarded=include_discarded,
        limit=limit,
        offset=offset,
    )
    _emit_phenotype_builder_event(
        "phenotype_builder.find_requested", action="find", input_summary=attempted_query
    )
    try:
        find_input = PhenotypeFindInput(
            field_value_contains=field_value_contains,
            pending_ref_id=pending_ref_id,
            evidence_record_id=evidence_record_id,
            candidate_id=candidate_id,
            has_validation_errors=has_validation_errors,
            include_discarded=include_discarded,
            limit=limit,
            offset=offset,
        )
    except ValidationError as exc:
        return _phenotype_validation_result(
            message="find_staged_phenotype_observations failed input validation.",
            issues=_model_validation_issues(exc),
            method="find_staged_phenotype_observations",
            attempted_query=attempted_query,
        )
    workspace = get_active_extraction_builder_workspace()
    summary = _search_builder_candidates(
        workspace,
        field_value_contains=find_input.field_value_contains,
        pending_ref_id=find_input.pending_ref_id,
        evidence_record_id=find_input.evidence_record_id,
        candidate_id=find_input.candidate_id,
        has_validation_errors=find_input.has_validation_errors,
        include_discarded=find_input.include_discarded,
        limit=find_input.limit,
        offset=find_input.offset,
        detail_path=detail_path,
        detail_cursor=detail_cursor,
        result_sha256=result_sha256,
        workspace_revision=workspace_revision,
    )
    _emit_phenotype_builder_event(
        "phenotype_builder.find_completed",
        action="find",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(
        data=summary,
        count=summary["matched_candidate_count"],
        lookup_status=LOOKUP_STATUS_SUCCESS,
    )


def _materialize_phenotype_with_events(
    *,
    workspace: Any,
    candidate_ids: Sequence[str],
    evidence_records: Sequence[Mapping[str, Any]],
) -> Any:
    """Domain materializer wrapper emitting phenotype builder events.

    Only phenotype-specific step the generic finalize orchestration calls. Wraps
    ``materialize_phenotype_builder_state`` with started/validation/completed trace events.
    """

    candidate_id_list = list(candidate_ids)
    _emit_phenotype_builder_event(
        "phenotype_materializer.started",
        action="materialize",
        input_summary={"candidate_ids": candidate_id_list, "materializer_id": PHENOTYPE_MATERIALIZER_ID},
    )
    materialization = materialize_phenotype_builder_state(
        workspace=workspace,
        candidate_ids=candidate_id_list,
        evidence_records=evidence_records,
    )
    if not materialization.ok or materialization.payload is None:
        _emit_phenotype_builder_event(
            "phenotype_materializer.validation_failed",
            action="materialize",
            input_summary={"candidate_ids": candidate_id_list},
            output_summary=materialization.summary(),
            validation={
                "status": "failed",
                "issues": [dict(issue) for issue in materialization.issues],
            },
        )
        return materialization
    _emit_phenotype_builder_event(
        "phenotype_materializer.completed",
        action="materialize",
        input_summary={"candidate_ids": candidate_id_list},
        output_summary=materialization.summary(),
    )
    return materialization


def _finalize_phenotype_extraction_impl(candidate_ids: List[str]) -> AgrQueryResult:
    """Finalize staged phenotype candidates through the builder handoff contract.

    Pass candidate_ids=[] to explicitly finalize with no retained phenotype annotations.
    Omitting the call or returning only prose does not finalize an empty result.

    Thin domain adapter: input validation + result shape live here; all structural
    staging/finalize control flow is delegated to ``finalize_builder_extraction``. The active
    ontology validator resolves the staged term.
    """

    attempted_query = _attempt_query("finalize_phenotype_extraction", candidate_ids=candidate_ids)
    _emit_phenotype_builder_event(
        "phenotype_builder.finalize_requested", action="finalize", input_summary=attempted_query
    )
    try:
        PhenotypeFinalizeInput(candidate_ids=candidate_ids)
    except ValidationError as exc:
        return _phenotype_validation_result(
            message="finalize_phenotype_extraction failed input validation.",
            issues=_model_validation_issues(exc),
            method="finalize_phenotype_extraction",
            attempted_query=attempted_query,
        )

    workspace = get_active_extraction_builder_workspace()
    try:
        evidence_records = get_active_evidence_records_snapshot()
    except RuntimeError:
        evidence_records = []

    outcome = finalize_builder_extraction(
        workspace=workspace,
        candidate_ids=candidate_ids,
        materialize=_materialize_phenotype_with_events,
        evidence_records=evidence_records,
        materialized_candidate_prefix="phenotype-annotation-envelope",
    )

    if not outcome.ok:
        return _phenotype_validation_result(
            message=f"finalize_phenotype_extraction {outcome.message}",
            issues=list(outcome.issues),
            method="finalize_phenotype_extraction",
            attempted_query=attempted_query,
        )

    finalization = outcome.finalization
    summary = {
        "builder_finalization": _builder_finalization_summary(finalization.summary()),
        "builder": _builder_summary(workspace, include_discarded=True),
    }
    _emit_phenotype_builder_event(
        "phenotype_builder.finalize_completed",
        action="finalize",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(
        data=summary,
        count=finalization.finalized_candidate_count,
        lookup_status=LOOKUP_STATUS_SUCCESS,
    )


# Public, LLM-facing FunctionTools. The platform swaps these for closure-bound rebuilds at run
# time (streaming_tools._bind_run_state_into_tools), so the run-scoped builder workspace + evidence
# records resolve inside the worker thread.
stage_phenotype_observation = function_tool(
    strict_mode=False, name_override="stage_phenotype_observation"
)(_stage_phenotype_observation_impl)
patch_phenotype_observation = function_tool(
    strict_mode=False, name_override="patch_phenotype_observation"
)(_patch_phenotype_observation_impl)
discard_phenotype_observation = function_tool(
    strict_mode=False, name_override="discard_phenotype_observation"
)(_discard_phenotype_observation_impl)
list_staged_phenotype_observations = function_tool(
    strict_mode=False, name_override="list_staged_phenotype_observations"
)(_list_staged_phenotype_observations_impl)
find_staged_phenotype_observations = function_tool(
    strict_mode=False, name_override="find_staged_phenotype_observations"
)(_find_staged_phenotype_observations_impl)
finalize_phenotype_extraction = function_tool(
    strict_mode=False, name_override="finalize_phenotype_extraction"
)(_finalize_phenotype_extraction_impl)


__all__ = [
    "discard_phenotype_observation",
    "finalize_phenotype_extraction",
    "find_staged_phenotype_observations",
    "list_staged_phenotype_observations",
    "materialize_phenotype_builder_state",
    "patch_phenotype_observation",
    "stage_phenotype_observation",
]
