"""
AGR Curation Database tool for OpenAI Agents SDK.

Provides structured access to the Alliance Genome Resources Curation Database
using the official agr-curation-api-client package.
"""

import difflib
import logging
import os
import re
import json
import inspect
from collections import Counter, defaultdict
from collections.abc import Mapping
from copy import deepcopy
from typing import Optional, List, Dict, Any, Tuple, Literal, Annotated, Sequence, Union

from pydantic import BaseModel, ConfigDict, Field, PlainValidator, StrictBool, StrictStr, TypeAdapter, ValidationError, field_validator, model_validator
from typing_extensions import TypeAliasType
from agr_ai_curation_runtime.function_tools import function_tool

from agr_ai_curation_runtime.agr_lookup import (
    LOOKUP_CLIENT_INITIALIZATION_FAILED,
    LOOKUP_PROVIDER_MAPPING_FAILED,
    LOOKUP_STATUS_AMBIGUOUS,
    LOOKUP_STATUS_BLOCKED,
    LOOKUP_STATUS_NOT_FOUND,
    LOOKUP_STATUS_SUCCESS,
    LOOKUP_STATUS_TRANSIENT,
    LOOKUP_STATUS_UNDER_DEVELOPMENT,
    attempt_query as _attempt_query,
    bulk_resolution_summary as _bulk_resolution_summary,
    lookup_explanation as _lookup_explanation,
    lookup_status_from_count as _lookup_status_from_count,
    structured_error_payload as _structured_error_payload,
)
from .agr_lookup import (
    ALLELE_SEARCH_ITEM_STATUS,
    allele_bulk_lookup_status,
    allele_mutation_description_max_chars as _allele_mutation_description_max_chars,
    allele_mutation_description_max_notes as _allele_mutation_description_max_notes,
    bulk_item_status_from_lookup_status as _bulk_item_status_from_lookup_status,
    candidate_from_result as _candidate_from_result,
    cap_bulk_total_matches as _cap_bulk_total_matches,
    create_db_session,
    entity_detail_lookup_attempts as _entity_detail_lookup_attempts,
    fetch_allele_details_bulk as _fetch_allele_details_bulk,
    fetch_gene_details_bulk as _fetch_gene_details_bulk,
    hydrate_allele_supplementary_facts as _hydrate_allele_supplementary_facts,
    lookup_attempt as _lookup_attempt,
    lookup_response_payload as _lookup_response_payload,
    projection_from_entity_match as _projection_from_entity_match,
    projection_from_result as _projection_from_result,
)
from agr_ai_curation_runtime import get_curation_resolver, is_valid_curie, list_groups
from agr_ai_curation_runtime.extraction_builder import (
    CANDIDATE_STATUS_VALID,
    ExtractionBuilderError,
    get_active_extraction_builder_workspace,
)
from agr_ai_curation_runtime.evidence_workspace import get_active_evidence_records_snapshot
from agr_ai_curation_runtime.extraction_trace_events import write_extraction_trace_event
from agr_ai_curation_alliance.domain_packs.gene_expression import (
    GENE_EXPRESSION_MATERIALIZER_ID,
    materialize_gene_expression_builder_state,
)
from agr_ai_curation_alliance.domain_packs.gene_expression.resolvable import (
    staged_value as staged_gene_expression_value,
)
from agr_ai_curation_runtime.tool_result_bounds import bounded_json_result, clamp_page_limit, content_sha256, detail_chunk, env_positive_int, fit_page, full_tool_results_are_requested, invalid_cursor, parse_offset
from .builder_finalization import finalize_builder_extraction
from .builder_rationale import document_rationale_arg, normalize_rationale
from .search_helpers import (
    enrich_with_match_context,
)
from agr_ai_curation_alliance.domain_packs._resolvable_payloads import (
    CONDITION_TERM_COMPONENTS,
    CONDITION_TEXT_FIELDS,
)
from agr_ai_curation_alliance.provider_mappings import (
    load_provider_mapping_state as _shared_load_provider_mapping_state,
    taxon_provider_mapping as _taxon_provider_mapping,
)
from agr_ai_curation_alliance.reference_curies import (
    normalize_reference_curie as _normalize_reference_curie,
)

logger = logging.getLogger(__name__)

BULK_SYMBOL_SOFT_CAP_ENV = "AGR_BULK_SYMBOL_SOFT_CAP"
BULK_SYMBOL_SOFT_CAP_DEFAULT = 40
_BUILDER_PATCH_MAX_UPDATES_ENV = "BUILDER_PATCH_MAX_UPDATES"
_BUILDER_PATCH_MAX_UPDATES_DEFAULT = 50
_ALLELE_FUZZY_SIMILARITY_THRESHOLD = float(
    os.getenv("AGR_ALLELE_FUZZY_SIMILARITY_THRESHOLD", "0.35")
)


# Generic and GO patches accept arbitrary JSON. A recursive alias exposes the
# value types to the tool caller, including the items in nested lists and objects.
JsonPatchValue = TypeAliasType(
    "JsonPatchValue",
    str | bool | int | float | None | list["JsonPatchValue"] | dict[str, "JsonPatchValue"],
)


def get_builder_patch_max_updates() -> int:
    """Maximum field updates accepted by a single builder patch_* tool call.

    Controlled by BUILDER_PATCH_MAX_UPDATES (positive integer, default 50).
    Read dynamically from os.getenv because isolated package processes cannot
    import the backend config module.
    """
    raw = os.getenv(
        _BUILDER_PATCH_MAX_UPDATES_ENV,
        str(_BUILDER_PATCH_MAX_UPDATES_DEFAULT),
    ).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{_BUILDER_PATCH_MAX_UPDATES_ENV} must be a positive integer"
        ) from exc
    if value < 1:
        raise ValueError(
            f"{_BUILDER_PATCH_MAX_UPDATES_ENV} must be a positive integer"
        )
    return value


def validate_builder_patch_updates(updates: Sequence[Any]) -> Sequence[Any]:
    """Enforce BUILDER_PATCH_MAX_UPDATES on a builder patch_* updates list."""
    limit = get_builder_patch_max_updates()
    if len(updates) > limit:
        raise ValueError(
            f"updates must contain at most {limit} entries per call "
            f"(configured by {_BUILDER_PATCH_MAX_UPDATES_ENV})"
        )
    return updates


_PATCH_UPDATE_OBJECT = TypeAdapter(dict[str, Any])


def patch_update_argument(update_model: type[BaseModel]) -> PlainValidator:
    """Publish the model schema while letting the builder trace and validate each object's fields."""
    return PlainValidator(_PATCH_UPDATE_OBJECT.validate_python, json_schema_input_type=update_model)


def patch_updates_for_trace(
    updates: Sequence[BaseModel | Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Record only supplied fields for raw objects and direct model calls."""
    return [
        update.model_dump(mode="json", exclude_unset=True) if isinstance(update, BaseModel) else update
        for update in updates or []
    ]


class AgrQueryResult(BaseModel):
    status: str
    data: Any = None
    count: Optional[int] = None
    warnings: Optional[List[str]] = None
    message: Optional[str] = None
    lookup_status: Optional[str] = None
    failure_classification: Optional[str] = None
    lookup_failure_code: Optional[str] = Field(default=None, exclude_if=lambda value: value is None)
    partial_source_failure: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    explanation: Optional[str] = None
    lookup_attempts: Optional[List[Dict[str, Any]]] = None
    candidate_matches: Optional[List[Dict[str, Any]]] = None
    result_projections: Optional[List[Dict[str, Any]]] = None
    coverage: Optional[Dict[str, Any]] = None

    def __str__(self) -> str:
        """The text the SDK sends to the model: compact JSON of the set fields.

        Code reads the result object itself (classification, finalization,
        evidence summaries), never this text. Unset (None) fields are left out.
        """
        return json.dumps(
            {key: value for key, value in self.model_dump(mode="json").items() if value is not None},
            ensure_ascii=False,
            separators=(",", ":"),
        )


GENE_EXPRESSION_DOMAIN_PACK_ID = "agr.alliance.gene_expression"
GENE_EXPRESSION_OBJECT_TYPE = "GeneExpressionAnnotation"

GeneExpressionControlledFieldPath = Literal[
    "relation.name",
    "expression_experiment.expression_assay_used",
    "expression_pattern.when_expressed.developmental_stage_start",
    "expression_pattern.when_expressed.stage_uberon_slim_terms",
    "expression_pattern.where_expressed.anatomical_structure",
    "expression_pattern.where_expressed.anatomical_structure_uberon_terms",
    "expression_pattern.where_expressed.cellular_component",
    "expression_pattern.where_expressed.cellular_component_qualifiers",
]

GeneExpressionPatchFieldPath = Literal[
    "negated",
    "pending_ref_id",
    "evidence_record_ids",
    "where_expressed_statement",
    "rationale",
    "subject",
    "reference",
    "data_provider",
    "relation.name",
    "expression_experiment.expression_assay_used",
    "expression_pattern.when_expressed.developmental_stage_start",
    "expression_pattern.when_expressed.stage_uberon_slim_terms",
    "expression_pattern.where_expressed.anatomical_structure",
    "expression_pattern.where_expressed.anatomical_structure_uberon_terms",
    "expression_pattern.where_expressed.cellular_component",
    "expression_pattern.where_expressed.cellular_component_qualifiers",
]

_CONTROLLED_GENE_EXPRESSION_FIELD_PATHS = set(GeneExpressionControlledFieldPath.__args__)
# Where each controlled field's value is stored, and whether the field holds a list.
_GENE_EXPRESSION_CONTROLLED_TARGETS: Dict[str, Tuple[str, bool]] = {
    "relation.name": ("relation", False),
    "expression_experiment.expression_assay_used": (
        "expression_experiment.expression_assay_used",
        False,
    ),
    "expression_pattern.when_expressed.developmental_stage_start": (
        "expression_pattern.when_expressed.developmental_stage_start",
        False,
    ),
    "expression_pattern.when_expressed.stage_uberon_slim_terms": (
        "expression_pattern.when_expressed.stage_uberon_slim_terms",
        True,
    ),
    "expression_pattern.where_expressed.anatomical_structure": (
        "expression_pattern.where_expressed.anatomical_structure",
        False,
    ),
    "expression_pattern.where_expressed.anatomical_structure_uberon_terms": (
        "expression_pattern.where_expressed.anatomical_structure_uberon_terms",
        True,
    ),
    "expression_pattern.where_expressed.cellular_component": (
        "expression_pattern.where_expressed.cellular_component",
        False,
    ),
    "expression_pattern.where_expressed.cellular_component_qualifiers": (
        "expression_pattern.where_expressed.cellular_component_qualifiers",
        True,
    ),
}
# Controlled fields that name an ontology term; only these may carry a CURIE the paper states.
# The others (relation, stage slim terms) are fixed choices named by their term name.
_GENE_EXPRESSION_ONTOLOGY_CONTROLLED_FIELD_PATHS = frozenset(
    {
        "expression_experiment.expression_assay_used",
        "expression_pattern.when_expressed.developmental_stage_start",
        "expression_pattern.where_expressed.anatomical_structure",
        "expression_pattern.where_expressed.anatomical_structure_uberon_terms",
        "expression_pattern.where_expressed.cellular_component",
        "expression_pattern.where_expressed.cellular_component_qualifiers",
    }
)
_PROPOSED_CURIE_DESCRIPTION = (
    "An ontology ID the paper itself prints for this value (for example 'WBbt:0005733'); "
    "null unless the paper states it. Only for ontology fields (assay, stage, anatomy, "
    "cellular component), never for the relation or a stage slim term. It is a proposal "
    "the validator checks, never the validated value; do not look one up or recall one."
)
# The values a patch update replaces as a whole, by the paper wording it carries.
_GENE_EXPRESSION_MENTION_PATCH_TARGETS = {
    "subject": "expression_annotation_subject",
    "reference": "single_reference",
    "data_provider": "data_provider",
}


class _StrictToolModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExperimentalConditionInput(_StrictToolModel):
    """One experimental condition the extractor read from the paper.

    Each condition part (class, specific condition, chemical, taxon) is staged with its paper
    wording in ``<part>_mention``; a CURIE the paper itself prints goes in ``<part>_curie`` as a
    proposal the condition validator checks (never look one up). A part with a CURIE but no
    paper wording is rejected. Every field is sparse — stage only what the paper explicitly
    states. The condition carries no quote text: the validator reads the annotation's
    evidence_record_ids (the spans the condition was read from) per the evidence contract.

    The gene_expression builder tools dispatch under strict tool schemas, which require every
    property to be present (required-but-nullable). So each component is ``Optional[...]`` with NO
    default — the model passes ``null`` for fields the paper does not state, and the staging helper
    drops the empty leaves.
    """

    condition_class_mention: Optional[StrictStr] = Field(
        description="The kind of experimental variable as the paper words it (for example 'chemical treatment').",
    )
    condition_class_curie: Optional[StrictStr] = Field(
        description="A ZECO class ID the paper itself prints for that wording, or null; a validator checks it.",
    )
    condition_id_mention: Optional[StrictStr] = Field(
        description="The specific condition as the paper words it, when stated.",
    )
    condition_id_curie: Optional[StrictStr] = Field(
        description="A ZECO/XCO ID the paper itself prints for the specific condition, or null; a validator checks it.",
    )
    condition_chemical_mention: Optional[StrictStr] = Field(
        description="The chemical as the paper names it, when a chemical treatment is stated.",
    )
    condition_chemical_curie: Optional[StrictStr] = Field(
        description="A ChEBI ID the paper itself prints for the chemical, or null; a validator checks it.",
    )
    condition_taxon_mention: Optional[StrictStr] = Field(
        description="The organism as the paper names it, only when the condition involves a distinct organism.",
    )
    condition_taxon_curie: Optional[StrictStr] = Field(
        description="An NCBITaxon ID the paper itself prints for that organism, or null; a validator checks it.",
    )
    condition_free_text: Optional[StrictStr]
    condition_summary: Optional[StrictStr]

    @model_validator(mode="after")
    def _curie_needs_paper_wording(self) -> "ExperimentalConditionInput":
        for component in CONDITION_TERM_COMPONENTS:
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


def _non_empty_text(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("value must be non-empty")
    return cleaned


class GeneExpressionSubjectInput(_StrictToolModel):
    mention: StrictStr = Field(
        description=(
            "The gene whose expression was observed, written as the paper names it "
            "(for example 'pef-1'). The subject-gene validator looks it up; do not "
            "supply a normalized symbol of your own."
        )
    )
    proposed_primary_external_id: Optional[StrictStr] = Field(
        description=(
            "A gene ID the paper itself prints for this gene (for example 'WBGene00003914'); "
            "null unless the paper states it. It is a proposal the validator checks, never the "
            "validated gene; do not look one up or recall one."
        )
    )

    @field_validator("mention")
    @classmethod
    def _non_empty_mention(cls, value: str) -> str:
        return _non_empty_text(value)


class GeneExpressionReferenceInput(_StrictToolModel):
    mention: StrictStr = Field(
        description=(
            "The paper's own reference wording: title, citation, PMID or DOI as printed. "
            "The reference validator looks it up; this mention is not a confirmed identifier."
        )
    )

    @field_validator("mention")
    @classmethod
    def _non_empty_mention(cls, value: str) -> str:
        return _non_empty_text(value)


class GeneExpressionControlledFieldInput(_StrictToolModel):
    field_path: GeneExpressionControlledFieldPath = Field(
        description="The controlled field this value belongs to."
    )
    mention: StrictStr = Field(
        description=(
            "The paper's own wording for this value (for example 'structures associated "
            "with the residual body'); for a fixed-choice field (the relation or a stage slim "
            "term), the allowed term name you chose. Always required. The value stays "
            "UNRESOLVED until its validator looks it up."
        )
    )
    proposed_curie: Optional[StrictStr] = Field(description=_PROPOSED_CURIE_DESCRIPTION)

    @field_validator("mention")
    @classmethod
    def _non_empty_mention(cls, value: str) -> str:
        return _non_empty_text(value)

    @model_validator(mode="after")
    def _curie_only_on_ontology_fields(self) -> "GeneExpressionControlledFieldInput":
        _check_proposed_curie(self.field_path, self.proposed_curie)
        return self


def _check_proposed_curie(field_path: str, proposed_curie: Optional[str]) -> None:
    if _clean_string(proposed_curie) and field_path not in _GENE_EXPRESSION_ONTOLOGY_CONTROLLED_FIELD_PATHS:
        raise ValueError(
            f"{field_path} is a fixed choice named by its term name; pass proposed_curie null"
        )


class GeneExpressionPatchUpdateInput(_StrictToolModel):
    field_path: GeneExpressionPatchFieldPath
    bool_value: Optional[StrictBool] = Field(
        description="Required true or false when patching negated; null for every other field."
    )
    string_value: Optional[StrictStr] = Field(
        description=(
            "The new text for a plain field. For subject, reference and data_provider it is "
            "the paper wording; null for a controlled field."
        )
    )
    mention: Optional[StrictStr] = Field(
        description="The paper's own wording, required for a controlled field; null otherwise."
    )
    proposed_curie: Optional[StrictStr] = Field(description=_PROPOSED_CURIE_DESCRIPTION)
    evidence_record_ids: Optional[List[StrictStr]] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_update_shape(self) -> "GeneExpressionPatchUpdateInput":
        if self.field_path == "negated":
            if self.bool_value is None:
                raise ValueError("negated patch requires bool_value true or false")
            if any(value is not None for value in (
                self.string_value, self.mention, self.proposed_curie, self.evidence_record_ids
            )):
                raise ValueError("negated patch takes only bool_value; pass other values null")
            return self
        if self.bool_value is not None:
            raise ValueError("bool_value is only valid for negated; pass null")
        if self.field_path in _CONTROLLED_GENE_EXPRESSION_FIELD_PATHS:
            if not _clean_string(self.mention):
                raise ValueError(
                    "controlled field patches require the paper wording in mention"
                )
            if _clean_string(self.string_value):
                raise ValueError(
                    "controlled field patches carry the paper wording in mention; "
                    "pass string_value null"
                )
            _check_proposed_curie(self.field_path, self.proposed_curie)
            return self
        if _clean_string(self.proposed_curie):
            raise ValueError(f"{self.field_path} takes no proposed_curie; pass null")
        if self.field_path == "evidence_record_ids":
            if not self.evidence_record_ids:
                raise ValueError("evidence_record_ids patch requires evidence_record_ids")
            return self
        if self.field_path == "rationale":
            # Checked by the patch tool so the rejection carries invalid_rationale.
            return self
        if not _clean_string(self.string_value):
            raise ValueError(f"{self.field_path} patch requires string_value")
        return self


class GeneExpressionStageInput(_StrictToolModel):
    negated: StrictBool
    pending_ref_id: StrictStr
    evidence_record_ids: List[StrictStr] = Field(min_length=1)
    where_expressed_statement: StrictStr
    rationale: StrictStr
    data_provider: StrictStr
    subject: GeneExpressionSubjectInput
    reference: GeneExpressionReferenceInput
    controlled_fields: List[GeneExpressionControlledFieldInput] = Field(min_length=1)
    # Nested experimental conditions. Each ConditionRelation carries a relation type plus its
    # grounded ExperimentalCondition components; the engine fans out per condition and the composite
    # validator decides each one. Sparse — pass null/[] when the paper states no conditions. Declared
    # required-but-nullable (no default) for strict-schema compatibility (see ExperimentalConditionInput).
    condition_relations: Optional[List[ConditionRelationInput]] = Field(
        default=None
    )

    @field_validator("pending_ref_id", "where_expressed_statement", "data_provider")
    @classmethod
    def _non_empty_string(cls, value: str) -> str:
        return _non_empty_text(value)

    @field_validator("rationale")
    @classmethod
    def _valid_rationale(cls, value: str) -> str:
        return normalize_rationale(value)


class GeneExpressionPatchInput(_StrictToolModel):
    candidate_id: StrictStr
    pending_ref_id: StrictStr
    updates: List[GeneExpressionPatchUpdateInput] = Field(min_length=1)

    @field_validator("updates")
    @classmethod
    def _bounded_updates(
        cls, value: List[GeneExpressionPatchUpdateInput]
    ) -> List[GeneExpressionPatchUpdateInput]:
        return list(validate_builder_patch_updates(value))


class GeneExpressionDiscardInput(_StrictToolModel):
    candidate_id: StrictStr
    reason: Optional[StrictStr]


class GeneExpressionListInput(_StrictToolModel):
    include_discarded: bool
    limit: int = Field(default=50, ge=0)
    offset: int = Field(default=0, ge=0)


class GeneExpressionFindInput(_StrictToolModel):
    field_value_contains: Optional[StrictStr] = None
    pending_ref_id: Optional[StrictStr] = None
    evidence_record_id: Optional[StrictStr] = None
    candidate_id: Optional[StrictStr] = None
    has_validation_errors: Optional[bool] = None
    include_discarded: bool = False
    limit: int = Field(default=50, ge=0)
    offset: int = Field(default=0, ge=0)


class GeneExpressionFinalizeInput(_StrictToolModel):
    candidate_ids: List[StrictStr]


# Group-to-taxon mapping — loaded from config/groups.yaml via groups_loader
def _load_provider_mapping_state() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str], Optional[str]]:
    return _shared_load_provider_mapping_state(groups_loader=list_groups)


PROVIDER_METADATA, PROVIDER_TO_TAXON, _GROUP_MAPPING_LOAD_ERROR = _load_provider_mapping_state()

# Reverse mapping: taxon to group abbreviation
TAXON_TO_PROVIDER = _taxon_provider_mapping(PROVIDER_TO_TAXON)

# MODs with useful creator/institution info in allele fullnames
MODS_WITH_FULLNAME_ATTRIBUTION = {'MGI', 'RGD'}


def _validate_curie_in_result(result: Dict[str, Any], curie_field: str = "curie") -> Dict[str, Any]:
    """Add CURIE validation metadata to a result dict."""
    curie = result.get(curie_field)
    if curie:
        result["curie_validated"] = is_valid_curie(curie)
        if not result["curie_validated"]:
            logger.warning('Invalid CURIE prefix detected: %s', curie)
    else:
        result["curie_validated"] = False
    return result


def _validate_curie_list(results: List[Dict[str, Any]], curie_field: str = "curie") -> Tuple[List[Dict[str, Any]], int]:
    """Validate CURIEs in a list of results."""
    invalid_count = 0
    for result in results:
        _validate_curie_in_result(result, curie_field)
        if not result.get("curie_validated", False):
            invalid_count += 1
    return results, invalid_count


def _plain_result(result: Any) -> Dict[str, Any]:
    """Return a plain dict for API-client result models or simple test doubles."""
    if result is None:
        raise ValueError("_plain_result received None")
    if isinstance(result, dict):
        return {key: value for key, value in result.items() if value is not None}
    model_dump = getattr(result, "model_dump", None)
    if callable(model_dump):
        return model_dump(exclude_none=True)
    dict_method = getattr(result, "dict", None)
    if callable(dict_method):
        raise TypeError(
            "Cannot serialize result with dict() but no model_dump(); "
            f"unsupported result type {type(result).__name__}"
        )
    if hasattr(result, "__dict__"):
        return {
            key: value
            for key, value in vars(result).items()
            if not key.startswith("_") and value is not None
        }
    raise TypeError(f"Cannot serialize result of type {type(result).__name__}")


def _first_present(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _ontology_term_result(result: Any) -> Dict[str, Any]:
    raw = _plain_result(result)
    term = {
        key: raw.get(key)
        for key in (
            "curie",
            "name",
            "namespace",
            "definition",
            "ontology_type",
            "synonyms",
            "match_type",
            "match_score",
            "matched_field",
        )
        if raw.get(key) is not None
    }
    return _validate_curie_in_result(term) if term else term


def _vocabulary_term_result(result: Any) -> Dict[str, Any]:
    raw = _plain_result(result)
    internal_id = _first_present(raw.get("id"), raw.get("internal_id"))
    term = {
        "id": internal_id,
        "internal_id": internal_id,
        "vocabulary": raw.get("vocabulary"),
        "vocabulary_label": raw.get("vocabulary_label"),
        "name": _first_present(raw.get("name"), raw.get("term_name")),
        "term_name": _first_present(raw.get("term_name"), raw.get("name")),
        "abbreviation": raw.get("abbreviation"),
        "definition": raw.get("definition"),
        "obsolete": raw.get("obsolete"),
        "synonyms": raw.get("synonyms") or [],
    }
    return {key: value for key, value in term.items() if value is not None}


def _provider_abbreviation(value: Any) -> Optional[str]:
    if value is None:
        return None
    normalized = str(value).strip()
    if not normalized:
        return None
    return normalized.upper()


def _normalize_provider_name(value: Any) -> Optional[str]:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    return normalized or None


def _provider_metadata_warnings() -> List[str]:
    if not _GROUP_MAPPING_LOAD_ERROR:
        return []
    return [f"provider_metadata_unavailable:{_GROUP_MAPPING_LOAD_ERROR}"]


def _provider_name_values(provider: Dict[str, Any]) -> set[str]:
    values = set()
    for value in (
        provider.get("display_name"),
        provider.get("name"),
        provider.get("abbreviation"),
    ):
        normalized = _normalize_provider_name(value)
        if normalized:
            values.add(normalized)
    return values


def _provider_name_matches(provider: Dict[str, Any], provider_name: str) -> bool:
    normalized = _normalize_provider_name(provider_name)
    return bool(normalized and normalized in _provider_name_values(provider))


def _data_provider_result(result: Any) -> Dict[str, Any]:
    """Return normalized data-provider facts from API rows and group metadata."""
    if isinstance(result, (tuple, list)):
        if len(result) < 2:
            raise ValueError(
                "Data provider tuple rows must contain abbreviation and taxon_id."
            )
        # The API client currently returns lightweight provider rows as
        # (abbreviation, taxon_id, display_name); tests keep this tuple contract
        # visible alongside object-shaped rows.
        raw = {
            "abbreviation": result[0],
            "taxon_id": result[1],
            "display_name": result[2] if len(result) > 2 else None,
        }
    else:
        raw = _plain_result(result)

    abbreviation = _provider_abbreviation(
        _first_present(
            raw.get("abbreviation"),
            raw.get("data_provider"),
            raw.get("provider"),
            raw.get("group_id"),
        )
    )
    metadata = PROVIDER_METADATA.get(abbreviation or "", {})
    display_name = _first_present(
        raw.get("display_name"),
        raw.get("name"),
        raw.get("provider_name"),
        metadata.get("display_name"),
    )
    taxon_id = _first_present(
        raw.get("taxon_id"),
        raw.get("taxon"),
        raw.get("taxon_curie"),
        metadata.get("taxon_id"),
    )
    provider = {
        "abbreviation": abbreviation,
        "taxon_id": taxon_id,
        "display_name": display_name,
        "species": _first_present(raw.get("species"), metadata.get("species")),
    }
    return {key: value for key, value in provider.items() if value is not None}


def _provider_matches_all(
    provider: Dict[str, Any],
    *,
    abbreviation: Optional[str],
    provider_name: Optional[str],
    taxon_id: Optional[str],
) -> bool:
    if abbreviation and provider.get("abbreviation") != abbreviation:
        return False
    if taxon_id and provider.get("taxon_id") != taxon_id:
        return False
    if provider_name:
        if not _provider_name_matches(provider, provider_name):
            return False
    return True


def _data_provider_candidates(
    providers: List[Dict[str, Any]],
    *,
    abbreviation: Optional[str],
    provider_name: Optional[str],
    taxon_id: Optional[str],
    limit: int,
) -> List[Dict[str, Any]]:
    if abbreviation:
        matches = [
            provider for provider in providers if provider.get("abbreviation") == abbreviation
        ]
        if matches:
            return matches[:limit]
    if provider_name:
        matches = [
            provider
            for provider in providers
            if _provider_name_matches(provider, provider_name)
        ]
        if matches:
            return matches[:limit]
    if taxon_id:
        matches = [provider for provider in providers if provider.get("taxon_id") == taxon_id]
        if matches:
            return matches[:limit]
    return providers[:limit]


def _annotate_provider_candidate(
    provider: Dict[str, Any],
    *,
    abbreviation: Optional[str],
    provider_name: Optional[str],
    taxon_id: Optional[str],
) -> Dict[str, Any]:
    candidate = dict(provider)
    mismatches = []
    if abbreviation and provider.get("abbreviation") != abbreviation:
        mismatches.append(
            f"Provider abbreviation {abbreviation!r} does not match candidate abbreviation {provider.get('abbreviation')!r}."
        )
    if taxon_id and provider.get("taxon_id") != taxon_id:
        mismatches.append(
            f"Taxon {taxon_id!r} does not match provider {provider.get('abbreviation')!r} taxon {provider.get('taxon_id')!r}."
        )
    if provider_name:
        if not _provider_name_matches(provider, provider_name):
            mismatches.append(
                f"Provider name {provider_name!r} does not match candidate display name {provider.get('display_name')!r}."
            )
    if mismatches:
        candidate["mismatch_explanation"] = " ".join(mismatches)
    return candidate


def _provider_lookup_response(
    *,
    method: str,
    providers: List[Dict[str, Any]],
    abbreviation: Optional[str],
    provider_name: Optional[str],
    taxon_id: Optional[str],
    limit: int,
) -> AgrQueryResult:
    attempted_query = _attempt_query(
        method,
        abbreviation=abbreviation,
        provider_name=provider_name,
        taxon_id=taxon_id,
        limit=limit,
    )
    all_candidates = _data_provider_candidates(
        providers,
        abbreviation=abbreviation,
        provider_name=provider_name,
        taxon_id=taxon_id,
        limit=max(limit, len(providers)) + 1,
    )
    result_capped = len(all_candidates) > limit
    candidates = [
        _annotate_provider_candidate(
            provider,
            abbreviation=abbreviation,
            provider_name=provider_name,
            taxon_id=taxon_id,
        )
        for provider in all_candidates[:limit]
    ]
    matches = [
        provider
        for provider in candidates
        if _provider_matches_all(
            provider,
            abbreviation=abbreviation,
            provider_name=provider_name,
            taxon_id=taxon_id,
        )
    ]
    has_mismatch = any(candidate.get("mismatch_explanation") for candidate in candidates)
    coverage = {
        "returned_count": len(matches),
        "candidate_count": len(candidates),
        "result_capped": result_capped,
        "has_mismatch": has_mismatch,
        "complete": not result_capped,
    }
    lookup_status = _lookup_status_from_count(len(matches), exact_lookup=True)
    explanation = _lookup_explanation(
        method=method,
        lookup_status=lookup_status,
        count=len(matches),
        attempted_query=attempted_query,
    )
    if not matches and has_mismatch:
        explanation = "No data provider matched all requested fields; candidate provider/taxon conflicts were preserved."
    warnings = [
        *(
            ["provider_taxon_mismatch"]
            if has_mismatch
            else []
        ),
        *_provider_metadata_warnings(),
    ]
    lookup_attempt = _lookup_attempt(
        method=method,
        attempted_query=attempted_query,
        lookup_status=lookup_status,
        explanation=explanation,
        candidate_count=len(candidates),
        resolved=matches[0] if len(matches) == 1 else None,
    )
    lookup_attempt["coverage"] = dict(coverage)
    return _ok(
        data={
            "matches": matches,
            "candidates": candidates,
        },
        count=len(matches),
        warnings=warnings or None,
        message=None if matches else "Data provider not found for the supplied lookup fields.",
        lookup_status=lookup_status,
        failure_classification=None if lookup_status == LOOKUP_STATUS_SUCCESS else lookup_status,
        explanation=explanation,
        lookup_attempts=[lookup_attempt],
        candidate_matches=[_candidate_from_result(method, candidate) for candidate in candidates],
        result_projections=[_projection_from_result(method, match) for match in matches],
        coverage=coverage,
    )


def _vocabulary_term_query(
    *,
    term: Optional[str],
    term_name: Optional[str],
    abbreviation: Optional[str],
    synonym: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    for query_field, value in (
        ("term", term),
        ("term_name", term_name),
        ("abbreviation", abbreviation),
        ("synonym", synonym),
    ):
        if value is None:
            continue
        normalized = str(value).strip()
        if normalized:
            return normalized, query_field
    return None, None


def _normalize_subset_constraints(subset: Optional[Union[str, List[str]]]) -> List[str]:
    """Normalize the optional subset parameter into a de-duplicated name list.

    Accepts a single subset name/id or a list of them. The list is a UNION of named
    vocabularytermset subsets along ONE axis (the data-type axis) — see
    ``_vocabulary_term_set_members``. Returns ``[]`` when no subset is supplied
    (full-vocabulary behavior, unchanged).

    # FUTURE — group/MOD-login composition point.
    # Today the supplied `subset` is only the data-type-axis constraint (e.g.
    # 'AGM Disease Relation', selected by the staged subject_type via per-field binding
    # config; or the gene case 'Gene Disease Relation' + 'Via Orthology Disease Relation'
    # as a union). The future group/MOD axis composes by INTERSECTION (not by adding more
    # union members here): the resolved data-type member set is intersected with the
    # logged-in curator's group member set at request time. The intersection lives in
    # ``_vocabulary_term_set_members`` (see its FUTURE comment), so the public `subset`
    # parameter needs no reshape when the group layer lands. See
    # docs/design/2026-05-31-subset-aware-vocabulary-and-ontology-search.md
    # ("FUTURE — group/MOD-login subset layer").
    """

    if subset is None:
        return []
    raw = subset if isinstance(subset, (list, tuple)) else [subset]
    names: List[str] = []
    for item in raw:
        if item is None:
            continue
        normalized = str(item).strip()
        if normalized and normalized not in names:
            names.append(normalized)
    return names


def _vocabulary_term_set_members(
    db: Any,
    subsets: List[str],
) -> Tuple[Optional[frozenset], List[str]]:
    """Resolve the member term-name set for the supplied subset constraint(s).

    Each element of ``subsets`` is a vocabularytermset name (or numeric id). The
    returned set is the UNION of the members of every supplied subset — i.e. "any term
    that belongs to at least one of these subsets". This lets a single data-type-axis
    constraint span more than one named termset where the LinkML/curation reality
    legitimately does (e.g. the gene Disease Relation subset = the 'Gene Disease
    Relation' termset together with the 'Via Orthology Disease Relation' termset).
    Returns ``(None, warnings)`` when ``subsets`` is empty (no restriction).

    Member resolution joins vocabularytermset -> vocabularytermset_vocabularyterm ->
    vocabularyterm and returns the (case-folded) member term names. A subset name that
    resolves to zero members contributes nothing to the union and is surfaced via a
    warning so the caller can explain a restricted/empty result.

    # FUTURE — group/MOD-login composition.
    # This resolves only the DATA-TYPE axis (the union supplied via per-field binding
    # config). The future group/MOD axis is a SEPARATE constraint: the effective search
    # set becomes the INTERSECTION of this data-type member set and the logged-in
    # curator's group member set (sourced at request time). That intersection slots in
    # right here — e.g. ``return (data_type_members & group_members), warnings`` — and
    # needs no change to the tool's public `subset` parameter. See the design doc's
    # "FUTURE — group/MOD-login subset layer" section.
    """

    if not subsets:
        return None, []

    warnings: List[str] = []
    session = None
    try:
        from sqlalchemy import text

        session = create_db_session(db)
        if session is None:
            warnings.append("subset_restriction_unavailable:no_db_session")
            return frozenset(), warnings
    except Exception as exc:  # pragma: no cover - defensive import/setup guard
        logger.debug("Subset member resolution setup failed: %s", exc)
        warnings.append("subset_restriction_unavailable:setup_error")
        return frozenset(), warnings

    try:
        sql_query = text(
            """
            SELECT LOWER(vt.name) AS member_name
            FROM vocabularytermset vts
            JOIN vocabularytermset_vocabularyterm m
                ON m.vocabularytermsets_id = vts.id
            JOIN vocabularyterm vt
                ON vt.id = m.memberterms_id
            WHERE (
                UPPER(vts.name) = UPPER(:subset_name)
                OR (:subset_id IS NOT NULL AND vts.id = :subset_id)
            )
            """
        )
        union: set = set()
        for subset_name in subsets:
            try:
                subset_id = int(subset_name)
            except (TypeError, ValueError):
                subset_id = None
            rows = session.execute(
                sql_query,
                {"subset_name": subset_name, "subset_id": subset_id},
            ).fetchall()
            members = {str(row[0]) for row in rows if row[0] is not None}
            if not members:
                warnings.append(f"subset_not_found_or_empty:{subset_name}")
            union |= members
        return frozenset(union), warnings
    except Exception as exc:
        logger.debug("Subset member resolution failed for %s: %s", subsets, exc)
        warnings.append("subset_restriction_unavailable:query_error")
        return frozenset(), warnings
    finally:
        if session is not None:
            session.close()


def _restrict_vocabulary_results_to_subset(
    results_data: List[Dict[str, Any]],
    member_names: Optional[frozenset],
) -> List[Dict[str, Any]]:
    """Filter resolved vocabulary-term rows to the subset member set.

    ``member_names`` is None -> no restriction (full vocabulary, unchanged). Otherwise
    keep only rows whose case-folded term name is a subset member.
    """

    if member_names is None:
        return results_data
    return [
        row
        for row in results_data
        if str(row.get("term_name") or row.get("name") or "").strip().lower()
        in member_names
    ]


def _entity_mapping_result(result: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(result)
    if row.get("entity_curie") is not None:
        row["curie"] = row["entity_curie"]
    if row.get("entity") is not None:
        row["symbol"] = row["entity"]
        row["name"] = row["entity"]
    if row.get("curie") is not None:
        _validate_curie_in_result(row)
    return row


_ALLELE_FUZZY_IDENTITY_GUIDANCE = (
    "Allele search matches are unconfirmed candidates, even when only one is returned. "
    "curie_validated checks identifier format only, not identity with the request. "
    "Compare the source mention and associated-gene/context hints with the returned "
    "symbol or matched synonym. Fetching the same candidate by ID confirms its database "
    "record, not its identity with the source mention. Resolve only with source-compatible "
    "identity evidence; otherwise retain the candidates and report unresolved."
)


def _allele_fuzzy_candidate(row: Mapping[str, Any]) -> bool:
    return str(row.get("match_type") or "").startswith("fuzzy_")


def _mark_allele_search_candidates(payload: Dict[str, Any]) -> Dict[str, Any]:
    rows = payload.get("data") or []
    if not isinstance(rows, list) or not any(_allele_fuzzy_candidate(row) for row in rows):
        return payload
    for row, projection in zip(rows, payload.get("result_projections") or []):
        if _allele_fuzzy_candidate(row):
            row["identity_status"] = "unconfirmed"
            projection["projection_status"] = "candidate"
    payload["message"] = _ALLELE_FUZZY_IDENTITY_GUIDANCE
    payload["explanation"] = _ALLELE_FUZZY_IDENTITY_GUIDANCE
    fuzzy_curies = {row.get("curie") for row in rows if _allele_fuzzy_candidate(row)}
    for attempt in payload.get("lookup_attempts") or []:
        projection = attempt.get("target_projection") or {}
        if (projection.get("resolved_id") in fuzzy_curies
                and attempt.get("lookup_status") == LOOKUP_STATUS_SUCCESS):
            projection["projection_status"] = "candidate"
            attempt["lookup_status"] = LOOKUP_STATUS_AMBIGUOUS
            attempt["explanation"] = _ALLELE_FUZZY_IDENTITY_GUIDANCE
            attempt.pop("resolved_id", None)
            attempt.pop("resolved_label", None)
    if all(_allele_fuzzy_candidate(row) for row in rows):
        payload["lookup_status"] = LOOKUP_STATUS_AMBIGUOUS
        payload["failure_classification"] = LOOKUP_STATUS_AMBIGUOUS
    return payload


def _vocabulary_subset_scan_limit() -> int:
    return _positive_env_int("AGR_VOCABULARY_SUBSET_SCAN_LIMIT", 500)


def _lookup_response(
    *,
    method: str,
    data: Any = None,
    count: Optional[int] = None,
    warnings: Optional[List[str]] = None,
    message: Optional[str] = None,
    attempted_query: Optional[Dict[str, Any]] = None,
    exact_lookup: bool = False,
    attempts: Optional[List[Dict[str, Any]]] = None,
    coverage: Optional[Dict[str, Any]] = None,
) -> AgrQueryResult:
    payload = _lookup_response_payload(
        method=method, data=data, count=count, warnings=warnings, message=message,
        attempted_query=attempted_query, exact_lookup=exact_lookup, attempts=attempts,
    )
    if method == "search_alleles":
        payload = _mark_allele_search_candidates(payload)
    if coverage is not None:
        payload["coverage"] = dict(coverage)
        for attempt in payload.get("lookup_attempts") or []:
            attempt.setdefault("coverage", dict(coverage))
    return _ok(**payload)


def _normalize_limit(limit: Optional[int]) -> Tuple[int, List[str]]:
    """Normalize limit with defaults and caps."""
    warnings = []
    default_limit = _positive_env_int("AGR_DEFAULT_LIMIT", 100)
    hard_max = _positive_env_int("AGR_HARD_MAX", 500)

    if limit is None:
        limit = default_limit
        warnings.append(f"default_limit_applied:{default_limit}")

    try:
        limit_int = int(limit)
    except (TypeError, ValueError):
        warnings.append(f"invalid_limit_defaulted:{default_limit}")
        limit_int = default_limit

    if limit_int <= 0:
        warnings.append(f"non_positive_limit_defaulted:{default_limit}")
        limit_int = default_limit

    if limit_int > hard_max:
        warnings.append(f"limit_capped_at:{hard_max}")
        limit_int = hard_max

    return limit_int, warnings


def _positive_env_int(name: str, default: int) -> int:
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; using %s", name, raw, default)
        value = default
    return max(1, value)


_ONTOLOGY_LABEL_SEARCH_METHODS = frozenset({
    "search_ontology_terms",
    "search_anatomy_terms",
    "search_life_stage_terms",
    "search_go_terms",
})


def _ontology_search_limit(limit: Optional[int]) -> Tuple[int, List[str]]:
    """Return the row limit for an ontology label search (AGR_ONTOLOGY_SEARCH_MIN_LIMIT, default 25).

    The curation DB client fills its exact, prefix and contains tiers first and
    runs the fuzzy (trigram) tier only while rows remain under the limit, so a
    small limit lets alphabetical prefix/contains hits crowd out closer fuzzy
    matches. Label searches therefore never return fewer rows than the minimum.
    """
    minimum = _positive_env_int("AGR_ONTOLOGY_SEARCH_MIN_LIMIT", 25)
    if limit is None:
        return _normalize_limit(minimum)[0], []
    limit_value, warnings = _normalize_limit(limit)
    if limit_value < minimum:
        warnings.append(f"ontology_search_limit_raised:{minimum}")
        limit_value = minimum
    return limit_value, warnings


def _bulk_symbol_soft_cap() -> int:
    cap = int(os.getenv(BULK_SYMBOL_SOFT_CAP_ENV, str(BULK_SYMBOL_SOFT_CAP_DEFAULT)))
    if cap <= 0:
        raise ValueError(f"{BULK_SYMBOL_SOFT_CAP_ENV} must be positive")
    return cap


def _apply_bulk_symbol_soft_cap(symbols: List[str]) -> Tuple[List[str], List[str]]:
    cap = _bulk_symbol_soft_cap()
    received = len(symbols)
    if received <= cap:
        return symbols, []
    return symbols[:cap], [f"bulk_symbol_cap_applied:{cap}:{received}"]


def _extract_fullname_attribution(fullname: Optional[str], taxon_id: str) -> Optional[Dict[str, Any]]:
    """
    Extract probable creator/institution from allele fullname suffix.

    IMPORTANT: This is a HEURISTIC extraction based on naming conventions.
    The extracted value is the text after the last comma in the fullname,
    which TYPICALLY contains creator or institution info for MGI/RGD alleles,
    but this is not guaranteed.

    Args:
        fullname: The allele's full name (e.g., "targeted mutation 1.1, Joshua Scallan")
        taxon_id: The taxon CURIE (e.g., "NCBITaxon:10090" for mouse)

    Returns:
        Dict with value/confidence/source if extraction succeeded, None otherwise.
        - value: The extracted text
        - confidence: "probable" (2+ words, typical pattern) or "uncertain" (atypical)
        - source: "fullname_suffix" (always - explains provenance)

    Returns None when:
        - fullname is None or empty
        - Source group doesn't typically have attribution info (WB, SGD, ZFIN, FB)
        - No comma-separated suffix found
        - Fullname is uninformative (e.g., "wild type")
        - Extracted text is too short (< 4 chars)

    Examples (MGI):
        "targeted mutation 1.1, Joshua Scallan" → {"value": "Joshua Scallan", ...}
        "gene trap 460B7, Centre for Modeling Human Disease" → {"value": "Centre for...", ...}
        "wild type" → None

    Examples (RGD):
        "angiotensin II receptor; mutation 1, Medical College of Wisconsin" → {...}
    """
    if not fullname:
        return None

    # Determine source group from taxon
    mod = TAXON_TO_PROVIDER.get(taxon_id)
    if not mod:
        logger.debug('Unknown taxon %s, skipping fullname attribution extraction', taxon_id)
        return None

    # Only attempt extraction for MODs known to have attribution info
    # Other MODs: WB/SGD have no fullnames, ZFIN has IDs, FB has descriptive names
    if mod not in MODS_WITH_FULLNAME_ATTRIBUTION:
        return None

    # Skip uninformative patterns
    if fullname.lower() == 'wild type':
        return None

    # Pattern: "..., Creator/Institution" at end of string
    # Matches: ", Firstname Lastname" or ", Institution Name With Spaces"
    # Allows: letters, spaces, &, ', - in the extracted portion
    match = re.search(r',\s+([A-Z][A-Za-z\s&\'\-]+)$', fullname)
    if match:
        extracted = match.group(1).strip()
        # Filter out very short matches (likely parsing errors)
        if len(extracted) >= 4:
            # Determine confidence based on pattern
            # Person names typically have 2-3 words, institutions have more
            word_count = len(extracted.split())
            confidence = "probable" if word_count >= 2 else "uncertain"

            return {
                "value": extracted,
                "confidence": confidence,
                "source": "fullname_suffix"
            }

    return None


def _gene_record_official_symbol(record: Any) -> Optional[str]:
    gene_symbol = getattr(record, "geneSymbol", None)
    if gene_symbol is not None:
        display = getattr(gene_symbol, "displayText", None)
        if isinstance(display, str) and display.strip():
            return display.strip()
        if isinstance(gene_symbol, Mapping):
            display = gene_symbol.get("displayText") or gene_symbol.get("display_text")
            if isinstance(display, str) and display.strip():
                return display.strip()
    symbol = getattr(record, "symbol", None)
    if isinstance(symbol, str) and symbol.strip():
        return symbol.strip()
    return None


def _resolve_allele_gene_scope(
    db: Any, gene: str, taxon: Optional[str], discovery_limit: int,
) -> Dict[str, Any]:
    """Resolve a gene clue, preferring an exact official gene symbol over synonym collisions."""
    scope: Dict[str, Any] = {"input": gene, "taxon": taxon, "status": "unresolved"}
    if ":" in gene:
        identifiers = [gene]
    else:
        if not taxon:
            scope["reason"] = "Gene symbols/aliases require species or provider context; no organism is assumed."
            return scope
        matches = db.search_entities(
            entity_type="gene", search_pattern=gene, taxon_curie=taxon,
            include_synonyms=True, limit=discovery_limit + 1,
        )
        identifiers = list(dict.fromkeys(
            row["entity_curie"] for row in matches
            if row.get("entity_curie") and row.get("match_type") == "exact"
            and not row.get("is_obsolete")
            and str(row.get("entity", "")).casefold() == gene.casefold()
        ))
        scope["candidate_ids"] = identifiers
        # The pinned client returns the exact tier first, then fills with partial
        # matches. Later tiers cannot hide another exact identity.
        scope["discovery_capped"] = sum(row.get("match_type") == "exact" for row in matches) > discovery_limit
        if scope["discovery_capped"]:
            scope.update(status="incomplete", reason="Gene discovery exceeded its budget; uniqueness is not established.")
            return scope

    active = []
    for identifier in identifiers:
        record = db.get_gene(identifier)
        if record is None:
            scope.update(status="incomplete", reason="Gene candidate details are missing; scope cannot be established.")
            return scope
        if record.obsolete or record.internal:
            continue
        if not record.taxon or (taxon and record.taxon != taxon):
            scope.update(status="conflict", reason="Gene record taxon is missing or conflicts with the supplied scope.")
            return scope
        active.append(record)
    if len(active) > 1 and ":" not in gene:
        # Prefer an exact official gene symbol match over synonym-only collisions
        # (for example, mouse Sst vs Lmx1a synonym "sst").
        official_ci = [
            record for record in active
            if (official := _gene_record_official_symbol(record))
            and official.casefold() == gene.casefold()
        ]
        if len(official_ci) == 1:
            active = official_ci
        elif len(official_ci) > 1:
            official_exact = [
                record for record in official_ci
                if _gene_record_official_symbol(record) == gene
            ]
            if len(official_exact) == 1:
                active = official_exact
    scope["candidate_ids"] = [record.primaryExternalId for record in active]
    if len(active) != 1:
        scope.update(
            status="ambiguous" if active else "unresolved",
            reason="Gene scope requires exactly one active, exact database match; allele discovery was not run.",
        )
        return scope
    scope.update(status="resolved", canonical_id=active[0].primaryExternalId, taxon=active[0].taxon)
    return scope


_SUPERSCRIPT_ANGLE_RE = re.compile(r"^([^\s<>]+)<([^\s<>]+)>$")
_SUPERSCRIPT_BRACKET_RE = re.compile(r"^([^\s\[\]<>]+)\[([^\s\[\]<>]+)\]$")
_SUP_TAG_RE = re.compile(r"</?sup>", re.IGNORECASE)
_FUZZY_ALNUM_TOKEN_RE = re.compile(r"[^\W_]+")
_UNICODE_DASH_AND_PUNCT_TRANSLATION = str.maketrans({
    "\u2010": "-",  # HYPHEN
    "\u2011": "-",  # NON-BREAKING HYPHEN
    "\u2012": "-",  # FIGURE DASH
    "\u2013": "-",  # EN DASH
    "\u2014": "-",  # EM DASH
    "\u2015": "-",  # HORIZONTAL BAR
    "\u2212": "-",  # MINUS SIGN
    "\u2018": "'",  # LEFT SINGLE QUOTATION MARK
    "\u2019": "'",  # RIGHT SINGLE QUOTATION MARK
    "\u02bc": "'",  # MODIFIER LETTER APOSTROPHE
    "\u00d7": "x",  # MULTIPLICATION SIGN
})
_ATTRIBUTION_PUNCT_TRANSLATION = str.maketrans({
    "\u2010": "-",
    "\u2011": "-",
    "\u2012": "-",
    "\u2013": "-",
    "\u2014": "-",
    "\u2015": "-",
    "\u2212": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u02bc": "'",
})
_GREEK_FULL_TRANSLITERATION: Dict[str, str] = {
    "α": "alpha",
    "Α": "alpha",
    "β": "beta",
    "Β": "beta",
    "γ": "gamma",
    "Γ": "gamma",
    "δ": "delta",
    "Δ": "delta",
    "∆": "delta",
    "μ": "mu",
    "µ": "mu",
    "Μ": "mu",
}
_GREEK_SHORT_TRANSLITERATION: Dict[str, str] = {
    "α": "a",
    "Α": "a",
    "β": "b",
    "Β": "b",
    "γ": "g",
    "Γ": "g",
    "δ": "d",
    "Δ": "d",
    "∆": "d",
    "μ": "mu",
    "µ": "mu",
    "Μ": "mu",
}
_KNOWN_ALLELE_FUNCTIONAL_IMPACT_TERMS: Tuple[str, ...] = (
    "RMCE-ready",
    "altered_localization",
    "amorphic_(null/knockout)",
    "conditional_ready",
    "constitutively_active",
    "dominant_negative_(antimorphic)",
    "epitope_tag",
    "humanized_sequence",
    "hypomorphic_(reduction_of_function)",
    "inducible",
    "inserted_expressed_sequence",
    "modified_isoform(s)",
    "modified_regulatory_region",
    "no_functional_change",
    "recombinase",
    "reporter",
    "transactivator",
)
_KNOWN_ALLELE_FUNCTIONAL_IMPACTS_LOWER = frozenset(
    term.casefold() for term in _KNOWN_ALLELE_FUNCTIONAL_IMPACT_TERMS
)
_LITERAL_ALLELE_MATCH_TYPES = frozenset({"exact_id", "exact", "starts_with", "contains"})
_CLIENT_LITERAL_RANK_BY_MATCH_TYPE: Dict[str, int] = {
    "exact_id": 0,
    "exact": 1,
    "starts_with": 2,
    "contains": 3,
    "gene_association": 4,
}
_CLIENT_HINT_REASONS = frozenset({
    "full_name_attribution_text",
    "structured_functional_impact",
    "verified_is_allele_of",
})


def _normalize_allele_punctuation_and_glyphs(text: str) -> str:
    """Normalize Unicode hyphens/dashes, multiplication sign, and curly apostrophes."""
    return text.translate(_UNICODE_DASH_AND_PUNCT_TRANSLATION)


def _transliterate_greek_letters(text: str, mapping: Mapping[str, str]) -> str:
    if not any(ch in mapping for ch in text):
        return text
    return "".join(mapping.get(ch, ch) for ch in text)


def _allele_superscript_html_variant(symbol: str) -> Optional[str]:
    """Return a mechanical HTML <sup> variant for delimited superscript notation."""
    cleaned = symbol.strip()
    if not cleaned or "<sup" in cleaned.lower():
        return None
    for pattern in (_SUPERSCRIPT_ANGLE_RE, _SUPERSCRIPT_BRACKET_RE):
        match = pattern.match(cleaned)
        if match:
            return f"{match.group(1)}<sup>{match.group(2)}</sup>"
    parts = cleaned.split()
    if len(parts) == 2 and all("<" not in part and ">" not in part for part in parts):
        return f"{parts[0]}<sup>{parts[1]}</sup>"
    return None


def _allele_literal_query_variants(symbol: str) -> List[str]:
    """Ordered literal fallback query variants after trying the caller's exact input first."""
    if not symbol:
        return []
    candidates: List[str] = []

    def _add(value: Optional[str]) -> None:
        if value and value != symbol and value not in candidates:
            candidates.append(value)

    punct_norm = _normalize_allele_punctuation_and_glyphs(symbol)
    _add(punct_norm)
    _add(_allele_superscript_html_variant(symbol))
    _add(_allele_superscript_html_variant(punct_norm))

    for greek_map in (_GREEK_FULL_TRANSLITERATION, _GREEK_SHORT_TRANSLITERATION):
        translit = _transliterate_greek_letters(punct_norm, greek_map)
        _add(translit)
        _add(_allele_superscript_html_variant(translit))

    if "'" in punct_norm:
        no_apostrophe = punct_norm.replace("'", "")
        _add(no_apostrophe)
        _add(_allele_superscript_html_variant(no_apostrophe))

    return candidates


def _allele_exact_symbol_variants(symbol: str) -> List[str]:
    """Ordered exact-symbol variants supporting angle-bracket/bracket superscripts and dashes."""
    variants: List[str] = [symbol]

    def _add(value: Optional[str]) -> None:
        if value and value not in variants:
            variants.append(value)

    punct_norm = _normalize_allele_punctuation_and_glyphs(symbol)
    _add(punct_norm)
    _add(_allele_superscript_html_variant(symbol))
    _add(_allele_superscript_html_variant(punct_norm))
    return variants


def _normalize_allele_attribution(attribution: Optional[str]) -> Optional[str]:
    """Normalize punctuation/dashes/curly apostrophes and trailing punctuation in attribution hints."""
    if not isinstance(attribution, str):
        return None
    cleaned = attribution.strip().translate(_ATTRIBUTION_PUNCT_TRANSLATION)
    cleaned = cleaned.rstrip(" \t\r\n.,;:")
    return cleaned or None


def _attribution_comparison_key(text: Optional[str]) -> str:
    """Apostrophe- and punctuation-insensitive normalized key for attribution comparison."""
    if not isinstance(text, str):
        return ""
    cleaned = text.strip().translate(_ATTRIBUTION_PUNCT_TRANSLATION)
    cleaned = cleaned.replace("'", "")
    cleaned = cleaned.rstrip(" \t\r\n.,;:")
    return " ".join(cleaned.split()).casefold()


def _row_matches_allele_attribution(row: Mapping[str, Any], attribution_key: str) -> bool:
    if not attribution_key:
        return False
    name_key = _attribution_comparison_key(row.get("name"))
    if name_key and attribution_key in name_key:
        return True
    fullname_attr = row.get("fullname_attribution")
    if isinstance(fullname_attr, Mapping):
        attr_val_key = _attribution_comparison_key(fullname_attr.get("value"))
        if attr_val_key and attribution_key in attr_val_key:
            return True
    return False


def _apply_allele_attribution_ranking(
    rows: List[Dict[str, Any]],
    attribution: Optional[str],
    *,
    preserve_literal_tier: bool,
) -> List[Dict[str, Any]]:
    """Apply normalized, apostrophe-insensitive attribution ranking stably across hydrated rows.

    On literal/gene-scoped paths (``preserve_literal_tier=True``), the pinned client's SQL
    ordering is preserved verbatim unless Python discovers an attribution match that SQL missed
    (for example, apostrophe mismatch). When Python adds a new attribution match, sorting uses
    the client's exact tiering: ``LEAST(literal_rank, 2)``, combined hint count descending,
    ``literal_rank`` ascending, then original order.
    """
    attribution_key = _attribution_comparison_key(attribution)
    if not attribution_key or not rows:
        return rows
    matched_flags: List[bool] = []
    any_match = False
    newly_matched = False
    for row in rows:
        reasons = row.get("match_reasons")
        already_matched = isinstance(reasons, list) and "full_name_attribution_text" in reasons
        matched = already_matched or _row_matches_allele_attribution(row, attribution_key)
        if matched and not already_matched:
            newly_matched = True
            if isinstance(reasons, list):
                reasons.append("full_name_attribution_text")
            else:
                row["match_reasons"] = ["full_name_attribution_text"]
        matched_flags.append(matched)
        if matched:
            any_match = True
    if not any_match:
        return rows
    if preserve_literal_tier and not newly_matched:
        return rows

    indexed = list(enumerate(zip(rows, matched_flags)))
    if preserve_literal_tier:
        def _sort_key(item: Tuple[int, Tuple[Dict[str, Any], bool]]) -> Tuple[int, int, int, int]:
            idx, (row, _matched) = item
            literal_rank = _CLIENT_LITERAL_RANK_BY_MATCH_TYPE.get(str(row.get("match_type") or ""), 4)
            reasons_list = row.get("match_reasons")
            hint_score = (
                len(_CLIENT_HINT_REASONS.intersection(reasons_list))
                if isinstance(reasons_list, list)
                else 0
            )
            return (min(literal_rank, 2), -hint_score, literal_rank, idx)
    else:
        def _sort_key(item: Tuple[int, Tuple[Dict[str, Any], bool]]) -> Tuple[int, int]:
            idx, (_row, matched) = item
            return (0 if matched else 1, idx)

    indexed.sort(key=_sort_key)
    return [row for _, (row, _) in indexed]


def _is_known_allele_functional_impact(
    impact: Optional[str],
    rows: Sequence[Mapping[str, Any]] = (),
) -> bool:
    if not isinstance(impact, str) or not impact.strip():
        return True
    impact_lower = impact.strip().casefold()
    if impact_lower in _KNOWN_ALLELE_FUNCTIONAL_IMPACTS_LOWER:
        return True
    for row in rows:
        impacts = row.get("functional_impacts")
        if isinstance(impacts, (list, tuple)):
            if any(isinstance(value, str) and value.strip().casefold() == impact_lower for value in impacts):
                return True
    return False


def _apply_unrecognized_functional_impact_warning(
    result: AgrQueryResult,
    impact: str,
) -> AgrQueryResult:
    cleaned = impact.strip()
    if not cleaned:
        return result
    suggestion = difflib.get_close_matches(
        cleaned.casefold(),
        [term.casefold() for term in _KNOWN_ALLELE_FUNCTIONAL_IMPACT_TERMS],
        n=1,
        cutoff=0.6,
    )
    canonical_suggestion = (
        next(
            (
                term
                for term in _KNOWN_ALLELE_FUNCTIONAL_IMPACT_TERMS
                if term.casefold() == suggestion[0]
            ),
            None,
        )
        if suggestion
        else None
    )
    note = (
        f"Warning: unrecognized allele_functional_impact {cleaned!r} did not match any known "
        "Alliance functional-impact vocabulary term and had no ranking effect."
    )
    if canonical_suggestion:
        note += f" Did you mean {canonical_suggestion!r}?"

    warnings = list(result.warnings or [])
    warning_code = f"unrecognized_allele_functional_impact:{cleaned}"
    if warning_code not in warnings:
        warnings.append(warning_code)
    result.warnings = warnings

    coverage = dict(result.coverage or {})
    unsupported = list(coverage.get("unsupported_hints") or [])
    if "allele_functional_impact" not in unsupported:
        unsupported.append("allele_functional_impact")
    coverage["unsupported_hints"] = unsupported
    coverage["unrecognized_functional_impact"] = cleaned
    result.coverage = coverage

    result.message = " ".join(filter(None, (result.message, note)))
    result.explanation = " ".join(filter(None, (result.explanation, note)))
    for attempt in result.lookup_attempts or []:
        attempt_cov = dict(attempt.get("coverage") or {})
        attempt_unsupported = list(attempt_cov.get("unsupported_hints") or [])
        if "allele_functional_impact" not in attempt_unsupported:
            attempt_unsupported.append("allele_functional_impact")
        attempt_cov["unsupported_hints"] = attempt_unsupported
        attempt_cov["unrecognized_functional_impact"] = cleaned
        attempt["coverage"] = attempt_cov
        attempt["explanation"] = " ".join(filter(None, (attempt.get("explanation"), note)))
    return result


def _apply_unverified_functional_impact_note(
    result: AgrQueryResult,
    impact: str,
) -> AgrQueryResult:
    cleaned = impact.strip()
    if not cleaned:
        return result
    note = (
        f"Note: allele_functional_impact {cleaned!r} is not in the static known term set and "
        "could not be verified against the Alliance functional-impact vocabulary because no "
        "direct SQL session was available."
    )
    warnings = list(result.warnings or [])
    warning_code = f"functional_impact_verification_unavailable:{cleaned}"
    if warning_code not in warnings:
        warnings.append(warning_code)
    result.warnings = warnings

    coverage = dict(result.coverage or {})
    coverage["functional_impact_verification_unavailable"] = True
    result.coverage = coverage

    result.message = " ".join(filter(None, (result.message, note)))
    result.explanation = " ".join(filter(None, (result.explanation, note)))
    for attempt in result.lookup_attempts or []:
        attempt_cov = dict(attempt.get("coverage") or {})
        attempt_cov["functional_impact_verification_unavailable"] = True
        attempt["coverage"] = attempt_cov
        attempt["explanation"] = " ".join(filter(None, (attempt.get("explanation"), note)))
    return result


def _allele_fuzzy_min_token_length() -> int:
    return _positive_env_int("AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH", 3)


def _allele_reference_default_limit() -> int:
    return _positive_env_int("AGR_ALLELE_REFERENCE_DEFAULT_LIMIT", 50)


def _allele_reference_max_limit() -> int:
    return _positive_env_int("AGR_ALLELE_REFERENCE_MAX_LIMIT", 200)


def _allele_query_timeout_ms() -> int:
    return _positive_env_int("AGR_ALLELE_QUERY_TIMEOUT_MS", 15000)


_ALLELE_REFERENCE_LOOKUP_SQL_TEXT = """
WITH matched_refs AS (
    SELECT r.id, r.curie, r.shortcitation
    FROM public.reference r
    WHERE r.curie = :ref_curie
      AND NULLIF(r.curie, '') IS NOT NULL
      AND NOT r.obsolete
      AND NOT r.internal
    UNION
    SELECT r.id, r.curie, r.shortcitation
    FROM public.crossreference cr
    JOIN public.reference_crossreference rc ON rc.crossreferences_id = cr.id
    JOIN public.reference r ON r.id = rc.reference_id
    WHERE cr.referencedcurie = :ref_curie
      AND NULLIF(r.curie, '') IS NOT NULL
      AND NOT cr.obsolete
      AND NOT cr.internal
      AND NOT r.obsolete
      AND NOT r.internal
)
SELECT id, curie, shortcitation
FROM matched_refs
ORDER BY curie ASC, id ASC
"""

_ALLELE_BY_REFERENCE_SQL_TEXT = """
SELECT
    COALESCE(NULLIF(be.primaryexternalid, ''), NULLIF(be.curie, '')) AS curie,
    ARRAY_AGG(DISTINCT r.curie ORDER BY r.curie)
        FILTER (WHERE NULLIF(r.curie, '') IS NOT NULL) AS matched_references
FROM public.allele_reference ar
JOIN public.reference r ON r.id = ar.references_id
JOIN public.allele a ON a.id = ar.allele_id
JOIN public.biologicalentity be ON be.id = a.id
LEFT JOIN public.ontologyterm taxon ON taxon.id = be.taxon_id
WHERE ar.references_id IN :ref_ids
  AND NOT r.obsolete
  AND NOT r.internal
  AND NOT be.obsolete
  AND NOT be.internal
  AND (NULLIF(be.primaryexternalid, '') IS NOT NULL OR NULLIF(be.curie, '') IS NOT NULL)
  AND (:taxon_curie IS NULL OR taxon.curie = :taxon_curie)
  AND (
      :gene_curie IS NULL OR EXISTS (
          SELECT 1
          FROM public.allelegeneassociation aga
          JOIN public.biologicalentity gb ON gb.id = aga.allelegeneassociationobject_id
          JOIN public.gene g ON g.id = gb.id
          JOIN public.vocabularyterm rel ON rel.id = aga.relation_id
          WHERE aga.alleleassociationsubject_id = be.id
            AND rel.name = 'is_allele_of'
            AND NOT aga.obsolete
            AND NOT aga.internal
            AND NOT gb.obsolete
            AND NOT gb.internal
            AND gb.taxon_id = be.taxon_id
            AND (gb.primaryexternalid = :gene_curie OR gb.curie = :gene_curie)
      )
  )
GROUP BY COALESCE(NULLIF(be.primaryexternalid, ''), NULLIF(be.curie, ''))
ORDER BY curie ASC
LIMIT :probe
"""


def _apply_reference_count_hydration_error(
    result: AgrQueryResult,
    hydration_status: Mapping[str, Any],
    *,
    method: str,
    curies: Sequence[str] = (),
) -> AgrQueryResult:
    """Surface a reference-count hydration failure without discarding discovered allele rows
    or overwriting completed lookup attempts."""
    if hydration_status.get("status") != "error":
        return result
    error_info = hydration_status.get("error") if isinstance(hydration_status.get("error"), Mapping) else {}
    note = (
        "Curated allele reference counts could not be hydrated due to a database failure; "
        "allele rows are retained without reference_count."
    )
    coverage = {
        **(result.coverage or {}),
        "reference_count_unavailable": True,
        "source_failed": True,
        "complete": False,
    }
    if error_info.get("category"):
        coverage["reference_count_error_category"] = error_info["category"]
    if error_info.get("sqlstate"):
        coverage["reference_count_sqlstate"] = error_info["sqlstate"]
    result.coverage = coverage
    warnings = list(result.warnings or [])
    if "reference_count_hydration_failed" not in warnings:
        warnings.append("reference_count_hydration_failed")
    result.warnings = warnings
    result.status = "error"
    result.lookup_status = LOOKUP_STATUS_TRANSIENT
    result.failure_classification = LOOKUP_STATUS_TRANSIENT
    result.message = " ".join(filter(None, (result.message, note)))
    result.explanation = " ".join(filter(None, (result.explanation, note)))
    for projection in result.result_projections or []:
        projection["projection_status"] = "candidate"
    # Preserve completed prior attempts (e.g. per-taxon exact symbol results) untouched
    # and append a separate hydration-stage failure attempt so audit trails stay truthful.
    hydration_curies = [str(curie) for curie in curies if curie]
    hydration_attempt = _lookup_attempt(
        method=method,
        attempted_query={
            "method": method,
            "lookup_stage": "hydrate_allele_reference_counts",
            "allele_curies": hydration_curies,
        },
        lookup_status=LOOKUP_STATUS_TRANSIENT,
        explanation=note,
        candidate_count=len(hydration_curies),
    )
    hydration_attempt["coverage"] = {
        "lookup_stage": "hydrate_allele_reference_counts",
        "reference_count_unavailable": True,
        "source_failed": True,
        "complete": False,
        **({"reference_count_error_category": error_info["category"]} if error_info.get("category") else {}),
        **({"reference_count_sqlstate": error_info["sqlstate"]} if error_info.get("sqlstate") else {}),
    }
    if error_info:
        hydration_attempt["error"] = dict(error_info)
    attempts = list(result.lookup_attempts or [])
    attempts.append(hydration_attempt)
    result.lookup_attempts = attempts
    return result


def _apply_mutation_description_hydration_error(
    result: AgrQueryResult,
    hydration_status: Mapping[str, Any],
    *,
    method: str,
    curies: Sequence[str] = (),
) -> AgrQueryResult:
    """Surface a mutation_description hydration failure without discarding discovered rows
    or overwriting completed lookup attempts."""
    if hydration_status.get("status") != "error":
        return result
    error_info = hydration_status.get("error") if isinstance(hydration_status.get("error"), Mapping) else {}
    note = (
        "Curated allele mutation_description notes could not be hydrated due to a database failure; "
        "allele rows are retained without mutation_description."
    )
    coverage = {
        **(result.coverage or {}),
        "mutation_description_unavailable": True,
        "source_failed": True,
        "complete": False,
    }
    if error_info.get("category"):
        coverage["mutation_description_error_category"] = error_info["category"]
    if error_info.get("sqlstate"):
        coverage["mutation_description_sqlstate"] = error_info["sqlstate"]
    result.coverage = coverage
    warnings = list(result.warnings or [])
    if "mutation_description_hydration_failed" not in warnings:
        warnings.append("mutation_description_hydration_failed")
    result.warnings = warnings
    result.status = "error"
    result.lookup_status = LOOKUP_STATUS_TRANSIENT
    result.failure_classification = LOOKUP_STATUS_TRANSIENT
    result.message = " ".join(filter(None, (result.message, note)))
    result.explanation = " ".join(filter(None, (result.explanation, note)))
    for projection in result.result_projections or []:
        projection["projection_status"] = "candidate"
    hydration_curies = [str(curie) for curie in curies if curie]
    hydration_attempt = _lookup_attempt(
        method=method,
        attempted_query={
            "method": method,
            "lookup_stage": "hydrate_allele_mutation_descriptions",
            "allele_curies": hydration_curies,
        },
        lookup_status=LOOKUP_STATUS_TRANSIENT,
        explanation=note,
        candidate_count=len(hydration_curies),
    )
    hydration_attempt["coverage"] = {
        "lookup_stage": "hydrate_allele_mutation_descriptions",
        "mutation_description_unavailable": True,
        "source_failed": True,
        "complete": False,
        **({"mutation_description_error_category": error_info["category"]} if error_info.get("category") else {}),
        **({"mutation_description_sqlstate": error_info["sqlstate"]} if error_info.get("sqlstate") else {}),
    }
    if error_info:
        hydration_attempt["error"] = dict(error_info)
    attempts = list(result.lookup_attempts or [])
    attempts.append(hydration_attempt)
    result.lookup_attempts = attempts
    return result


def _apply_functional_impact_check_error(
    result: AgrQueryResult,
    check_status: Mapping[str, Any],
    *,
    method: str,
    impact: str,
) -> AgrQueryResult:
    """Surface a transient DB failure during functional-impact vocabulary validation."""
    if check_status.get("status") != "error":
        return result
    error_info = check_status.get("error") if isinstance(check_status.get("error"), Mapping) else {}
    note = (
        f"Allele functional-impact term {impact!r} could not be verified against the curation "
        "database vocabulary due to a database failure; allele rows are retained."
    )
    coverage = {
        **(result.coverage or {}),
        "functional_impact_check_unavailable": True,
        "source_failed": True,
        "complete": False,
    }
    if error_info.get("category"):
        coverage["functional_impact_error_category"] = error_info["category"]
    if error_info.get("sqlstate"):
        coverage["functional_impact_sqlstate"] = error_info["sqlstate"]
    result.coverage = coverage
    warnings = list(result.warnings or [])
    if "functional_impact_check_failed" not in warnings:
        warnings.append("functional_impact_check_failed")
    result.warnings = warnings
    result.status = "error"
    result.lookup_status = LOOKUP_STATUS_TRANSIENT
    result.failure_classification = LOOKUP_STATUS_TRANSIENT
    result.message = " ".join(filter(None, (result.message, note)))
    result.explanation = " ".join(filter(None, (result.explanation, note)))
    for projection in result.result_projections or []:
        projection["projection_status"] = "candidate"
    check_attempt = _lookup_attempt(
        method=method,
        attempted_query={
            "method": method,
            "lookup_stage": "check_allele_functional_impact",
            "allele_functional_impact": impact,
        },
        lookup_status=LOOKUP_STATUS_TRANSIENT,
        explanation=note,
        candidate_count=0,
    )
    check_attempt["coverage"] = {
        "lookup_stage": "check_allele_functional_impact",
        "functional_impact_check_unavailable": True,
        "source_failed": True,
        "complete": False,
        **({"functional_impact_error_category": error_info["category"]} if error_info.get("category") else {}),
        **({"functional_impact_sqlstate": error_info["sqlstate"]} if error_info.get("sqlstate") else {}),
    }
    if error_info:
        check_attempt["error"] = dict(error_info)
    attempts = list(result.lookup_attempts or [])
    attempts.append(check_attempt)
    result.lookup_attempts = attempts
    return result


def _apply_allele_hydration_errors(
    result: AgrQueryResult,
    supplementary_status: Mapping[str, Any],
    *,
    method: str,
    curies: Sequence[str] = (),
    impact: Optional[str] = None,
) -> AgrQueryResult:
    ref_status = supplementary_status.get("reference_count")
    if isinstance(ref_status, Mapping):
        _apply_reference_count_hydration_error(result, ref_status, method=method, curies=curies)
    note_status = supplementary_status.get("mutation_description")
    if isinstance(note_status, Mapping):
        _apply_mutation_description_hydration_error(result, note_status, method=method, curies=curies)
    impact_status = supplementary_status.get("functional_impact_check")
    if isinstance(impact_status, Mapping) and impact:
        _apply_functional_impact_check_error(result, impact_status, method=method, impact=impact)
    return result


def _get_alleles_by_reference(
    db: Any,
    *,
    reference_id: Optional[str],
    data_provider: Optional[str],
    taxon_id: Optional[str],
    gene_id: Optional[str],
    gene_symbol: Optional[str],
    limit: Optional[int],
    discovery_limit: Optional[int],
    allele_attribution: Optional[str],
    allele_functional_impact: Optional[str],
) -> AgrQueryResult:
    """Read-only lookup of active alleles linked to a cited reference via public.allele_reference."""
    method = "get_alleles_by_reference"
    normalized_ref = _normalize_reference_curie(reference_id)
    if not normalized_ref:
        return _err(
            "get_alleles_by_reference requires reference_id as a reference CURIE "
            "(for example PMID:29532590, AGRKB:101000000314865, MGI:6391234, DOI:10.1002/...) "
            "or a bare numeric PMID.",
            method=method,
            attempted_query=_attempt_query(
                method,
                reference_id=reference_id,
                data_provider=data_provider,
                taxon_id=taxon_id,
                gene_id=gene_id,
                gene_symbol=gene_symbol,
            ),
        )

    taxon = taxon_id.strip() if isinstance(taxon_id, str) and taxon_id.strip() else None
    if data_provider:
        provider_taxon = PROVIDER_TO_TAXON.get(data_provider)
        if not provider_taxon:
            return _err(
                f"Unknown data_provider: {data_provider}",
                method=method,
                attempted_query=_attempt_query(
                    method,
                    reference_id=normalized_ref,
                    data_provider=data_provider,
                    taxon_id=taxon,
                    gene_id=gene_id,
                    gene_symbol=gene_symbol,
                ),
            )
        if taxon and taxon != provider_taxon:
            return _err(
                "taxon_id conflicts with data_provider",
                method=method,
                attempted_query=_attempt_query(
                    method,
                    reference_id=normalized_ref,
                    data_provider=data_provider,
                    taxon_id=taxon,
                    gene_id=gene_id,
                    gene_symbol=gene_symbol,
                ),
            )
        taxon = provider_taxon

    if gene_id and gene_symbol:
        return _err(
            "Supply gene_id or gene_symbol for allele scope, not both",
            method=method,
            attempted_query=_attempt_query(
                method,
                reference_id=normalized_ref,
                data_provider=data_provider,
                taxon_id=taxon,
                gene_id=gene_id,
                gene_symbol=gene_symbol,
            ),
        )

    default_limit = _allele_reference_default_limit()
    global_hard_max = _positive_env_int("AGR_HARD_MAX", 500)
    max_limit = min(_allele_reference_max_limit(), global_hard_max)
    effective_default = min(default_limit, max_limit)
    limit_warnings: List[str] = []
    if limit is None:
        limit_value = effective_default
        if default_limit > max_limit:
            limit_warnings.append(f"limit_capped_at:{max_limit}")
    elif isinstance(limit, bool):
        limit_value = effective_default
        limit_warnings.append(f"invalid_limit_defaulted:{limit_value}")
    else:
        try:
            limit_int = int(limit)
        except (TypeError, ValueError):
            limit_int = effective_default
            limit_warnings.append(f"invalid_limit_defaulted:{limit_int}")
        if limit_int <= 0:
            limit_int = effective_default
            limit_warnings.append(f"non_positive_limit_defaulted:{limit_int}")
        if limit_int > max_limit:
            limit_warnings.append(f"limit_capped_at:{max_limit}")
            limit_int = max_limit
        limit_value = limit_int

    budget = discovery_limit if discovery_limit is not None else _positive_env_int("AGR_ALLELE_DISCOVERY_LIMIT", 200)
    discovery_max = _positive_env_int("AGR_ALLELE_DISCOVERY_MAX", 1000)
    if isinstance(budget, bool) or not isinstance(budget, int) or not 1 <= budget <= discovery_max:
        return _err(
            "discovery_limit must be positive and within AGR_ALLELE_DISCOVERY_MAX",
            method=method,
            attempted_query=_attempt_query(
                method,
                reference_id=normalized_ref,
                data_provider=data_provider,
                taxon_id=taxon,
                gene_id=gene_id or gene_symbol,
                limit=limit_value,
            ),
        )

    attempted = _attempt_query(
        method,
        reference_id=normalized_ref,
        data_provider=data_provider,
        taxon_id=taxon,
        gene_id=gene_id or gene_symbol,
        limit=limit_value,
    )

    gene_scope = None
    gene_curie: Optional[str] = None
    gene_input = (gene_id or gene_symbol or "").strip() or None
    if gene_input:
        gene_scope = _resolve_allele_gene_scope(db, gene_input, taxon, budget)
        if gene_scope["status"] != "resolved":
            err_result = _err(
                f"Gene scope {gene_scope['status']}: {gene_scope['reason']} "
                "This is not an allele no-match result.",
                method=method,
                attempted_query=attempted,
                failure_classification=(
                    LOOKUP_STATUS_AMBIGUOUS
                    if gene_scope["status"] in {"ambiguous", "incomplete"}
                    else LOOKUP_STATUS_BLOCKED
                ),
            )
            err_result.coverage = {
                "gene_scope": gene_scope,
                "allele_search_performed": False,
                "retrieval_method": "cited_reference",
            }
            for attempt in err_result.lookup_attempts or []:
                attempt["coverage"] = err_result.coverage
            return _report_unsupported_allele_hints(
                err_result, allele_attribution, allele_functional_impact
            )
        gene_curie = gene_scope["canonical_id"]
        taxon = gene_scope["taxon"]

    try:
        from sqlalchemy import bindparam, text

        session = create_db_session(db)
        if session is None:
            raise RuntimeError("Allele reference lookup session unavailable")
    except Exception as exc:
        error_info = _structured_error_payload(exc)
        logger.warning(
            "Allele reference lookup setup failed (reference_id=%s, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
            normalized_ref,
            error_info.get("type"),
            error_info.get("cause_type"),
            error_info.get("category"),
            error_info.get("sqlstate"),
        )
        err_result = _err(
            _allele_failure_message("Cited-reference allele lookup", error_info),
            method=method,
            attempted_query=attempted,
            failure_classification=LOOKUP_STATUS_TRANSIENT,
            error=exc,
        )
        err_result.coverage = {
            "retrieval_method": "cited_reference",
            "source_failed": True,
            **({"gene_scope": gene_scope} if gene_scope else {}),
            **({"error_category": error_info["category"]} if error_info.get("category") else {}),
            **({"sqlstate": error_info["sqlstate"]} if error_info.get("sqlstate") else {}),
        }
        for attempt in err_result.lookup_attempts or []:
            attempt["coverage"] = err_result.coverage
        return _report_unsupported_allele_hints(
            err_result, allele_attribution, allele_functional_impact
        )

    try:
        session.execute(
            text("SELECT set_config('statement_timeout', :timeout, true)"),
            {"timeout": str(_allele_query_timeout_ms())},
        )
        ref_sql = text(_ALLELE_REFERENCE_LOOKUP_SQL_TEXT)
        ref_rows = session.execute(ref_sql, {"ref_curie": normalized_ref}).fetchall()
        matched_refs = [
            {
                "id": int(row[0]),
                "curie": str(row[1]) if row[1] is not None else None,
                "short_citation": str(row[2]) if row[2] is not None else None,
            }
            for row in ref_rows
        ]
        matched_refs_meta = [
            {
                "curie": ref["curie"],
                **({"short_citation": ref["short_citation"]} if ref["short_citation"] else {}),
            }
            for ref in matched_refs
            if ref["curie"]
        ]

        if not matched_refs:
            coverage = {
                "retrieval_method": "cited_reference",
                "reference_found": False,
                "matched_references": [],
                "discovered_count": 0,
                "returned_count": 0,
                "limit": limit_value,
                "display_capped": False,
                "result_capped": False,
                "complete": True,
                "detail_missing_count": 0,
                "unsupported_hints": [],
                **({"gene_scope": gene_scope} if gene_scope else {}),
            }
            message = (
                f"Reference {normalized_ref!r} was not found in the Alliance Curation Database. "
                "Absence of a reference record does not establish that an allele is absent from the database."
            )
            result = _lookup_response(
                method=method,
                data=[],
                count=0,
                warnings=limit_warnings,
                message=message,
                attempted_query=attempted,
                coverage=coverage,
            )
            return _report_unsupported_allele_hints(
                result, allele_attribution, allele_functional_impact
            )

        ref_ids = [ref["id"] for ref in matched_refs]
        allele_sql = text(_ALLELE_BY_REFERENCE_SQL_TEXT).bindparams(
            bindparam("ref_ids", expanding=True)
        )
        allele_rows = session.execute(
            allele_sql,
            {
                "ref_ids": ref_ids,
                "taxon_curie": taxon,
                "gene_curie": gene_curie,
                "probe": limit_value + 1,
            },
        ).fetchall()
    except Exception as exc:
        error_info = _structured_error_payload(exc)
        logger.warning(
            "Allele reference lookup query failed (reference_id=%s, taxon=%s, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
            normalized_ref,
            taxon,
            error_info.get("type"),
            error_info.get("cause_type"),
            error_info.get("category"),
            error_info.get("sqlstate"),
        )
        err_result = _err(
            _allele_failure_message("Cited-reference allele lookup", error_info),
            method=method,
            attempted_query=attempted,
            failure_classification=LOOKUP_STATUS_TRANSIENT,
            error=exc,
        )
        err_result.coverage = {
            "retrieval_method": "cited_reference",
            "source_failed": True,
            **({"gene_scope": gene_scope} if gene_scope else {}),
            **({"error_category": error_info["category"]} if error_info.get("category") else {}),
            **({"sqlstate": error_info["sqlstate"]} if error_info.get("sqlstate") else {}),
        }
        for attempt in err_result.lookup_attempts or []:
            attempt["coverage"] = err_result.coverage
        return _report_unsupported_allele_hints(
            err_result, allele_attribution, allele_functional_impact
        )
    finally:
        session.close()

    matched_entries: List[Tuple[str, List[str]]] = []
    for row in allele_rows:
        if not row or not row[0]:
            continue
        allele_curie = str(row[0])
        raw_refs = row[1] if len(row) > 1 and row[1] else None
        if isinstance(raw_refs, (list, tuple)):
            allele_ref_curies = [str(ref).strip() for ref in raw_refs if ref is not None and str(ref).strip()]
        elif isinstance(raw_refs, str) and raw_refs.strip():
            allele_ref_curies = [raw_refs.strip()]
        else:
            allele_ref_curies = []
        matched_entries.append((allele_curie, allele_ref_curies))

    display_capped = len(matched_entries) > limit_value
    page_entries = matched_entries[:limit_value]
    page_curies = [curie for curie, _ in page_entries]
    refs_by_allele = {curie: refs for curie, refs in page_entries}

    if not page_curies:
        coverage = {
            "retrieval_method": "cited_reference",
            "reference_found": True,
            "matched_references": matched_refs_meta,
            "discovered_count": 0,
            "returned_count": 0,
            "limit": limit_value,
            "display_capped": False,
            "result_capped": False,
            "complete": True,
            "detail_missing_count": 0,
            "unsupported_hints": [],
            **({"gene_scope": gene_scope} if gene_scope else {}),
        }
        ref_label = matched_refs_meta[0]["curie"] if matched_refs_meta else normalized_ref
        message = (
            f"Reference {normalized_ref!r} ({ref_label}) was found in the Alliance Curation Database, "
            "but 0 active alleles are linked to it in the searched scope."
        )
        if gene_curie:
            message += (
                " Note: transgenes and recombinase lines often lack an is_allele_of gene link; "
                "re-query without gene_id/gene_symbol if checking for a transgene."
            )
        result = _lookup_response(
            method=method,
            data=[],
            count=0,
            warnings=limit_warnings,
            message=message,
            attempted_query=attempted,
            coverage=coverage,
        )
        return _report_unsupported_allele_hints(
            result, allele_attribution, allele_functional_impact
        )

    details, detail_failures = _fetch_allele_details_bulk(db, page_curies)
    detail_transient_failures = [
        failure
        for errors in detail_failures.values()
        for failure in errors
        if failure.get("lookup_status") == LOOKUP_STATUS_TRANSIENT
    ]
    detail_error_info: Optional[Dict[str, Any]] = None
    source_failed = bool(detail_transient_failures)
    if detail_transient_failures:
        first_exc = next(
            (
                f.get("error")
                for f in detail_transient_failures
                if isinstance(f.get("error"), BaseException)
            ),
            None,
        )
        if first_exc is not None:
            detail_error_info = _structured_error_payload(first_exc)

    rows: List[Dict[str, Any]] = []
    for curie in page_curies:
        detail = details.get(curie)
        if not detail:
            continue
        row = dict(detail)
        if "fullname_attribution" not in row:
            row["fullname_attribution"] = _extract_fullname_attribution(
                row.get("name"), row.get("taxon") or ""
            )
        allele_refs = list(refs_by_allele.get(curie) or [])
        row["match_type"] = "cited_reference"
        row["matched_reference"] = allele_refs[0] if allele_refs else None
        row["matched_references"] = allele_refs
        row["match_reasons"] = ["cited_reference_allele_link"]
        row["identity_status"] = "unconfirmed"
        rows.append(row)

    supplementary_status = _hydrate_allele_supplementary_facts(
        db,
        rows,
        timeout_ms=_allele_query_timeout_ms(),
        max_notes=_allele_mutation_description_max_notes(),
        max_chars=_allele_mutation_description_max_chars(),
    )
    rows, invalid_curies = _validate_curie_list(rows)
    if invalid_curies:
        limit_warnings.append(f"invalid_curie_prefixes:{invalid_curies}")

    detail_missing_count = len(page_curies) - len(rows)
    provenance_missing_count = sum(1 for row in rows if not row.get("matched_references"))
    if provenance_missing_count:
        limit_warnings.append(f"cited_reference_provenance_missing:{provenance_missing_count}")
    coverage = {
        "retrieval_method": "cited_reference",
        "reference_found": True,
        "matched_references": matched_refs_meta,
        "discovered_count": len(page_curies),
        "returned_count": len(rows),
        "limit": limit_value,
        "display_capped": display_capped,
        "result_capped": display_capped,
        "complete": (
            not display_capped
            and not source_failed
            and detail_missing_count == 0
            and provenance_missing_count == 0
        ),
        "detail_missing_count": detail_missing_count,
        "provenance_missing_count": provenance_missing_count,
        "unsupported_hints": [],
        **({"gene_scope": gene_scope} if gene_scope else {}),
        **({"source_failed": True} if source_failed else {}),
        **(
            {"error_category": detail_error_info["category"]}
            if detail_error_info and detail_error_info.get("category")
            else {}
        ),
        **(
            {"sqlstate": detail_error_info["sqlstate"]}
            if detail_error_info and detail_error_info.get("sqlstate")
            else {}
        ),
    }
    matched_ref_summary = (
        ", ".join(ref["curie"] for ref in matched_refs_meta)
        if matched_refs_meta
        else normalized_ref
    )
    message = (
        f"Reference {normalized_ref!r} ({matched_ref_summary}) linked {len(rows)} active allele candidate(s) "
        f"in the searched scope (display capped: {display_capped}; missing details: {detail_missing_count}). "
        "Cited-reference links are corroborating evidence and candidate discovery only — never blind "
        "auto-resolution, because a cited paper may index multiple lines, derivative alleles, or unrelated "
        "background alleles, or omit alleles used in its methods. Verify gene, species, allele design, "
        "and attribution against the paper before resolving."
    )
    if display_capped:
        message += (
            f" To inspect remaining rows beyond limit={limit_value}, run a new "
            "get_alleles_by_reference call without lookup_ref using a higher limit "
            "(result_offset only pages already-returned rows)."
        )
    if source_failed:
        message += " Detail retrieval failed for part or all of the linked allele set."

    lightweight = [
        {key: row.get(key) for key in ("curie", "symbol", "taxon", "match_type")}
        for row in rows
    ]
    payload = _lookup_response_payload(
        method=method,
        data=lightweight,
        count=len(rows),
        attempted_query=attempted,
        message=message,
    )
    payload["data"] = rows
    payload["coverage"] = coverage
    payload["warnings"] = limit_warnings or None
    if source_failed:
        payload["lookup_status"] = LOOKUP_STATUS_TRANSIENT
        payload["failure_classification"] = LOOKUP_STATUS_TRANSIENT
    elif rows or detail_missing_count:
        # Cited-reference links are candidates, never automatic confirmations.
        payload["lookup_status"] = LOOKUP_STATUS_AMBIGUOUS
        payload["failure_classification"] = LOOKUP_STATUS_AMBIGUOUS
    for projection in payload.get("result_projections") or []:
        projection["projection_status"] = "candidate"
    for attempt in payload.get("lookup_attempts") or []:
        attempt["lookup_status"] = payload["lookup_status"]
        attempt["coverage"] = coverage
        if detail_error_info is not None:
            attempt["error"] = dict(detail_error_info)
        attempt.pop("resolved_id", None)
        attempt.pop("resolved_label", None)
        if attempt.get("target_projection"):
            attempt["target_projection"]["projection_status"] = "candidate"
    result = _ok(**payload)
    if source_failed:
        result.status = "error"
    _apply_allele_hydration_errors(
        result,
        supplementary_status,
        method=method,
        curies=[row.get("curie") for row in rows if isinstance(row, Mapping) and row.get("curie")],
    )
    return _report_unsupported_allele_hints(
        result, allele_attribution, allele_functional_impact
    )


def _is_fuzzy_trigram_query_eligible(search_pattern: str) -> bool:
    """Require at least one alphanumeric token long enough for selective pg_trgm lookup."""
    min_len = _allele_fuzzy_min_token_length()
    stripped = _SUP_TAG_RE.sub(" ", search_pattern)
    tokens = _FUZZY_ALNUM_TOKEN_RE.findall(stripped)
    return bool(tokens) and max(len(token) for token in tokens) >= min_len


def _allele_failure_message(prefix: str, error_info: Mapping[str, Any]) -> str:
    category = error_info.get("category")
    if category in {"query_timeout", "timeout"}:
        return f"{prefix} timed out"
    if category == "query_canceled":
        return f"{prefix} was canceled"
    return f"{prefix} failed"


def _rich_allele_search(
    db: Any, *, symbol: str, taxon: Optional[str], gene: Optional[str],
    attribution: Optional[str], impact: Optional[str], include_synonyms: bool,
    limit: int, discovery_limit: int,
) -> AgrQueryResult:
    """Keep rich facts once in data; retain small canonical candidate projections."""
    query = _attempt_query("search_alleles", allele_symbol=symbol, taxon_id=taxon,
        gene_id=gene, allele_attribution=attribution, allele_functional_impact=impact,
        include_synonyms=include_synonyms, limit=limit, discovery_limit=discovery_limit)
    gene_scope = None
    if gene:
        gene_scope = _resolve_allele_gene_scope(db, gene, taxon, discovery_limit)
        if gene_scope["status"] != "resolved":
            result = _err(
                f"Gene scope {gene_scope['status']}: {gene_scope['reason']} This is not an allele no-match result.",
                method="search_alleles", attempted_query=query,
                failure_classification=(LOOKUP_STATUS_AMBIGUOUS
                    if gene_scope["status"] in {"ambiguous", "incomplete"} else LOOKUP_STATUS_BLOCKED),
            )
            result.coverage = {"gene_scope": gene_scope, "allele_search_performed": False}
            for attempt in result.lookup_attempts or []:
                attempt["coverage"] = result.coverage
            return result
        gene = gene_scope["canonical_id"]
        taxon = gene_scope["taxon"]
    def _literal_search_error(exc: BaseException, *, stage: str) -> AgrQueryResult:
        error_info = _structured_error_payload(exc)
        logger.warning(
            "%s failed (taxon=%s, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
            stage,
            taxon,
            error_info.get("type"),
            error_info.get("cause_type"),
            error_info.get("category"),
            error_info.get("sqlstate"),
        )
        err_result = _err(
            _allele_failure_message("Allele search", error_info),
            method="search_alleles",
            attempted_query=query,
            failure_classification=LOOKUP_STATUS_TRANSIENT,
            error=exc,
        )
        err_result.coverage = {
            "retrieval_method": "gene_scoped" if gene else "literal",
            "source_failed": True,
            **({"gene_scope": gene_scope} if gene_scope else {}),
            **({"error_category": error_info["category"]} if error_info.get("category") else {}),
            **({"sqlstate": error_info["sqlstate"]} if error_info.get("sqlstate") else {}),
        }
        for attempt in err_result.lookup_attempts or []:
            attempt["coverage"] = err_result.coverage
        return err_result

    normalized_attribution = _normalize_allele_attribution(attribution)
    # When allele_attribution is supplied, request the bounded discovery pool in one call
    # (the pinned client already hydrates the full discovered pool before slicing) so
    # apostrophe-insensitive attribution ranking runs consistently across all discovered
    # candidates regardless of display limit without an extra DB round-trip.
    fetch_limit = max(limit, discovery_limit) if normalized_attribution else limit
    try:
        result = db.search_allele_candidates(symbol, taxon_curie=taxon, gene_identifier=gene,
            attribution_hint=normalized_attribution, functional_impact_hint=impact,
            include_synonyms=include_synonyms, limit=fetch_limit, discovery_limit=discovery_limit)
    except Exception as exc:
        return _literal_search_error(exc, stage="Allele literal search")
    rows = result["candidates"]
    coverage = dict(result["coverage"])
    matched_query_variant: Optional[str] = None
    has_literal_match = any(
        row.get("match_type") in _LITERAL_ALLELE_MATCH_TYPES for row in rows
    )
    # Trigger normalized literal fallback whenever a non-empty literal symbol produced no
    # literal match (including gene-scoped calls that only returned gene_association rows).
    if symbol.strip() and not has_literal_match and not coverage.get("detail_missing_count"):
        for query_variant in _allele_literal_query_variants(symbol):
            try:
                variant_result = db.search_allele_candidates(
                    query_variant,
                    taxon_curie=taxon,
                    gene_identifier=gene,
                    attribution_hint=normalized_attribution,
                    functional_impact_hint=impact,
                    include_synonyms=include_synonyms,
                    limit=fetch_limit,
                    discovery_limit=discovery_limit,
                )
            except Exception as exc:
                return _literal_search_error(exc, stage="Allele normalized literal retry")
            variant_rows = variant_result["candidates"]
            variant_has_literal = any(
                row.get("match_type") in _LITERAL_ALLELE_MATCH_TYPES for row in variant_rows
            )
            if variant_has_literal or (
                not rows and (variant_rows or variant_result["coverage"].get("detail_missing_count"))
            ):
                rows = variant_rows
                coverage = dict(variant_result["coverage"])
                matched_query_variant = query_variant
                coverage["matched_query_variant"] = query_variant
                break
    if normalized_attribution:
        coverage["display_limit"] = limit
        if rows:
            pool_rows = _apply_allele_attribution_ranking(
                list(rows), normalized_attribution, preserve_literal_tier=True
            )
            rows = pool_rows[:limit]
            coverage["returned_count"] = len(rows)
            coverage["display_capped"] = (
                bool(coverage.get("display_capped")) or len(pool_rows) > limit
            )
    if gene_scope:
        coverage["gene_scope"] = gene_scope
    # Retain existing fuzzy discovery only when literal search found nothing.
    # An explicit gene scope must not escape to unrelated fuzzy candidates.
    retrieval_method = "gene_scoped" if gene else "literal"
    detail_error_info: Optional[Dict[str, Any]] = None
    if not rows and not gene and not coverage.get("detail_missing_count"):
        fuzzy_pattern = _transliterate_greek_letters(
            _normalize_allele_punctuation_and_glyphs(symbol),
            _GREEK_FULL_TRANSLITERATION,
        )
        if not _is_fuzzy_trigram_query_eligible(fuzzy_pattern):
            coverage["fuzzy_skipped_reason"] = "query_too_short_for_trigram"
        else:
            retrieval_method = "fuzzy_trigram"
            try:
                matches = _search_alleles_fuzzy_via_db(db, search_pattern=fuzzy_pattern,
                    taxon_curie=taxon, include_synonyms=include_synonyms, limit=discovery_limit + 1)
            except Exception as exc:
                error_info = _structured_error_payload(exc)
                result = _err(_allele_failure_message("Fuzzy allele search", error_info),
                              method="search_alleles", attempted_query=query,
                              failure_classification=LOOKUP_STATUS_TRANSIENT, error=exc)
                result.coverage = {
                    "retrieval_method": retrieval_method,
                    "source_failed": True,
                    **({"error_category": error_info["category"]} if error_info.get("category") else {}),
                    **({"sqlstate": error_info["sqlstate"]} if error_info.get("sqlstate") else {}),
                }
                for attempt in result.lookup_attempts or []:
                    attempt["coverage"] = result.coverage
                return _report_unsupported_allele_hints(result, attribution, impact)
            discovered = matches[:discovery_limit]
            details, failures = _fetch_allele_details_bulk(db, [m["entity_curie"] for m in discovered])
            detail_transient_failures = [
                f
                for errors in failures.values()
                for f in errors
                if f.get("lookup_status") == LOOKUP_STATUS_TRANSIENT
            ]
            if detail_transient_failures:
                coverage["source_failed"] = True
                first_exc = next(
                    (f.get("error") for f in detail_transient_failures if isinstance(f.get("error"), BaseException)),
                    None,
                )
                if first_exc is not None:
                    detail_error_info = _structured_error_payload(first_exc)
                    if detail_error_info.get("category"):
                        coverage["error_category"] = detail_error_info["category"]
                    if detail_error_info.get("sqlstate"):
                        coverage["sqlstate"] = detail_error_info["sqlstate"]
            rows = []
            for match in discovered:
                detail = details.get(match["entity_curie"])
                if not detail:
                    continue
                row = {**detail, "match_type": match["match_type"], "matched_text": match.get("entity"),
                       "identity_status": "unconfirmed", "match_reasons": ["fuzzy_text_similarity"]}
                enrich_with_match_context(row, match.get("entity") or symbol, row.get("symbol"), "allele")
                rows.append(row)
            # Rank hydrated fuzzy/unscoped candidates (including transgenes with empty genes: [])
            # by normalized allele_attribution BEFORE applying the display cap.
            if normalized_attribution and rows:
                rows = _apply_allele_attribution_ranking(
                    rows, normalized_attribution, preserve_literal_tier=False
                )
            coverage.update(discovered_count=len(discovered), returned_count=min(len(rows), limit),
                discovery_capped=len(matches) > discovery_limit, display_capped=len(rows) > limit,
                detail_missing_count=len(discovered) - len(rows))
            rows = rows[:limit]
    need_impact_db_check = (
        impact.strip()
        if isinstance(impact, str)
        and impact.strip()
        and not _is_known_allele_functional_impact(impact, rows)
        else None
    )
    supplementary_status = _hydrate_allele_supplementary_facts(
        db,
        rows,
        timeout_ms=_allele_query_timeout_ms(),
        max_notes=_allele_mutation_description_max_notes(),
        max_chars=_allele_mutation_description_max_chars(),
        check_functional_impact=need_impact_db_check,
    )
    rows, invalid_curies = _validate_curie_list(rows)
    coverage["retrieval_method"] = retrieval_method
    coverage["unsupported_hints"] = []
    message = (
        f"Retrieval method: {retrieval_method}. "
        f"Discovered {coverage['discovered_count']} candidate(s) within discovery budget {discovery_limit}; "
        f"returned {len(rows)}. Discovery capped: {coverage['discovery_capped']}; "
        f"display capped: {coverage['display_capped']}; missing details: {coverage.get('detail_missing_count', 0)}. "
        "Counts are not an exact database total. Ranking and missing annotations do not confirm or exclude "
        "paper identity. When coverage is capped or clues remain unexplained, a paper-supported gene_id "
        "or gene_symbol can scope a continuation with no allele_symbol, or with literal design text. "
        "The gene-scoped query supports attribution and functional-impact ranking. "
        "Search results already include database record details: use the returned full name, "
        "synonyms, genes, taxon, attribution, mutation_description and structured annotations for comparison. "
        "Do not reread an already returned record solely to confirm its ID or repeat facts "
        "that are present. Use get_allele_by_id for unseen IDs, missing required facts, "
        "conflicting records or an explicit freshness requirement. Missing or capped "
        "annotations are not complete evidence; another read may still leave them unknown. "
        "An ID read confirms database existence, not identity with the source mention. "
        "Preserve unresolved supplier, gene, taxon and allele-design questions."
    )
    if coverage.get("display_capped"):
        message += (
            f" To inspect remaining rows beyond limit={limit}, run a new search_alleles call "
            "without lookup_ref using a higher limit (result_offset only pages already-returned rows)."
        )
    if coverage.get("source_failed"):
        if detail_error_info and detail_error_info.get("category") in {"query_timeout", "timeout"}:
            message += " Detail retrieval timed out for part or all of the fuzzy candidate pool."
        elif detail_error_info and detail_error_info.get("category") == "query_canceled":
            message += " Detail retrieval was canceled for part or all of the fuzzy candidate pool."
        else:
            message += " Detail retrieval failed for part or all of the fuzzy candidate pool."
    lightweight = [{key: row.get(key) for key in ("curie", "symbol", "taxon", "match_type")} for row in rows]
    payload = _lookup_response_payload(method="search_alleles", data=lightweight, count=len(rows),
        attempted_query=query, message=message)
    payload["data"] = rows
    payload["coverage"] = coverage
    payload["warnings"] = [f"invalid_curie_prefixes:{invalid_curies}"] if invalid_curies else None
    if coverage.get("source_failed"):
        # Keep any hydrated rows and report the source failure to the tool runtime.
        payload["lookup_status"] = LOOKUP_STATUS_TRANSIENT
        payload["failure_classification"] = LOOKUP_STATUS_TRANSIENT
    elif rows or coverage.get("detail_missing_count"):
        payload["lookup_status"] = LOOKUP_STATUS_AMBIGUOUS
        payload["failure_classification"] = LOOKUP_STATUS_AMBIGUOUS
    for projection in payload.get("result_projections") or []:
        projection["projection_status"] = "candidate"
    for attempt in payload.get("lookup_attempts") or []:
        attempt["lookup_status"] = payload["lookup_status"]
        attempt["coverage"] = coverage
        if detail_error_info is not None:
            attempt["error"] = dict(detail_error_info)
        attempt.pop("resolved_id", None)
        attempt.pop("resolved_label", None)
        if attempt.get("target_projection"):
            attempt["target_projection"]["projection_status"] = "candidate"
    result = _ok(**payload)
    if coverage.get("source_failed"):
        result.status = "error"
    _apply_allele_hydration_errors(
        result,
        supplementary_status,
        method="search_alleles",
        curies=[row.get("curie") for row in rows if isinstance(row, Mapping) and row.get("curie")],
        impact=need_impact_db_check,
    )
    if retrieval_method == "fuzzy_trigram":
        # allele_attribution is applied on hydrated fuzzy candidates; only impact remains unsupported.
        _report_unsupported_allele_hints(result, None, impact)
    impact_check = supplementary_status.get("functional_impact_check")
    if need_impact_db_check and isinstance(impact_check, Mapping):
        impact_check_status = impact_check.get("status")
        if impact_check_status == "invalid":
            _apply_unrecognized_functional_impact_warning(result, need_impact_db_check)
        elif impact_check_status == "skipped_no_session":
            _apply_unverified_functional_impact_note(result, need_impact_db_check)
    return result


def _report_unsupported_allele_hints(result, attribution, impact):
    supplied = {key: value for key, value in (
        ("allele_attribution", attribution), ("allele_functional_impact", impact)
    ) if value}
    if supplied:
        note = f"Unsupported hints for this attempt: {', '.join(supplied)}."
        result.coverage = {**(result.coverage or {}), "unsupported_hints": list(supplied)}
        result.message = " ".join(filter(None, (result.message, note)))
        result.explanation = " ".join(filter(None, (result.explanation, note)))
        for attempt in result.lookup_attempts or []:
            attempt["attempted_query"].update(supplied)
            attempt["coverage"] = {**(attempt.get("coverage") or {}), "unsupported_hints": list(supplied)}
            attempt["explanation"] = " ".join(filter(None, (attempt.get("explanation"), note)))
    return result


def _search_alleles_fuzzy_via_db(
    db: Any,
    *,
    search_pattern: str,
    taxon_curie: Optional[str],
    include_synonyms: bool,
    limit: int,
) -> List[Dict[str, Any]]:
    """Use database trigram similarity as a generic fallback for allele search."""
    if not _is_fuzzy_trigram_query_eligible(search_pattern):
        return []
    session = None
    try:
        from sqlalchemy import text

        session = create_db_session(db)
        if session is None:
            raise RuntimeError("Allele fuzzy search session unavailable")
    except Exception as exc:
        error_info = _structured_error_payload(exc)
        logger.warning(
            "Allele fuzzy search setup failed (taxon=%s, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
            taxon_curie,
            error_info.get("type"),
            error_info.get("cause_type"),
            error_info.get("category"),
            error_info.get("sqlstate"),
        )
        raise RuntimeError("Allele fuzzy search setup failed") from exc

    try:
        session.execute(text("SELECT set_config('statement_timeout', :timeout, true)"),
            {"timeout": str(_positive_env_int("AGR_ALLELE_QUERY_TIMEOUT_MS", 15000))})
        sql_query = text(
            """
            WITH candidates AS (
                SELECT
                    be.primaryexternalid AS entity_curie,
                    taxon.curie AS taxon_curie,
                    sa.displaytext AS matched_text,
                    CASE
                        WHEN sa.slotannotationtype = 'AlleleSymbolSlotAnnotation' THEN 'fuzzy_symbol'
                        ELSE 'fuzzy_synonym'
                    END AS match_type,
                    similarity(lower(sa.displaytext), lower(:search_pattern)) AS score
                FROM biologicalentity be
                JOIN allele a ON be.id = a.id
                LEFT JOIN ontologyterm taxon ON be.taxon_id = taxon.id
                JOIN slotannotation sa ON a.id = sa.singleallele_id
                    AND sa.obsolete = false
                    AND sa.internal = false
                    AND (
                        sa.slotannotationtype = 'AlleleSymbolSlotAnnotation'
                        OR (:include_synonyms = true AND sa.slotannotationtype = 'AlleleSynonymSlotAnnotation')
                    )
                WHERE be.obsolete = false
                  AND be.internal = false
                  AND (:taxon_curie IS NULL OR taxon.curie = :taxon_curie)
                  AND sa.displaytext IS NOT NULL
                  -- Index-usable candidate pre-filter. The `%` operator is the ONLY
                  -- trigram form the planner can serve from the
                  -- gin(upper(displaytext) gin_trgm_ops) index; `similarity(...) >= x`
                  -- alone forces a full seq scan over millions of allele rows. Pairing
                  -- this `%` pre-filter (candidate set) with the precise
                  -- `score >= :threshold` filter below keeps the same results while
                  -- turning ~16s/symbol into ~0.3s/symbol.
                  AND upper(sa.displaytext) % upper(:search_pattern)
            ),
            ranked AS (
                SELECT
                    entity_curie,
                    taxon_curie,
                    matched_text,
                    match_type,
                    score,
                    row_number() OVER (
                        PARTITION BY entity_curie
                        ORDER BY
                            score DESC,
                            length(matched_text) ASC,
                            CASE WHEN match_type = 'fuzzy_symbol' THEN 0 ELSE 1 END ASC,
                            matched_text ASC
                    ) AS rank
                FROM candidates
                WHERE score >= :threshold
            )
            SELECT entity_curie, taxon_curie, matched_text, match_type, score
            FROM ranked
            WHERE rank = 1
            ORDER BY
                score DESC,
                length(matched_text) ASC,
                CASE WHEN match_type = 'fuzzy_symbol' THEN 0 ELSE 1 END ASC,
                entity_curie ASC
            LIMIT :limit
            """
        )
        # Pin the trigram threshold so the `%` candidate pre-filter (above) uses the
        # SAME cutoff as the `score >= :threshold` scoring filter, independent of any
        # server/DBA default. Transaction-local (is_local=true): with the normal
        # autobegin session this spans the query below; in an autocommit session it is a
        # no-op and `%` falls back to the server default (0.3 <= 0.35), which is still a
        # correct superset of `score >= 0.35`. Never set this session-wide — a pooled
        # connection would leak the changed threshold to unrelated later queries.
        session.execute(
            text("SELECT set_config('pg_trgm.similarity_threshold', :threshold_text, true)"),
            {"threshold_text": str(float(_ALLELE_FUZZY_SIMILARITY_THRESHOLD))},
        )
        rows = session.execute(
            sql_query,
            {
                "search_pattern": search_pattern,
                "taxon_curie": taxon_curie,
                "include_synonyms": include_synonyms,
                "threshold": _ALLELE_FUZZY_SIMILARITY_THRESHOLD,
                "limit": limit,
            },
        ).fetchall()
        return [
            {
                "entity_curie": row[0],
                "taxon_curie": row[1],
                "entity": row[2],
                "match_type": row[3],
                "score": float(row[4]) if row[4] is not None else None,
            }
            for row in rows
        ]
    except Exception as exc:
        error_info = _structured_error_payload(exc)
        logger.warning(
            "Allele fuzzy candidate query failed (taxon=%s, include_synonyms=%s, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
            taxon_curie,
            include_synonyms,
            error_info.get("type"),
            error_info.get("cause_type"),
            error_info.get("category"),
            error_info.get("sqlstate"),
        )
        raise RuntimeError("Allele fuzzy candidate query failed") from exc
    finally:
        if session is not None:
            session.close()


def _ok(
    data: Any = None,
    count: Optional[int] = None,
    warnings: Optional[List[str]] = None,
    message: Optional[str] = None,
    lookup_status: Optional[str] = None,
    failure_classification: Optional[str] = None,
    explanation: Optional[str] = None,
    lookup_attempts: Optional[List[Dict[str, Any]]] = None,
    candidate_matches: Optional[List[Dict[str, Any]]] = None,
    result_projections: Optional[List[Dict[str, Any]]] = None,
    coverage: Optional[Dict[str, Any]] = None,
) -> AgrQueryResult:
    return AgrQueryResult(
        status="ok",
        data=data,
        count=count,
        warnings=warnings or None,
        message=message,
        lookup_status=lookup_status,
        failure_classification=failure_classification,
        explanation=explanation,
        lookup_attempts=lookup_attempts,
        candidate_matches=candidate_matches,
        result_projections=result_projections,
        coverage=coverage,
    )


def _err(
    message: str,
    *,
    method: Optional[str] = None,
    attempted_query: Optional[Dict[str, Any]] = None,
    failure_classification: str = LOOKUP_STATUS_BLOCKED,
    lookup_failure_code: Optional[str] = None,
    error: Optional[BaseException] = None,
    warnings: Optional[List[str]] = None,
    coverage: Optional[Dict[str, Any]] = None,
) -> AgrQueryResult:
    lookup_attempts = None
    explanation = message
    if method is not None:
        query = attempted_query or _attempt_query(method)
        attempt = _lookup_attempt(
            method=method,
            attempted_query=query,
            lookup_status=failure_classification,
            explanation=message,
            error=error,
        )
        if coverage is not None:
            attempt["coverage"] = dict(coverage)
        lookup_attempts = [attempt]
    return AgrQueryResult(
        status="error",
        message=message,
        warnings=warnings or None,
        lookup_status=failure_classification,
        failure_classification=failure_classification,
        lookup_failure_code=lookup_failure_code,
        explanation=explanation,
        lookup_attempts=lookup_attempts,
        coverage=dict(coverage) if coverage is not None else None,
    )


def _ensure_provider_mappings(method: str) -> Optional[AgrQueryResult]:
    """Return an error response when method requires provider mappings but they are unavailable."""
    methods_requiring_provider_map = {
        "get_gene_by_exact_symbol",
        "search_genes",
        "search_genes_bulk",
        "get_allele_by_exact_symbol",
        "search_alleles",
        "search_alleles_bulk",
        "get_alleles_by_reference",
    }
    if method not in methods_requiring_provider_map:
        return None
    if PROVIDER_TO_TAXON:
        return None

    return _err(
        "Provider mappings are unavailable. Ensure config/groups.yaml is present "
        "and defines groups with taxon IDs.",
        method=method,
        attempted_query=_attempt_query(method),
        failure_classification=LOOKUP_STATUS_BLOCKED,
        lookup_failure_code=LOOKUP_PROVIDER_MAPPING_FAILED,
    )


@function_tool(strict_mode=False)
def agr_curation_query(
    method: str,
    gene_symbol: Optional[str] = None,
    gene_symbols: Optional[List[str]] = None,
    gene_id: Optional[str] = None,
    allele_symbol: Optional[str] = None,
    allele_symbols: Optional[List[str]] = None,
    allele_id: Optional[str] = None,
    reference_id: Optional[str] = None,
    allele_attribution: Optional[str] = None,
    allele_functional_impact: Optional[str] = None,
    discovery_limit: Optional[int] = None,
    data_provider: Optional[str] = None,
    provider_name: Optional[str] = None,
    taxon_id: Optional[str] = None,
    term: Optional[str] = None,
    terms: Optional[List[str]] = None,
    vocabulary: Optional[str] = None,
    subset: Optional[Union[str, List[str]]] = None,
    term_name: Optional[str] = None,
    abbreviation: Optional[str] = None,
    synonym: Optional[str] = None,
    entity_type: Optional[str] = None,
    entity_names: Optional[List[str]] = None,
    entity_curies: Optional[List[str]] = None,
    category: Optional[str] = None,
    curies: Optional[List[str]] = None,
    ontology_term_type: Optional[str] = None,
    go_aspect: Optional[str] = None,
    exact_match: bool = False,
    include_synonyms: bool = True,
    include_obsolete: bool = False,
    limit: Optional[int] = None,
    # Removed legacy force/force_reason no-ops — local symbol-shape override was retired and canonical search has no override.
    validation_retry_context: Optional[Dict[str, Any]] = None
) -> AgrQueryResult:
    """
    Query the Alliance Genome Resources Curation Database.

    Search methods send supplied symbols to the curation DB lookup layer without
    local symbol-shape rejection or deterministic nomenclature rewriting.

    search_genes matches by exact, then prefix, then contains (case-insensitive),
    across symbols, full names, and synonyms -- so a shorter query returns more
    candidates and adding characters narrows them.

    search_ontology_terms, search_anatomy_terms, search_life_stage_terms and
    search_go_terms match term names and synonyms by exact, then prefix, then
    contains, then fuzzy (trigram) similarity. Each row reports how it matched:
    match_type (exact, prefix, contains or trigram), with match_score and
    matched_field (name or synonym) on fuzzy rows, plus the term's synonyms and
    definition. Every row is a candidate, not a confirmed match.

    search_alleles separates bounded discovery from display. Supply paper-supported
    gene_id or gene_symbol with or without allele_symbol for database-backed gene scope (exact stored aliases are
    resolved within the supplied species/provider; ambiguous scope is not an allele
    no-match), allele_attribution for a
    full-name clue, and allele_functional_impact for a structured term such as
    conditional_ready. Do not concatenate attribution onto allele_symbol. These
    clues prioritize candidates but never confirm identity. Inspect coverage;
    discovery_limit can expand the bounded search without displaying every record.

    get_alleles_by_reference performs a read-only lookup of active alleles linked
    to a cited reference CURIE (PMID:..., AGRKB:..., MGI:..., DOI:..., or bare
    numeric PMID) in public.allele_reference, optionally filtered by data_provider
    or taxon_id and gene_id/gene_symbol. Returned rows are unconfirmed candidates
    for corroboration and discovery, never automatic identity confirmations.
    Allele search and detail records also include curated reference_count when
    available from the curation database.

    Args:
        method: The query method (search_genes, search_genes_bulk, search_alleles, search_alleles_bulk, get_alleles_by_reference, etc.)
        gene_symbol: Gene symbol to search for
        gene_symbols: Bulk search inputs. Case variants retain separate groups. The response
            lists unsearched symbols beyond the input cap in coverage.input_cap_skipped.
        gene_id: Gene ID/CURIE for direct lookup
        allele_symbol: Allele symbol to search for
        allele_symbols: List of allele symbols for bulk lookup methods
        allele_id: Allele ID/CURIE for direct lookup
        reference_id: Cited reference CURIE (PMID:..., AGRKB:..., MGI:..., DOI:..., or bare numeric PMID) for get_alleles_by_reference.
        allele_attribution: Soft full-name attribution text, separate from the literal allele query.
        allele_functional_impact: Soft structured functional-impact term, e.g. conditional_ready; absent annotation means unknown.
        discovery_limit: Allele discovery budget, independently bounded from model-visible limit by AGR_ALLELE_DISCOVERY_MAX.
        data_provider: Filter by species (MGI, FB, WB, ZFIN, RGD, SGD, HGNC)
        provider_name: Data provider display name for provider lookup
        taxon_id: Alternative to data_provider (NCBITaxon:XXXXX format)
        term: Search term for ontology searches
        terms: CURIE list for bulk ontology term helper paths
        vocabulary: Controlled vocabulary name or label filter
        subset: Optional controlled-vocabulary subset constraint(s) for the
            get_vocabulary_term / search_vocabulary_terms methods. A subset is the
            name (or id) of a vocabularytermset (e.g. 'AGM Disease Relation'). When
            supplied, candidate terms are restricted to that subset's members
            (vocabularytermset_vocabularyterm). Accepts a single subset name or a
            list of subset names; with a list the restriction is the UNION of the
            named subsets' members (a single data-type-axis constraint may legitimately
            span more than one termset, e.g. gene = 'Gene Disease Relation' plus
            'Via Orthology Disease Relation'). When omitted, behavior is unchanged
            (the full vocabulary is searched). A future group/MOD subset will compose
            with this set by intersection — see _vocabulary_term_set_members.
        term_name: Controlled vocabulary term name to search or resolve
        abbreviation: Controlled vocabulary term abbreviation to search or resolve
        synonym: Controlled vocabulary synonym to search or resolve
        entity_type: Entity helper type (gene, allele, agm, construct, targeting reagent)
        entity_names: Entity names/symbols to map to CURIEs
        entity_curies: Entity CURIEs to map to basic info
        category: CURIE-to-name helper category
        curies: CURIE list for generic CURIE-to-name helper paths
        ontology_term_type: Optional curation DB ontologytermtype filter for get_ontology_term
        go_aspect: GO aspect filter (molecular_function, biological_process, cellular_component)
        exact_match: Require exact match for ontology searches
        include_synonyms: Search synonyms in addition to primary symbols (default: True)
        include_obsolete: Include obsolete controlled vocabulary terms
        limit: Maximum results to return. Ontology label searches use a configurable minimum.
        validation_retry_context: Optional supervisor-owned context for bounded
            validator reruns, such as missing declared result projections.

    Returns:
        AgrQueryResult with status='ok' or 'error'
    """
    limit_value: Optional[int] = None

    def _transient_attempt_query() -> Dict[str, Any]:
        if method == "get_gene_by_id":
            return _attempt_query(method, gene_id=gene_id)
        if method == "get_allele_by_id":
            return _attempt_query(method, allele_id=allele_id)
        if method == "get_alleles_by_reference":
            return _attempt_query(
                method,
                reference_id=reference_id,
                data_provider=data_provider,
                taxon_id=taxon_id,
                gene_id=gene_id or gene_symbol,
                limit=limit_value,
            )
        if method == "get_ontology_term":
            return _attempt_query(
                method,
                term=term,
                ontology_term_type=ontology_term_type,
            )
        if method == "get_ontology_terms":
            return _attempt_query(method, terms=terms or curies)
        if method in {"get_vocabulary_term", "search_vocabulary_terms"}:
            vocabulary_query, query_field = _vocabulary_term_query(
                term=term,
                term_name=term_name,
                abbreviation=abbreviation,
                synonym=synonym,
            )
            return _attempt_query(
                method,
                vocabulary=vocabulary,
                subset=_normalize_subset_constraints(subset) or None,
                term=vocabulary_query,
                query_field=query_field,
                exact_match=True if method == "get_vocabulary_term" else exact_match,
                include_synonyms=include_synonyms,
                include_obsolete=include_obsolete,
                limit=limit_value,
            )
        if method == "get_data_provider":
            return _attempt_query(
                method,
                abbreviation=_provider_abbreviation(abbreviation),
                provider_name=provider_name,
                taxon_id=taxon_id,
                limit=limit_value,
            )
        if method == "search_ontology_terms":
            return _attempt_query(
                method,
                term=term,
                ontology_term_type=ontology_term_type,
                exact_match=exact_match,
                include_synonyms=include_synonyms,
                limit=limit_value,
            )
        if method == "map_entity_names_to_curies":
            return _attempt_query(
                method,
                entity_type=entity_type,
                entity_names=entity_names,
                taxon_id=taxon_id,
                data_provider=data_provider,
            )
        if method == "map_entity_curies_to_info":
            return _attempt_query(
                method,
                entity_type=entity_type,
                entity_curies=entity_curies or curies,
            )
        if method == "map_curies_to_names":
            return _attempt_query(method, category=category, curies=curies)
        if method in {"search_anatomy_terms", "search_life_stage_terms"}:
            return _attempt_query(
                method,
                term=term,
                data_provider=data_provider,
                exact_match=exact_match,
                include_synonyms=include_synonyms,
                limit=limit_value,
            )
        if method == "search_go_terms":
            return _attempt_query(
                method,
                term=term,
                go_aspect=go_aspect,
                exact_match=exact_match,
                include_synonyms=include_synonyms,
                limit=limit_value,
            )
        if method in {"get_gene_by_exact_symbol", "search_genes"}:
            return _attempt_query(
                method,
                gene_symbol=gene_symbol,
                data_provider=data_provider,
                include_synonyms=include_synonyms if method == "search_genes" else None,
                limit=limit_value if method == "search_genes" else None,
            )
        if method == "search_genes_bulk":
            return _attempt_query(
                method,
                gene_symbols=gene_symbols,
                data_provider=data_provider,
                include_synonyms=include_synonyms,
                limit=limit_value,
            )
        if method in {"get_allele_by_exact_symbol", "search_alleles"}:
            return _attempt_query(
                method,
                allele_symbol=allele_symbol,
                data_provider=data_provider,
                include_synonyms=include_synonyms if method == "search_alleles" else None,
                limit=limit_value if method == "search_alleles" else None,
                gene_id=gene_id or gene_symbol,
                taxon_id=taxon_id,
                allele_attribution=allele_attribution,
                allele_functional_impact=allele_functional_impact,
                discovery_limit=discovery_limit,
            )
        if method == "search_alleles_bulk":
            return _attempt_query(
                method,
                allele_symbols=allele_symbols,
                data_provider=data_provider,
                include_synonyms=include_synonyms,
                limit=limit_value,
                gene_id=gene_id or gene_symbol,
                taxon_id=taxon_id,
                allele_attribution=allele_attribution,
                allele_functional_impact=allele_functional_impact,
                discovery_limit=discovery_limit,
            )
        return _attempt_query(method)

    try:
        resolver = get_curation_resolver()
        db = resolver.get_db_client()
        if db is None:
            if resolver.get_connection_url():
                return _err(
                    (
                        'AGR Curation Database client is unavailable in this runtime. '
                        'The database is configured, but the dependency is missing or failed to initialize.'
                    ),
                    method=method,
                    attempted_query=_attempt_query(method),
                    failure_classification=LOOKUP_STATUS_BLOCKED,
                    lookup_failure_code=LOOKUP_CLIENT_INITIALIZATION_FAILED,
                )
            return _err(
                'AGR Curation Database is not configured. This tool is unavailable.',
                method=method,
                attempted_query=_attempt_query(method),
                failure_classification=LOOKUP_STATUS_BLOCKED,
            )
        provider_mapping_error = _ensure_provider_mappings(method)
        if provider_mapping_error:
            return provider_mapping_error
        if method in _ONTOLOGY_LABEL_SEARCH_METHODS:
            limit_value, warnings = _ontology_search_limit(limit)
        else:
            limit_value, warnings = _normalize_limit(limit)

        # Log query parameters for tracing
        logger.debug(
            '[agr_curation_query] method=%s, allele_symbol=%s, gene_symbol=%s, data_provider=%s, include_synonyms=%s',
            method,
            allele_symbol,
            gene_symbol,
            data_provider,
            include_synonyms,
        )

        # GET GENE BY EXACT SYMBOL (uses SQL IN clause - requires exact match)
        if method == "get_gene_by_exact_symbol":
            if not gene_symbol:
                return _err(
                    "get_gene_by_exact_symbol requires gene_symbol",
                    method=method,
                    attempted_query=_attempt_query(method, gene_symbol=gene_symbol),
                )

            if ':' in gene_symbol:
                prefix, symbol = gene_symbol.split(':', 1)
                if prefix in PROVIDER_TO_TAXON:
                    if not data_provider:
                        data_provider = prefix
                    gene_symbol = symbol

            if data_provider:
                taxon = PROVIDER_TO_TAXON.get(data_provider)
                if not taxon:
                    return _err(
                        f"Unknown data_provider: {data_provider}. Valid: {list(PROVIDER_TO_TAXON.keys())}",
                        method=method,
                        attempted_query=_attempt_query(
                            method,
                            gene_symbol=gene_symbol,
                            data_provider=data_provider,
                        ),
                    )
                taxon_ids = [taxon]
            else:
                taxon_ids = list(PROVIDER_TO_TAXON.values())

            genes_data: List[Dict[str, Any]] = []
            lookup_attempts: List[Dict[str, Any]] = []
            for tid in taxon_ids:
                try:
                    results = db.map_entity_names_to_curies(
                        entity_type='gene',
                        entity_names=[gene_symbol],
                        taxon_curie=tid
                    )
                    target_projection = (
                        _projection_from_entity_match(method, results[0], taxon_id=tid)
                        if len(results) == 1
                        else None
                    )
                    lookup_attempts.append(
                        _lookup_attempt(
                            method=method,
                            attempted_query=_attempt_query(
                                method,
                                gene_symbol=gene_symbol,
                                taxon_id=tid,
                                data_provider=TAXON_TO_PROVIDER.get(tid),
                            ),
                            lookup_status=(
                                LOOKUP_STATUS_SUCCESS
                                if len(results) == 1
                                else LOOKUP_STATUS_AMBIGUOUS
                                if len(results) > 1
                                else LOOKUP_STATUS_NOT_FOUND
                            ),
                            explanation=(
                                f"Tried exact gene symbol {gene_symbol!r} in taxon {tid}; "
                                f"the curation DB returned {len(results)} candidate(s)."
                            ),
                            candidate_count=len(results),
                            target_projection=target_projection,
                        )
                    )
                    for result in results:
                        curie = result.get('entity_curie')
                        if not curie:
                            continue
                        detail_projection = _projection_from_entity_match(
                            method,
                            result,
                            taxon_id=tid,
                        )
                        try:
                            gene = db.get_gene(curie)
                            if gene and not (
                                getattr(gene, "obsolete", False)
                                or getattr(gene, "internal", False)
                            ):
                                genes_data.append({
                                    "curie": gene.primaryExternalId,
                                    "symbol": gene.geneSymbol.displayText if gene.geneSymbol else result['entity'],
                                    "name": gene.geneFullName.displayText if gene.geneFullName else None,
                                    "taxon": tid,
                                    "gene_type": gene.geneType.get("name") if gene.geneType and isinstance(gene.geneType, dict) else str(gene.geneType) if gene.geneType else None,
                                })
                            else:
                                lookup_attempts.append(
                                    _lookup_attempt(
                                        method=method,
                                        attempted_query=_attempt_query(
                                            method,
                                            gene_symbol=gene_symbol,
                                            gene_id=curie,
                                            taxon_id=tid,
                                            data_provider=TAXON_TO_PROVIDER.get(tid),
                                            lookup_stage="fetch_gene_details",
                                        ),
                                        lookup_status=LOOKUP_STATUS_NOT_FOUND,
                                        explanation=(
                                            f"Exact gene symbol {gene_symbol!r} matched {curie!r} "
                                            f"in taxon {tid}, but no resolved gene details were returned."
                                        ),
                                        candidate_count=1,
                                        target_projection=detail_projection,
                                    )
                                )
                        except Exception as e:
                            logger.warning('Failed to fetch gene %s: %s', curie, e)
                            lookup_attempts.append(
                                _lookup_attempt(
                                    method=method,
                                    attempted_query=_attempt_query(
                                        method,
                                        gene_symbol=gene_symbol,
                                        gene_id=curie,
                                        taxon_id=tid,
                                        data_provider=TAXON_TO_PROVIDER.get(tid),
                                        lookup_stage="fetch_gene_details",
                                    ),
                                    lookup_status=LOOKUP_STATUS_TRANSIENT,
                                    explanation=(
                                        f"Exact gene symbol {gene_symbol!r} matched {curie!r} "
                                        f"in taxon {tid}, but fetching resolved gene details failed."
                                    ),
                                    candidate_count=1,
                                    target_projection=detail_projection,
                                    error=e,
                                )
                            )
                except Exception as e:
                    logger.warning('Failed to search taxon %s: %s', tid, e)
                    lookup_attempts.append(
                        _lookup_attempt(
                            method=method,
                            attempted_query=_attempt_query(
                                method,
                                gene_symbol=gene_symbol,
                                taxon_id=tid,
                                data_provider=TAXON_TO_PROVIDER.get(tid),
                            ),
                            lookup_status=LOOKUP_STATUS_TRANSIENT,
                            explanation=(
                                f"Exact gene symbol lookup for {gene_symbol!r} in taxon {tid} "
                                "failed while querying the curation DB."
                            ),
                            error=e,
                        )
                    )

            validated_data = genes_data[:limit_value]
            validated_data, invalid_curie_count = _validate_curie_list(validated_data)
            if invalid_curie_count > 0:
                warnings.append(f"invalid_curie_prefixes:{invalid_curie_count}")
            source_failed = any(
                a.get("lookup_status") == LOOKUP_STATUS_TRANSIENT for a in lookup_attempts
            )
            result_capped = len(genes_data) > len(validated_data)
            coverage = {
                "returned_count": len(validated_data),
                "source_failed": source_failed,
                "result_capped": result_capped,
                "complete": not (source_failed or result_capped),
            }

            return _lookup_response(
                method=method,
                data=validated_data,
                count=len(validated_data),
                warnings=warnings,
                attempted_query=_attempt_query(
                    method,
                    gene_symbol=gene_symbol,
                    data_provider=data_provider,
                ),
                exact_lookup=True,
                attempts=lookup_attempts,
                coverage=coverage,
            )

        # SEARCH GENES (uses LIKE search - supports partial matches)
        elif method == "search_genes":
            if not gene_symbol:
                return _err(
                    "search_genes requires gene_symbol",
                    method=method,
                    attempted_query=_attempt_query(method, gene_symbol=gene_symbol),
                )

            if data_provider:
                taxon = PROVIDER_TO_TAXON.get(data_provider)
                if not taxon:
                    return _err(
                        f"Unknown data_provider: {data_provider}",
                        method=method,
                        attempted_query=_attempt_query(
                            method,
                            gene_symbol=gene_symbol,
                            data_provider=data_provider,
                        ),
                    )
                taxon_ids = [taxon]
            else:
                taxon_ids = list(PROVIDER_TO_TAXON.values())

            pending_matches: List[Dict[str, Any]] = []
            gene_curies_by_taxon: Dict[str, List[str]] = defaultdict(list)
            genes_data: List[Dict[str, Any]] = []
            lookup_attempts: List[Dict[str, Any]] = []
            taxon_search_capped = False
            for tid in taxon_ids:
                try:
                    results = db.search_entities(
                        entity_type='gene',
                        search_pattern=gene_symbol,
                        taxon_curie=tid,
                        include_synonyms=include_synonyms,
                        limit=limit_value
                    )
                    if len(results) >= limit_value:
                        taxon_search_capped = True
                    lookup_attempts.append(
                        _lookup_attempt(
                            method=method,
                            attempted_query=_attempt_query(
                                method,
                                gene_symbol=gene_symbol,
                                taxon_id=tid,
                                data_provider=TAXON_TO_PROVIDER.get(tid),
                                include_synonyms=include_synonyms,
                                limit=limit_value,
                            ),
                            lookup_status=(
                                LOOKUP_STATUS_SUCCESS
                                if results
                                else LOOKUP_STATUS_NOT_FOUND
                            ),
                            explanation=(
                                f"Searched gene symbol {gene_symbol!r} in taxon {tid}; "
                                f"the curation DB returned {len(results)} candidate(s)."
                            ),
                            candidate_count=len(results),
                        )
                    )
                    for result in results:
                        curie = result.get('entity_curie')
                        if not curie:
                            continue
                        pending_matches.append({
                            "curie": curie,
                            "taxon": tid,
                            "matched_entity": result.get('entity', gene_symbol),
                            "match_type": result.get('match_type', 'unknown'),
                        })
                        gene_curies_by_taxon[tid].append(curie)
                except Exception as e:
                    logger.warning('Failed to fuzzy search taxon %s: %s', tid, e)
                    lookup_attempts.append(
                        _lookup_attempt(
                            method=method,
                            attempted_query=_attempt_query(
                                method,
                                gene_symbol=gene_symbol,
                                taxon_id=tid,
                                data_provider=TAXON_TO_PROVIDER.get(tid),
                                include_synonyms=include_synonyms,
                                limit=limit_value,
                            ),
                            lookup_status=LOOKUP_STATUS_TRANSIENT,
                            explanation=(
                                f"Gene search for {gene_symbol!r} in taxon {tid} failed "
                                "while querying the curation DB."
                            ),
                            error=e,
                        )
                    )

            gene_details_by_taxon: Dict[str, Dict[str, Dict[str, Any]]] = {}
            gene_detail_failures_by_taxon: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
            for tid, curies in gene_curies_by_taxon.items():
                details, detail_failures = _fetch_gene_details_bulk(db, curies)
                gene_details_by_taxon[tid] = details
                gene_detail_failures_by_taxon[tid] = detail_failures

            for match in pending_matches:
                detail = gene_details_by_taxon.get(match["taxon"], {}).get(match["curie"])
                detail_failures = gene_detail_failures_by_taxon.get(
                    match["taxon"], {}
                ).get(match["curie"], [])
                if detail_failures:
                    lookup_attempts.extend(
                        _entity_detail_lookup_attempts(
                            method=method,
                            entity_kind="gene",
                            input_symbol=gene_symbol,
                            curie=match["curie"],
                            taxon_id=match["taxon"],
                            matched_entity=match["matched_entity"],
                            match_type=match["match_type"],
                            detail_failures=detail_failures,
                            data_provider=TAXON_TO_PROVIDER.get(match["taxon"]),
                        )
                    )
                if not detail:
                    continue
                matched_entity = match["matched_entity"]
                primary_symbol = detail.get("symbol") or matched_entity
                gene_entry = {
                    "curie": detail.get("curie", match["curie"]),
                    "symbol": primary_symbol,
                    "name": detail.get("name"),
                    "taxon": match["taxon"],
                    "match_type": match["match_type"],
                }
                if detail.get("gene_type"):
                    gene_entry["gene_type"] = detail["gene_type"]
                enrich_with_match_context(gene_entry, matched_entity, primary_symbol, 'gene')
                genes_data.append(gene_entry)

            validated_data = genes_data[:limit_value]
            validated_data, invalid_curie_count = _validate_curie_list(validated_data)
            if invalid_curie_count > 0:
                warnings.append(f"invalid_curie_prefixes:{invalid_curie_count}")
            detail_missing_count = max(0, len(pending_matches) - len(genes_data))
            source_failed = any(
                a.get("lookup_status") == LOOKUP_STATUS_TRANSIENT for a in lookup_attempts
            )
            result_capped = (len(genes_data) > len(validated_data)) or taxon_search_capped
            coverage = {
                "returned_count": len(validated_data),
                "detail_missing_count": detail_missing_count,
                "source_failed": source_failed,
                "result_capped": result_capped,
                "complete": not (source_failed or result_capped or detail_missing_count > 0),
            }

            return _lookup_response(
                method=method,
                data=validated_data,
                count=len(validated_data),
                warnings=warnings,
                attempted_query=_attempt_query(
                    method,
                    gene_symbol=gene_symbol,
                    data_provider=data_provider,
                    include_synonyms=include_synonyms,
                    limit=limit_value,
                ),
                attempts=lookup_attempts,
                coverage=coverage,
            )

        # SEARCH GENES BULK (single tool call, multiple symbols)
        elif method == "search_genes_bulk":
            if not isinstance(gene_symbols, list) or not gene_symbols:
                return _err(
                    "search_genes_bulk requires gene_symbols (list of symbols)",
                    method=method,
                    attempted_query=_attempt_query(method, gene_symbols=gene_symbols),
                )

            # Bulk receipts are keyed by the exact trimmed input, even when searches match the same rows.
            trimmed_symbols = (str(raw).strip() for raw in gene_symbols)
            normalized_symbols = list(dict.fromkeys(symbol for symbol in trimmed_symbols if symbol))

            if not normalized_symbols:
                return _err(
                    "search_genes_bulk received no valid symbols",
                    method=method,
                    attempted_query=_attempt_query(method, gene_symbols=gene_symbols),
                )

            if data_provider:
                taxon = PROVIDER_TO_TAXON.get(data_provider)
                if not taxon:
                    return _err(
                        f"Unknown data_provider: {data_provider}",
                        method=method,
                        attempted_query=_attempt_query(
                            method,
                            gene_symbols=normalized_symbols,
                            data_provider=data_provider,
                        ),
                    )
                taxon_ids = [taxon]
            else:
                taxon_ids = list(PROVIDER_TO_TAXON.values())
            searched_symbols, cap_warnings = _apply_bulk_symbol_soft_cap(normalized_symbols)
            skipped = normalized_symbols[len(searched_symbols):]
            warnings.extend(cap_warnings)

            pending_matches: Dict[str, List[Dict[str, Any]]] = {}
            gene_curies_by_taxon: Dict[str, List[str]] = defaultdict(list)
            lookup_attempts_by_symbol: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            taxon_capped_by_symbol: Dict[str, bool] = defaultdict(bool)

            for symbol in searched_symbols:
                symbol_matches: List[Dict[str, Any]] = []
                for tid in taxon_ids:
                    try:
                        results = db.search_entities(
                            entity_type='gene',
                            search_pattern=symbol,
                            taxon_curie=tid,
                            include_synonyms=include_synonyms,
                            limit=limit_value
                        )
                        if len(results) >= limit_value:
                            taxon_capped_by_symbol[symbol] = True
                        lookup_attempts_by_symbol[symbol].append(
                            _lookup_attempt(
                                method=method,
                                attempted_query=_attempt_query(
                                    method,
                                    gene_symbol=symbol,
                                    taxon_id=tid,
                                    data_provider=TAXON_TO_PROVIDER.get(tid),
                                    include_synonyms=include_synonyms,
                                    limit=limit_value,
                                ),
                                lookup_status=(
                                    LOOKUP_STATUS_SUCCESS
                                    if results
                                    else LOOKUP_STATUS_NOT_FOUND
                                ),
                                explanation=(
                                    f"Searched gene symbol {symbol!r} in taxon {tid}; "
                                    f"the curation DB returned {len(results)} candidate(s)."
                                ),
                                candidate_count=len(results),
                            )
                        )
                        for result in results:
                            curie = result.get('entity_curie')
                            if not curie:
                                continue
                            symbol_matches.append({
                                "curie": curie,
                                "taxon": tid,
                                "matched_entity": result.get('entity', symbol),
                                "match_type": result.get('match_type', 'unknown'),
                            })
                            gene_curies_by_taxon[tid].append(curie)
                    except Exception as e:
                        logger.warning("Bulk gene search failed for one source", extra={"sentry_skip_event": True})
                        lookup_attempts_by_symbol[symbol].append(
                            _lookup_attempt(
                                method=method,
                                attempted_query=_attempt_query(
                                    method,
                                    gene_symbol=symbol,
                                    taxon_id=tid,
                                    data_provider=TAXON_TO_PROVIDER.get(tid),
                                    include_synonyms=include_synonyms,
                                    limit=limit_value,
                                ),
                                lookup_status=LOOKUP_STATUS_TRANSIENT,
                                explanation=(
                                    f"Gene search for {symbol!r} in taxon {tid} failed "
                                    "while querying the curation DB."
                                ),
                                error=e,
                            )
                        )
                pending_matches[symbol] = symbol_matches

            gene_details_by_taxon: Dict[str, Dict[str, Dict[str, Any]]] = {}
            gene_detail_failures_by_taxon: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
            for tid, curies in gene_curies_by_taxon.items():
                details, detail_failures = _fetch_gene_details_bulk(db, curies, bulk_result_owns_reporting=True)
                gene_details_by_taxon[tid] = details
                gene_detail_failures_by_taxon[tid] = detail_failures

            bulk_items: List[Dict[str, Any]] = []

            for symbol in searched_symbols:
                item_warnings: List[str] = []
                genes_data: List[Dict[str, Any]] = []
                for match in pending_matches.get(symbol, []):
                    detail = gene_details_by_taxon.get(match["taxon"], {}).get(match["curie"])
                    detail_failures = gene_detail_failures_by_taxon.get(
                        match["taxon"], {}
                    ).get(match["curie"], [])
                    if detail_failures:
                        lookup_attempts_by_symbol[symbol].extend(
                            _entity_detail_lookup_attempts(
                                method=method,
                                entity_kind="gene",
                                input_symbol=symbol,
                                curie=match["curie"],
                                taxon_id=match["taxon"],
                                matched_entity=match["matched_entity"],
                                match_type=match["match_type"],
                                detail_failures=detail_failures,
                                data_provider=TAXON_TO_PROVIDER.get(match["taxon"]),
                            )
                        )
                    if not detail:
                        continue
                    primary_symbol = detail.get("symbol") or match["matched_entity"]
                    gene_entry = {
                        "curie": detail.get("curie", match["curie"]),
                        "symbol": primary_symbol,
                        "name": detail.get("name"),
                        "taxon": match["taxon"],
                        "match_type": match["match_type"],
                    }
                    if detail.get("gene_type"):
                        gene_entry["gene_type"] = detail["gene_type"]
                    enrich_with_match_context(
                        gene_entry,
                        match["matched_entity"],
                        primary_symbol,
                        'gene'
                    )
                    genes_data.append(gene_entry)

                validated_data = genes_data[:limit_value]
                validated_data, invalid_curie_count = _validate_curie_list(validated_data)
                if invalid_curie_count > 0:
                    item_warnings.append(f"invalid_curie_prefixes:{invalid_curie_count}")

                item_lookup_status = _lookup_status_from_count(
                    len(validated_data),
                    exact_lookup=False,
                    attempts=lookup_attempts_by_symbol.get(symbol),
                )
                item_status = _bulk_item_status_from_lookup_status(
                    item_lookup_status,
                    count=len(validated_data),
                    attempts=lookup_attempts_by_symbol.get(symbol),
                )
                item_explanation = _lookup_explanation(
                    method=method,
                    lookup_status=item_lookup_status,
                    count=len(validated_data),
                    attempted_query=_attempt_query(method, gene_symbol=symbol),
                )
                item_attempts = lookup_attempts_by_symbol.get(symbol) or []
                detail_missing_count = max(
                    0, len(pending_matches.get(symbol, [])) - len(genes_data)
                )
                item_source_failed = any(
                    a.get("lookup_status") == LOOKUP_STATUS_TRANSIENT for a in item_attempts
                )
                item_result_capped = (
                    (len(genes_data) > len(validated_data))
                    or bool(taxon_capped_by_symbol.get(symbol))
                )
                item_coverage = {
                    "returned_count": len(validated_data),
                    "detail_missing_count": detail_missing_count,
                    "source_failed": item_source_failed,
                    "result_capped": item_result_capped,
                    "bulk_display_capped": False,
                    "complete": not (
                        item_source_failed or item_result_capped or detail_missing_count > 0
                    ),
                }
                item_payload: Dict[str, Any] = {
                    "input": symbol,
                    "status": item_status,
                    "results": validated_data,
                    "count": len(validated_data),
                    "lookup_status": item_lookup_status,
                    "failure_classification": (
                        None
                        if item_status == "resolved"
                        else (
                            "detail_failure"
                            if item_status == "detail_failure"
                            else item_lookup_status
                        )
                    ),
                    "explanation": item_explanation,
                    "lookup_attempts": item_attempts or None,
                    "coverage": item_coverage,
                    "candidate_matches": [
                        _candidate_from_result(method, row) for row in validated_data
                    ] or None,
                    "result_projections": [
                        _projection_from_result(method, row) for row in validated_data
                    ] or None,
                }
                if item_warnings:
                    item_payload["warnings"] = item_warnings
                bulk_items.append(item_payload)

            bulk_match_totals = _cap_bulk_total_matches(bulk_items)
            for item_payload in bulk_items:
                item_cov = item_payload.get("coverage")
                if isinstance(item_cov, dict) and item_cov.get("returned_count") != item_payload["count"]:
                    item_cov["returned_count"] = item_payload["count"]
                    item_cov["bulk_display_capped"] = True
                    item_cov["result_capped"] = True
                    item_cov["complete"] = False
            summary = _bulk_resolution_summary(bulk_items)
            result = _lookup_response(
                method=method,
                data={
                    "items": bulk_items,
                    **summary,
                    "bulk_match_totals": bulk_match_totals,
                    "method": "search_genes_bulk",
                },
                count=summary["resolved_count"],
                warnings=warnings,
                attempted_query=_attempt_query(
                    method,
                    gene_symbols=searched_symbols,
                    data_provider=data_provider,
                    include_synonyms=include_synonyms,
                    limit=limit_value,
                ),
                attempts=[
                    attempt
                    for symbol in searched_symbols
                    for attempt in lookup_attempts_by_symbol.get(symbol, [])
                ],
            )
            # This is batch coverage. Individual search attempts describe only the inputs searched.
            if skipped:
                result.coverage = {"input_cap_skipped": skipped}
            # Keep successful records and their lookup status independent of source availability.
            result.partial_source_failure = result.lookup_status == LOOKUP_STATUS_SUCCESS and any(
                item["coverage"]["source_failed"] for item in bulk_items
            )
            return result

        # GET GENE BY ID
        elif method == "get_gene_by_id":
            if not gene_id:
                return _err(
                    "get_gene_by_id requires gene_id",
                    method=method,
                    attempted_query=_attempt_query(method, gene_id=gene_id),
                )

            gene = db.get_gene(gene_id)
            if not gene:
                return _lookup_response(
                    method=method,
                    data=None,
                    count=0,
                    message=f"Gene not found: {gene_id}",
                    attempted_query=_attempt_query(method, gene_id=gene_id),
                    exact_lookup=True,
                    coverage={"returned_count": 0, "result_capped": False, "complete": True},
                )

            gene_dict = {
                "curie": gene.primaryExternalId,
                "symbol": gene.geneSymbol.displayText if gene.geneSymbol else None,
                "name": gene.geneFullName.displayText if gene.geneFullName else None,
                "taxon": gene.taxon,
                "gene_type": gene.geneType.get("name") if gene.geneType and isinstance(gene.geneType, dict) else str(gene.geneType) if gene.geneType else None,
            }
            if getattr(gene, "obsolete", False):
                gene_dict["obsolete"] = True
            if getattr(gene, "internal", False):
                gene_dict["internal"] = True

            if hasattr(gene, 'genomeLocations') and gene.genomeLocations:
                loc = gene.genomeLocations[0]
                gene_dict["genomic_location"] = {
                    "chromosome": loc.chromosome,
                    "start": loc.start,
                    "end": loc.end,
                    "strand": loc.strand,
                    "assembly": loc.assembly,
                }

            _validate_curie_in_result(gene_dict)
            return _lookup_response(
                method=method,
                data=gene_dict,
                attempted_query=_attempt_query(method, gene_id=gene_id),
                exact_lookup=True,
                coverage={"returned_count": 1, "result_capped": False, "complete": True},
            )

        # GET ALLELE BY EXACT SYMBOL (uses SQL IN clause - requires exact match)
        elif method == "get_allele_by_exact_symbol":
            if not allele_symbol:
                return _err(
                    "get_allele_by_exact_symbol requires allele_symbol",
                    method=method,
                    attempted_query=_attempt_query(method, allele_symbol=allele_symbol),
                )

            taxon = taxon_id.strip() if isinstance(taxon_id, str) and taxon_id.strip() else None
            if data_provider:
                provider_taxon = PROVIDER_TO_TAXON.get(data_provider)
                if not provider_taxon:
                    return _err(
                        f"Unknown data_provider: {data_provider}",
                        method=method,
                        attempted_query=_attempt_query(
                            method,
                            allele_symbol=allele_symbol,
                            data_provider=data_provider,
                            taxon_id=taxon,
                        ),
                    )
                if taxon and taxon != provider_taxon:
                    return _err(
                        "taxon_id conflicts with data_provider",
                        method=method,
                        attempted_query=_attempt_query(
                            method,
                            allele_symbol=allele_symbol,
                            data_provider=data_provider,
                            taxon_id=taxon,
                        ),
                    )
                taxon_ids = [provider_taxon]
            elif taxon:
                taxon_ids = [taxon]
            else:
                taxon_ids = list(PROVIDER_TO_TAXON.values())

            symbol_variants = _allele_exact_symbol_variants(allele_symbol)
            variant_casefolds = {variant.casefold() for variant in symbol_variants}

            alleles_data: List[Dict[str, Any]] = []
            seen_curies: set[str] = set()  # Avoid duplicates across variants
            discovered_curies: set[str] = set()
            lookup_attempts: List[Dict[str, Any]] = []
            for tid in taxon_ids:
                for symbol_variant in symbol_variants:
                    try:
                        results = db.map_entity_names_to_curies(
                            entity_type='allele',
                            entity_names=[symbol_variant],
                            taxon_curie=tid
                        )
                        candidate_results: List[Dict[str, Any]] = []
                        obsolete_symbol_curies: set[str] = set()
                        batch_seen: set[str] = set()
                        for result in results:
                            curie = result.get("entity_curie")
                            if not curie:
                                continue
                            if result.get("is_obsolete"):
                                obsolete_symbol_curies.add(curie)
                                continue
                            if curie in seen_curies or curie in batch_seen:
                                continue
                            batch_seen.add(curie)
                            candidate_results.append(result)
                        excluded_inactive_count = len(obsolete_symbol_curies - batch_seen - seen_curies)
                        candidate_curies = [r["entity_curie"] for r in candidate_results]
                        details, detail_failures = (
                            _fetch_allele_details_bulk(db, candidate_curies)
                            if candidate_curies
                            else ({}, {})
                        )

                        active_matches: List[Dict[str, Any]] = []
                        transient_matches: List[Dict[str, Any]] = []
                        transient_detail_attempts: List[Dict[str, Any]] = []
                        for result in candidate_results:
                            curie = result["entity_curie"]
                            detail = details.get(curie)
                            # Ignore taxon mismatches before recording seen_curies so a
                            # multi-taxon scan can still verify the CURIE under its true taxon.
                            if detail and detail.get("taxon") and detail["taxon"] != tid:
                                continue

                            public_symbol = detail.get("symbol") if detail else None
                            if (
                                detail
                                and isinstance(public_symbol, str)
                                and public_symbol.casefold() == symbol_variant.casefold()
                            ):
                                seen_curies.add(curie)
                                active_matches.append(result)
                                discovered_curies.add(curie)
                                fullname = detail.get("name")
                                allele_taxon = detail.get("taxon") or tid
                                alleles_data.append({
                                    **detail,
                                    "curie": detail.get("curie") or curie,
                                    "symbol": public_symbol,
                                    "name": fullname,
                                    "taxon": allele_taxon,
                                    "matched_variant": symbol_variant,  # Track which variant matched
                                    "fullname_attribution": _extract_fullname_attribution(fullname, allele_taxon),
                                })
                                continue

                            curie_failures = detail_failures.get(curie, [])
                            transient_errors = [
                                failure.get("error")
                                for failure in curie_failures
                                if failure.get("lookup_status") == LOOKUP_STATUS_TRANSIENT
                            ]
                            if transient_errors:
                                seen_curies.add(curie)
                                err = transient_errors[0]
                                err_info = (
                                    _structured_error_payload(err)
                                    if isinstance(err, BaseException)
                                    else {}
                                )
                                logger.warning(
                                    "Failed to fetch allele details for %s (exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
                                    curie,
                                    err_info.get("type"),
                                    err_info.get("cause_type"),
                                    err_info.get("category"),
                                    err_info.get("sqlstate"),
                                )
                                transient_matches.append(result)
                                discovered_curies.add(curie)
                                transient_detail_attempts.append(
                                    _lookup_attempt(
                                        method=method,
                                        attempted_query=_attempt_query(
                                            method,
                                            allele_symbol=symbol_variant,
                                            original_allele_symbol=allele_symbol,
                                            allele_id=curie,
                                            taxon_id=tid,
                                            data_provider=TAXON_TO_PROVIDER.get(tid),
                                            lookup_stage="fetch_allele_details",
                                        ),
                                        lookup_status=LOOKUP_STATUS_TRANSIENT,
                                        explanation=(
                                            f"Exact allele symbol {symbol_variant!r} matched {curie!r} "
                                            f"in taxon {tid}, but fetching resolved allele details failed."
                                        ),
                                        candidate_count=1,
                                        error=err if isinstance(err, BaseException) else None,
                                    )
                                )
                            else:
                                # If an earlier variant matched a synonym/plain annotation of an active
                                # allele whose official symbol matches a later normalized/HTML variant,
                                # do not poison seen_curies or miscount it as inactive.
                                if (
                                    detail
                                    and isinstance(public_symbol, str)
                                    and public_symbol.casefold() in variant_casefolds
                                ):
                                    continue
                                seen_curies.add(curie)
                                excluded_inactive_count += 1

                        active_count = len(active_matches)
                        transient_count = len(transient_matches)
                        if transient_count > 0:
                            summary_status = LOOKUP_STATUS_TRANSIENT
                            target_projection = None
                            explanation = (
                                f"Tried exact allele symbol {symbol_variant!r} in taxon {tid}; "
                                f"verified {active_count} active candidate(s), while "
                                f"{transient_count} match(es) could not be verified as active "
                                "because detail retrieval failed."
                            )
                        else:
                            summary_status = (
                                LOOKUP_STATUS_SUCCESS
                                if active_count == 1
                                else LOOKUP_STATUS_AMBIGUOUS
                                if active_count > 1
                                else LOOKUP_STATUS_NOT_FOUND
                            )
                            target_projection = (
                                _projection_from_entity_match(
                                    method,
                                    active_matches[0],
                                    taxon_id=tid,
                                    matched_variant=symbol_variant,
                                )
                                if active_count == 1
                                else None
                            )
                            explanation = (
                                f"Tried exact allele symbol {symbol_variant!r} in taxon {tid}; "
                                f"the curation DB returned {active_count} active candidate(s)."
                            )
                        if excluded_inactive_count > 0:
                            explanation += (
                                f" Excluded {excluded_inactive_count} obsolete or internal match(es)."
                            )
                        lookup_attempts.append(
                            _lookup_attempt(
                                method=method,
                                attempted_query=_attempt_query(
                                    method,
                                    allele_symbol=symbol_variant,
                                    original_allele_symbol=allele_symbol,
                                    taxon_id=tid,
                                    data_provider=TAXON_TO_PROVIDER.get(tid),
                                ),
                                lookup_status=summary_status,
                                explanation=explanation,
                                candidate_count=active_count,
                                target_projection=target_projection,
                            )
                        )
                        lookup_attempts.extend(transient_detail_attempts)
                        if active_count > 0 and transient_count == 0:
                            break
                    except Exception as e:
                        err_info = _structured_error_payload(e)
                        logger.warning(
                            "Exact allele symbol search failed (taxon=%s, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
                            tid,
                            err_info.get("type"),
                            err_info.get("cause_type"),
                            err_info.get("category"),
                            err_info.get("sqlstate"),
                        )
                        lookup_attempts.append(
                            _lookup_attempt(
                                method=method,
                                attempted_query=_attempt_query(
                                    method,
                                    allele_symbol=symbol_variant,
                                    original_allele_symbol=allele_symbol,
                                    taxon_id=tid,
                                    data_provider=TAXON_TO_PROVIDER.get(tid),
                                ),
                                lookup_status=LOOKUP_STATUS_TRANSIENT,
                                explanation=(
                                    f"Exact allele symbol lookup for {symbol_variant!r} in taxon {tid} "
                                    "failed while querying the curation DB."
                                ),
                                error=e,
                            )
                        )

            validated_data = alleles_data[:limit_value]
            supplementary_status = _hydrate_allele_supplementary_facts(
                db,
                validated_data,
                timeout_ms=_allele_query_timeout_ms(),
                max_notes=_allele_mutation_description_max_notes(),
                max_chars=_allele_mutation_description_max_chars(),
            )
            validated_data, invalid_curie_count = _validate_curie_list(validated_data)
            if invalid_curie_count > 0:
                warnings.append(f"invalid_curie_prefixes:{invalid_curie_count}")

            source_failed = any(a["lookup_status"] == LOOKUP_STATUS_TRANSIENT for a in lookup_attempts)
            attempted = _attempt_query(
                method,
                allele_symbol=allele_symbol,
                data_provider=data_provider,
                taxon_id=taxon,
            )
            result = _lookup_response(
                method=method,
                data=validated_data,
                count=len(validated_data),
                warnings=warnings,
                attempted_query=attempted,
                exact_lookup=True,
                attempts=lookup_attempts,
            )
            if source_failed:
                result.lookup_status = LOOKUP_STATUS_TRANSIENT
                result.failure_classification = LOOKUP_STATUS_TRANSIENT
                result.explanation = _lookup_explanation(
                    method=method,
                    lookup_status=LOOKUP_STATUS_TRANSIENT,
                    count=len(validated_data),
                    attempted_query=attempted,
                )
                for projection in result.result_projections or []:
                    projection["projection_status"] = "candidate"
            result.coverage = {
                "discovered_count": len(discovered_curies),
                "returned_count": len(validated_data),
                "display_capped": len(alleles_data) > len(validated_data),
                "detail_missing_count": len(discovered_curies) - len(alleles_data),
                "source_failed": source_failed,
            }
            _apply_allele_hydration_errors(
                result,
                supplementary_status,
                method=method,
                curies=[row.get("curie") for row in validated_data if isinstance(row, Mapping) and row.get("curie")],
            )
            return _report_unsupported_allele_hints(result, allele_attribution, allele_functional_impact)

        # BOUNDED ALLELE SEARCH: shared rich discovery for single and bulk calls.
        elif method in {"search_alleles", "search_alleles_bulk"}:
            taxon = taxon_id
            if data_provider:
                provider_taxon = PROVIDER_TO_TAXON.get(data_provider)
                if not provider_taxon:
                    return _err(f"Unknown data_provider: {data_provider}", method=method)
                if taxon and taxon != provider_taxon:
                    return _err("taxon_id conflicts with data_provider", method=method)
                taxon = provider_taxon
            if gene_id and gene_symbol:
                return _err("Supply gene_id or gene_symbol for allele scope, not both", method=method)
            budget = discovery_limit if discovery_limit is not None else _positive_env_int("AGR_ALLELE_DISCOVERY_LIMIT", 200)
            maximum = _positive_env_int("AGR_ALLELE_DISCOVERY_MAX", 1000)
            if not isinstance(budget, int) or not 1 <= budget <= maximum:
                return _err("discovery_limit must be positive and within AGR_ALLELE_DISCOVERY_MAX", method=method)
            if limit is None:
                limit_value, _ = _normalize_limit(_positive_env_int("AGR_ALLELE_DISPLAY_LIMIT", 20))
                warnings = [w for w in warnings if not w.startswith("default_limit_applied:")]
            if method == "search_alleles":
                if not (allele_symbol and allele_symbol.strip()) and not (gene_id or gene_symbol):
                    return _err("search_alleles requires allele_symbol, gene_id or gene_symbol", method=method)
                result = _rich_allele_search(db, symbol=allele_symbol or "", taxon=taxon,
                    gene=gene_id or gene_symbol, attribution=allele_attribution,
                    impact=allele_functional_impact, include_synonyms=include_synonyms,
                    limit=limit_value, discovery_limit=budget)
                result.warnings = warnings + (result.warnings or []) or None
                return result
            if not isinstance(allele_symbols, list) or not allele_symbols:
                return _err("search_alleles_bulk requires allele_symbols (list of symbols)", method=method)
            normalized_symbols = list(dict.fromkeys(str(s).strip() for s in allele_symbols if str(s).strip()))
            if not normalized_symbols:
                return _err("search_alleles_bulk received no valid symbols", method=method)
            searched_symbols, cap_warnings = _apply_bulk_symbol_soft_cap(normalized_symbols)
            warnings.extend(cap_warnings)
            skipped = normalized_symbols[len(searched_symbols):]
            items = []
            for symbol in searched_symbols:
                try:
                    result = _rich_allele_search(db, symbol=symbol, taxon=taxon,
                        gene=gene_id or gene_symbol, attribution=allele_attribution,
                        impact=allele_functional_impact, include_synonyms=include_synonyms,
                        limit=limit_value, discovery_limit=budget)
                except Exception as exc:
                    result = _err("Allele candidate retrieval failed", method=method,
                        attempted_query=_attempt_query(method, allele_symbol=symbol, taxon_id=taxon,
                            gene_id=gene_id or gene_symbol, allele_attribution=allele_attribution,
                            allele_functional_impact=allele_functional_impact, discovery_limit=budget),
                        failure_classification=LOOKUP_STATUS_TRANSIENT, error=exc)
                item = result.model_dump(exclude_none=True)
                item["input"] = symbol
                item["results"] = item.pop("data", None) or []
                item["count"] = len(item["results"])
                item["status"] = ALLELE_SEARCH_ITEM_STATUS[result.lookup_status]
                items.append(item)
            totals = _cap_bulk_total_matches(items)
            for item in items:
                coverage = item.get("coverage")
                if coverage and "returned_count" in coverage and coverage["returned_count"] != item["count"]:
                    coverage["returned_count"] = item["count"]
                    coverage["display_capped"] = True
                    coverage["bulk_display_capped"] = True
                    note = f" Bulk response cap applied; {item['count']} candidates remain displayed for this input."
                    item["explanation"] = item.get("explanation", "") + note
                    item["message"] = item.get("message", "") + note
                    for attempt in item.get("lookup_attempts", []):
                        attempt["coverage"] = dict(coverage)
                        attempt["explanation"] = attempt.get("explanation", "") + note
            lookup_status = allele_bulk_lookup_status(items, inputs_skipped=bool(skipped))
            status_counts = Counter(item["status"] for item in items)
            if skipped:
                status_counts["skipped_input_cap"] = len(skipped)
            message = {
                LOOKUP_STATUS_AMBIGUOUS: _ALLELE_FUZZY_IDENTITY_GUIDANCE,
                LOOKUP_STATUS_TRANSIENT: "Allele retrieval failed for one or more inputs. Available candidate rows are retained.",
                LOOKUP_STATUS_BLOCKED: "One or more allele inputs could not be searched.",
                LOOKUP_STATUS_NOT_FOUND: "No allele candidates were found for the searched inputs.",
            }[lookup_status]
            if skipped:
                message += f" The bulk input cap skipped {len(skipped)} input(s)."
            return AgrQueryResult(
                status="error" if lookup_status == LOOKUP_STATUS_TRANSIENT else "ok",
                lookup_status=lookup_status, failure_classification=lookup_status,
                count=totals["returned_count"], message=message, explanation=message, warnings=warnings or None,
                coverage={"input_cap_skipped": skipped} if skipped else None,
                lookup_attempts=[attempt for item in items for attempt in item["lookup_attempts"]],
                data={
                    "method": method, "items": items, "bulk_match_totals": totals,
                    "total_matches": totals["returned_count"], "requested_count": len(normalized_symbols),
                    "resolved_count": 0, "resolved_input_count": 0, "unresolved_input_count": len(normalized_symbols),
                    "resolution_status": ALLELE_SEARCH_ITEM_STATUS[lookup_status], "status_counts": dict(status_counts),
                },
            )

        elif method == "get_allele_by_id":
            if not allele_id:
                return _err("get_allele_by_id requires allele_id", method=method)
            details = db.get_allele_candidate_details([allele_id])
            supplementary_status = _hydrate_allele_supplementary_facts(
                db,
                details,
                timeout_ms=_allele_query_timeout_ms(),
                max_notes=_allele_mutation_description_max_notes(),
                max_chars=_allele_mutation_description_max_chars(),
            )
            if len(details) > 1:
                for detail in details:
                    _validate_curie_in_result(detail)
                    detail["identity_status"] = "unconfirmed"
                result = _lookup_response(method=method, data=details, count=len(details), exact_lookup=True,
                    attempted_query=_attempt_query(method, allele_id=allele_id),
                    message="Identifier matches multiple allele records; retain candidates without choosing an identity.",
                    coverage={"returned_count": len(details), "result_capped": False, "complete": True})
                for projection in result.result_projections or []:
                    projection["projection_status"] = "candidate"
                _apply_allele_hydration_errors(
                    result,
                    supplementary_status,
                    method=method,
                    curies=[detail.get("curie") for detail in details if isinstance(detail, Mapping) and detail.get("curie")],
                )
                return _report_unsupported_allele_hints(result, allele_attribution, allele_functional_impact)
            row = details[0] if details else None
            if row:
                _validate_curie_in_result(row)
            result = _lookup_response(method=method, data=row, count=1 if row else 0,
                message=None if row else "Allele not found",
                attempted_query=_attempt_query(method, allele_id=allele_id), exact_lookup=True,
                coverage={"returned_count": 1 if row else 0, "result_capped": False, "complete": True})
            _apply_allele_hydration_errors(
                result,
                supplementary_status,
                method=method,
                curies=[row.get("curie")] if isinstance(row, Mapping) and row.get("curie") else [],
            )
            return _report_unsupported_allele_hints(result, allele_attribution, allele_functional_impact)

        elif method == "get_alleles_by_reference":
            return _get_alleles_by_reference(
                db,
                reference_id=reference_id,
                data_provider=data_provider,
                taxon_id=taxon_id,
                gene_id=gene_id,
                gene_symbol=gene_symbol,
                limit=limit,
                discovery_limit=discovery_limit,
                allele_attribution=allele_attribution,
                allele_functional_impact=allele_functional_impact,
            )

        # GET SPECIES
        elif method == "get_species":
            species_list = db.get_species()
            species_data = [{
                "abbreviation": s.abbreviation,
                "display_name": s.display_name,
            } for s in species_list]
            return _lookup_response(
                method=method,
                data=species_data,
                count=len(species_data),
                attempted_query=_attempt_query(method),
            )

        # GET DATA PROVIDERS
        elif method == "get_data_providers":
            provider_method = getattr(db, "get_data_providers", None)
            if not callable(provider_method):
                return _err(
                    "AGR Curation API client does not expose get_data_providers in this runtime.",
                    method=method,
                    attempted_query=_attempt_query(method),
                    failure_classification=LOOKUP_STATUS_UNDER_DEVELOPMENT,
                )
            providers = provider_method()
            providers_data = [_data_provider_result(provider) for provider in providers]
            return _lookup_response(
                method=method,
                data=providers_data,
                count=len(providers_data),
                warnings=_provider_metadata_warnings() or None,
                attempted_query=_attempt_query(method),
                coverage={"returned_count": len(providers_data), "result_capped": False, "complete": True},
            )

        # GET DATA PROVIDER
        elif method == "get_data_provider":
            provider_method = getattr(db, "get_data_providers", None)
            attempted_query = _attempt_query(
                method,
                abbreviation=_provider_abbreviation(abbreviation),
                provider_name=provider_name,
                taxon_id=taxon_id,
                limit=limit_value,
            )
            if not abbreviation and not provider_name and not taxon_id:
                return _err(
                    "get_data_provider requires abbreviation, provider_name, or taxon_id",
                    method=method,
                    attempted_query=attempted_query,
                )
            if not callable(provider_method):
                return _err(
                    "AGR Curation API client does not expose get_data_providers in this runtime.",
                    method=method,
                    attempted_query=attempted_query,
                    failure_classification=LOOKUP_STATUS_UNDER_DEVELOPMENT,
                )
            providers = [_data_provider_result(provider) for provider in provider_method()]
            return _provider_lookup_response(
                method=method,
                providers=providers,
                abbreviation=_provider_abbreviation(abbreviation),
                provider_name=provider_name,
                taxon_id=taxon_id,
                limit=limit_value,
            )

        # GET ONTOLOGY TERM
        elif method == "get_ontology_term":
            if not term:
                return _err(
                    f"{method} requires term",
                    method=method,
                    attempted_query=_attempt_query(
                        method,
                        term=term,
                        ontology_term_type=ontology_term_type,
                    ),
                )

            result = db.get_ontology_term(term)
            result_data = _ontology_term_result(result) if result else None
            if result_data and ontology_term_type and result_data.get("ontology_type") != ontology_term_type:
                result_data = None
            validation_warnings = []
            if result_data and not result_data.get("curie_validated", False):
                validation_warnings.append("invalid_curie_prefixes:1")
            return _lookup_response(
                method=method,
                data=result_data,
                count=1 if result_data else 0,
                warnings=validation_warnings,
                message=None if result_data else f"Ontology term not found: {term}",
                attempted_query=_attempt_query(
                    method,
                    term=term,
                    ontology_term_type=ontology_term_type,
                ),
                exact_lookup=True,
                coverage={"returned_count": 1 if result_data else 0, "result_capped": False, "complete": True},
            )

        # GET ONTOLOGY TERMS
        elif method == "get_ontology_terms":
            requested_terms = terms or curies or []
            if not requested_terms:
                return _err(
                    "get_ontology_terms requires terms",
                    method=method,
                    attempted_query=_attempt_query(method, terms=requested_terms),
                )

            result_map = db.get_ontology_terms(requested_terms)
            results_data = [
                _ontology_term_result(result)
                for requested in requested_terms
                if (result := result_map.get(requested)) is not None
            ]
            results_data, invalid_curie_count = _validate_curie_list(results_data)
            validation_warnings = [f"invalid_curie_prefixes:{invalid_curie_count}"] if invalid_curie_count > 0 else []
            return _lookup_response(
                method=method,
                data=results_data,
                count=len(results_data),
                warnings=validation_warnings,
                attempted_query=_attempt_query(method, terms=requested_terms),
                coverage={"returned_count": len(results_data), "result_capped": False, "complete": True},
            )

        # SEARCH ONTOLOGY TERMS
        elif method == "search_ontology_terms":
            if not term or not ontology_term_type:
                return _err(
                    "search_ontology_terms requires term and ontology_term_type",
                    method=method,
                    attempted_query=_attempt_query(
                        method,
                        term=term,
                        ontology_term_type=ontology_term_type,
                    ),
                )

            results = db.search_ontology_terms(
                term=term,
                ontology_type=ontology_term_type,
                exact_match=exact_match,
                include_synonyms=include_synonyms,
                limit=limit_value,
            )
            results_data = [
                _ontology_term_result(result)
                for result in results
            ]
            results_data, invalid_curie_count = _validate_curie_list(results_data)
            if invalid_curie_count > 0:
                warnings.append(f"invalid_curie_prefixes:{invalid_curie_count}")
            result_capped = len(results_data) >= limit_value
            return _lookup_response(
                method=method,
                data=results_data,
                count=len(results_data),
                warnings=warnings,
                attempted_query=_attempt_query(
                    method,
                    term=term,
                    ontology_term_type=ontology_term_type,
                    exact_match=exact_match,
                    include_synonyms=include_synonyms,
                    limit=limit_value,
                ),
                coverage={
                    "returned_count": len(results_data),
                    "limit": limit_value,
                    "result_capped": result_capped,
                    "complete": not result_capped,
                },
            )

        # CONTROLLED VOCABULARY TERM LOOKUP
        elif method == "get_vocabulary_term":
            vocabulary_query, query_field = _vocabulary_term_query(
                term=term,
                term_name=term_name,
                abbreviation=abbreviation,
                synonym=synonym,
            )
            subset_constraints = _normalize_subset_constraints(subset)
            attempted_query = _attempt_query(
                method,
                vocabulary=vocabulary,
                subset=subset_constraints or None,
                term=vocabulary_query,
                query_field=query_field,
                exact_match=True,
                include_synonyms=include_synonyms,
                include_obsolete=include_obsolete,
                limit=limit_value,
            )
            if not vocabulary or not vocabulary_query:
                return _err(
                    "get_vocabulary_term requires vocabulary and a term, term_name, abbreviation, or synonym query",
                    method=method,
                    attempted_query=attempted_query,
                )
            search_method = getattr(db, "search_vocabulary_terms", None)
            if not callable(search_method):
                return _err(
                    "AGR Curation API client does not expose search_vocabulary_terms in this runtime.",
                    method=method,
                    attempted_query=attempted_query,
                    failure_classification=LOOKUP_STATUS_UNDER_DEVELOPMENT,
                )

            member_names: Optional[frozenset] = None
            subset_warnings: List[str] = []
            if subset_constraints:
                member_names, subset_warnings = _vocabulary_term_set_members(
                    db, subset_constraints
                )
                if any(
                    str(w).startswith("subset_restriction_unavailable:")
                    for w in subset_warnings
                ):
                    warnings.extend(subset_warnings)
                    return _err(
                        "Vocabulary subset restriction could not be resolved from the curation database.",
                        method=method,
                        attempted_query=attempted_query,
                        failure_classification=LOOKUP_STATUS_TRANSIENT,
                        warnings=warnings,
                        coverage={
                            "subset_requested": list(subset_constraints),
                            "subset_applied": False,
                            "subset_resolution_failed": True,
                            "result_capped": False,
                            "complete": False,
                        },
                    )
                hard_max = _positive_env_int("AGR_HARD_MAX", 500)
                scan_limit = min(hard_max, max(limit_value, _vocabulary_subset_scan_limit()))
            else:
                scan_limit = limit_value

            results = search_method(
                term=vocabulary_query,
                vocabulary=vocabulary,
                exact_match=True,
                include_synonyms=include_synonyms,
                include_obsolete=include_obsolete,
                limit=scan_limit,
            )
            raw_results_data = [_vocabulary_term_result(result) for result in results]
            if subset_constraints:
                filtered_data = _restrict_vocabulary_results_to_subset(
                    raw_results_data, member_names
                )
                results_data = filtered_data[:limit_value]
                warnings.append(
                    "vocabulary_subset_applied:" + "|".join(subset_constraints)
                )
                warnings.extend(subset_warnings)
                subset_resolution_failed = any(
                    str(w).startswith("subset_not_found_or_empty:")
                    for w in subset_warnings
                )
                subset_scan_truncated = len(raw_results_data) >= scan_limit
                result_capped = (
                    (len(filtered_data) > len(results_data)) or subset_scan_truncated
                )
                coverage = {
                    "subset_requested": list(subset_constraints),
                    "subset_applied": True,
                    "subset_resolution_failed": subset_resolution_failed,
                    "raw_returned_count": len(raw_results_data),
                    "subset_filtered_count": len(filtered_data),
                    "returned_count": len(results_data),
                    "scan_limit": scan_limit,
                    "subset_scan_truncated": subset_scan_truncated,
                    "result_capped": result_capped,
                    "complete": not (subset_resolution_failed or result_capped),
                }
            else:
                results_data = raw_results_data
                result_capped = len(raw_results_data) >= limit_value
                coverage = {
                    "subset_requested": [],
                    "subset_applied": False,
                    "subset_resolution_failed": False,
                    "raw_returned_count": len(raw_results_data),
                    "returned_count": len(results_data),
                    "result_capped": result_capped,
                    "complete": not result_capped,
                }
            obsolete_count = sum(1 for result in results_data if result.get("obsolete"))
            if obsolete_count:
                warnings.append(f"obsolete_vocabulary_terms:{obsolete_count}")
            return _lookup_response(
                method=method,
                data=results_data,
                count=len(results_data),
                warnings=warnings,
                message=(
                    None
                    if results_data
                    else (
                        f"Vocabulary term not found in {vocabulary!r}: "
                        f"{vocabulary_query}"
                    )
                ),
                attempted_query=attempted_query,
                exact_lookup=True,
                coverage=coverage,
            )

        # CONTROLLED VOCABULARY TERM SEARCH
        elif method == "search_vocabulary_terms":
            vocabulary_query, query_field = _vocabulary_term_query(
                term=term,
                term_name=term_name,
                abbreviation=abbreviation,
                synonym=synonym,
            )
            subset_constraints = _normalize_subset_constraints(subset)
            attempted_query = _attempt_query(
                method,
                vocabulary=vocabulary,
                subset=subset_constraints or None,
                term=vocabulary_query,
                query_field=query_field,
                exact_match=exact_match,
                include_synonyms=include_synonyms,
                include_obsolete=include_obsolete,
                limit=limit_value,
            )
            if not vocabulary and not vocabulary_query:
                return _err(
                    "search_vocabulary_terms requires vocabulary and/or a term, term_name, abbreviation, or synonym query",
                    method=method,
                    attempted_query=attempted_query,
                )
            search_method = getattr(db, "search_vocabulary_terms", None)
            if not callable(search_method):
                return _err(
                    "AGR Curation API client does not expose search_vocabulary_terms in this runtime.",
                    method=method,
                    attempted_query=attempted_query,
                    failure_classification=LOOKUP_STATUS_UNDER_DEVELOPMENT,
                )

            member_names = None
            subset_warnings = []
            if subset_constraints:
                member_names, subset_warnings = _vocabulary_term_set_members(
                    db, subset_constraints
                )
                if any(
                    str(w).startswith("subset_restriction_unavailable:")
                    for w in subset_warnings
                ):
                    warnings.extend(subset_warnings)
                    return _err(
                        "Vocabulary subset restriction could not be resolved from the curation database.",
                        method=method,
                        attempted_query=attempted_query,
                        failure_classification=LOOKUP_STATUS_TRANSIENT,
                        warnings=warnings,
                        coverage={
                            "subset_requested": list(subset_constraints),
                            "subset_applied": False,
                            "subset_resolution_failed": True,
                            "result_capped": False,
                            "complete": False,
                        },
                    )
                hard_max = _positive_env_int("AGR_HARD_MAX", 500)
                scan_limit = min(hard_max, max(limit_value, _vocabulary_subset_scan_limit()))
            else:
                scan_limit = limit_value

            results = search_method(
                term=vocabulary_query,
                vocabulary=vocabulary,
                exact_match=exact_match,
                include_synonyms=include_synonyms,
                include_obsolete=include_obsolete,
                limit=scan_limit,
            )
            raw_results_data = [_vocabulary_term_result(result) for result in results]
            if subset_constraints:
                filtered_data = _restrict_vocabulary_results_to_subset(
                    raw_results_data, member_names
                )
                results_data = filtered_data[:limit_value]
                warnings.append(
                    "vocabulary_subset_applied:" + "|".join(subset_constraints)
                )
                warnings.extend(subset_warnings)
                subset_resolution_failed = any(
                    str(w).startswith("subset_not_found_or_empty:")
                    for w in subset_warnings
                )
                subset_scan_truncated = len(raw_results_data) >= scan_limit
                result_capped = (
                    (len(filtered_data) > len(results_data)) or subset_scan_truncated
                )
                coverage = {
                    "subset_requested": list(subset_constraints),
                    "subset_applied": True,
                    "subset_resolution_failed": subset_resolution_failed,
                    "raw_returned_count": len(raw_results_data),
                    "subset_filtered_count": len(filtered_data),
                    "returned_count": len(results_data),
                    "scan_limit": scan_limit,
                    "subset_scan_truncated": subset_scan_truncated,
                    "result_capped": result_capped,
                    "complete": not (subset_resolution_failed or result_capped),
                }
            else:
                results_data = raw_results_data
                result_capped = len(raw_results_data) >= limit_value
                coverage = {
                    "subset_requested": [],
                    "subset_applied": False,
                    "subset_resolution_failed": False,
                    "raw_returned_count": len(raw_results_data),
                    "returned_count": len(results_data),
                    "result_capped": result_capped,
                    "complete": not result_capped,
                }
            obsolete_count = sum(1 for result in results_data if result.get("obsolete"))
            if obsolete_count:
                warnings.append(f"obsolete_vocabulary_terms:{obsolete_count}")
            return _lookup_response(
                method=method,
                data=results_data,
                count=len(results_data),
                warnings=warnings,
                attempted_query=attempted_query,
                coverage=coverage,
            )

        # MAP ENTITY NAMES TO CURIES
        elif method == "map_entity_names_to_curies":
            if not entity_type or not entity_names:
                return _err(
                    "map_entity_names_to_curies requires entity_type and entity_names",
                    method=method,
                    attempted_query=_attempt_query(
                        method,
                        entity_type=entity_type,
                        entity_names=entity_names,
                        taxon_id=taxon_id,
                        data_provider=data_provider,
                    ),
                )
            resolved_taxon = taxon_id
            if not resolved_taxon and data_provider:
                resolved_taxon = PROVIDER_TO_TAXON.get(data_provider)
                if not resolved_taxon:
                    return _err(
                        f"Unknown data_provider: {data_provider}",
                        method=method,
                        attempted_query=_attempt_query(
                            method,
                            entity_type=entity_type,
                            entity_names=entity_names,
                            data_provider=data_provider,
                        ),
                    )
            if not resolved_taxon:
                return _err(
                    "map_entity_names_to_curies requires taxon_id or data_provider",
                    method=method,
                    attempted_query=_attempt_query(
                        method,
                        entity_type=entity_type,
                        entity_names=entity_names,
                        taxon_id=taxon_id,
                        data_provider=data_provider,
                    ),
                )

            results = db.map_entity_names_to_curies(
                entity_type,
                entity_names,
                resolved_taxon,
            )
            results_data = [_entity_mapping_result(result) for result in results]
            results_data, invalid_curie_count = _validate_curie_list(results_data)
            validation_warnings = [f"invalid_curie_prefixes:{invalid_curie_count}"] if invalid_curie_count > 0 else []
            return _lookup_response(
                method=method,
                data=results_data,
                count=len(results_data),
                warnings=validation_warnings,
                attempted_query=_attempt_query(
                    method,
                    entity_type=entity_type,
                    entity_names=entity_names,
                    taxon_id=resolved_taxon,
                    data_provider=data_provider,
                ),
                coverage={
                    "returned_count": len(results_data),
                    "requested_count": len(entity_names),
                    "result_capped": False,
                    "complete": True,
                },
            )

        # MAP ENTITY CURIES TO INFO
        elif method == "map_entity_curies_to_info":
            requested_curies = entity_curies or curies or []
            if not entity_type or not requested_curies:
                return _err(
                    "map_entity_curies_to_info requires entity_type and entity_curies",
                    method=method,
                    attempted_query=_attempt_query(
                        method,
                        entity_type=entity_type,
                        entity_curies=requested_curies,
                    ),
                )

            results = db.map_entity_curies_to_info(
                entity_type=entity_type,
                entity_curies=requested_curies,
            )
            results_data = [_entity_mapping_result(result) for result in results]
            results_data, invalid_curie_count = _validate_curie_list(results_data)
            validation_warnings = [f"invalid_curie_prefixes:{invalid_curie_count}"] if invalid_curie_count > 0 else []
            return _lookup_response(
                method=method,
                data=results_data,
                count=len(results_data),
                warnings=validation_warnings,
                attempted_query=_attempt_query(
                    method,
                    entity_type=entity_type,
                    entity_curies=requested_curies,
                ),
                coverage={
                    "returned_count": len(results_data),
                    "requested_count": len(requested_curies),
                    "result_capped": False,
                    "complete": True,
                },
            )

        # MAP CURIES TO NAMES
        elif method == "map_curies_to_names":
            if not category or not curies:
                return _err(
                    "map_curies_to_names requires category and curies",
                    method=method,
                    attempted_query=_attempt_query(method, category=category, curies=curies),
                )

            result_map = db.map_curies_to_names(category=category, curies=curies)
            results_data = [
                {"curie": curie, "name": name}
                for curie, name in result_map.items()
            ]
            results_data, invalid_curie_count = _validate_curie_list(results_data)
            validation_warnings = [f"invalid_curie_prefixes:{invalid_curie_count}"] if invalid_curie_count > 0 else []
            return _lookup_response(
                method=method,
                data=results_data,
                count=len(results_data),
                warnings=validation_warnings,
                attempted_query=_attempt_query(
                    method,
                    category=category,
                    curies=curies,
                ),
            )

        # ANATOMY TERMS SEARCH
        elif method == "search_anatomy_terms":
            if not term or not data_provider:
                return _err(
                    "search_anatomy_terms requires term and data_provider",
                    method=method,
                    attempted_query=_attempt_query(
                        method,
                        term=term,
                        data_provider=data_provider,
                    ),
                )

            results = db.search_anatomy_terms(
                term=term,
                data_provider=data_provider,
                exact_match=exact_match,
                include_synonyms=include_synonyms,
                limit=limit_value
            )
            results_data = [_ontology_term_result(result) for result in results]
            results_data, invalid_curie_count = _validate_curie_list(results_data)
            validation_warnings = list(warnings)
            if invalid_curie_count > 0:
                validation_warnings.append(f"invalid_curie_prefixes:{invalid_curie_count}")

            result_capped = len(results_data) >= limit_value
            return _lookup_response(
                method=method,
                data=results_data,
                count=len(results_data),
                warnings=validation_warnings,
                attempted_query=_attempt_query(
                    method,
                    term=term,
                    data_provider=data_provider,
                    exact_match=exact_match,
                    include_synonyms=include_synonyms,
                    limit=limit_value,
                ),
                coverage={
                    "returned_count": len(results_data),
                    "limit": limit_value,
                    "result_capped": result_capped,
                    "complete": not result_capped,
                },
            )

        # LIFE STAGE TERMS SEARCH
        elif method == "search_life_stage_terms":
            if not term or not data_provider:
                return _err(
                    "search_life_stage_terms requires term and data_provider",
                    method=method,
                    attempted_query=_attempt_query(
                        method,
                        term=term,
                        data_provider=data_provider,
                    ),
                )

            results = db.search_life_stage_terms(
                term=term,
                data_provider=data_provider,
                exact_match=exact_match,
                include_synonyms=include_synonyms,
                limit=limit_value
            )
            results_data = [_ontology_term_result(result) for result in results]
            results_data, invalid_curie_count = _validate_curie_list(results_data)
            validation_warnings = list(warnings)
            if invalid_curie_count > 0:
                validation_warnings.append(f"invalid_curie_prefixes:{invalid_curie_count}")

            result_capped = len(results_data) >= limit_value
            return _lookup_response(
                method=method,
                data=results_data,
                count=len(results_data),
                warnings=validation_warnings,
                attempted_query=_attempt_query(
                    method,
                    term=term,
                    data_provider=data_provider,
                    exact_match=exact_match,
                    include_synonyms=include_synonyms,
                    limit=limit_value,
                ),
                coverage={
                    "returned_count": len(results_data),
                    "limit": limit_value,
                    "result_capped": result_capped,
                    "complete": not result_capped,
                },
            )

        # GO TERMS SEARCH
        elif method == "search_go_terms":
            if not term:
                return _err(
                    "search_go_terms requires term",
                    method=method,
                    attempted_query=_attempt_query(method, term=term),
                )

            results = db.search_go_terms(
                term=term,
                go_aspect=go_aspect,
                exact_match=exact_match,
                include_synonyms=include_synonyms,
                limit=limit_value
            )
            results_data = [_ontology_term_result(result) for result in results]
            results_data, invalid_curie_count = _validate_curie_list(results_data)
            validation_warnings = list(warnings)
            if invalid_curie_count > 0:
                validation_warnings.append(f"invalid_curie_prefixes:{invalid_curie_count}")

            result_capped = len(results_data) >= limit_value
            return _lookup_response(
                method=method,
                data=results_data,
                count=len(results_data),
                warnings=validation_warnings,
                attempted_query=_attempt_query(
                    method,
                    term=term,
                    go_aspect=go_aspect,
                    exact_match=exact_match,
                    include_synonyms=include_synonyms,
                    limit=limit_value,
                ),
                coverage={
                    "returned_count": len(results_data),
                    "limit": limit_value,
                    "result_capped": result_capped,
                    "complete": not result_capped,
                },
            )

        else:
            return _err(
                "Unknown method: {method}. Valid: "
                "search_genes, search_genes_bulk, get_gene_by_exact_symbol, get_gene_by_id, "
                "search_alleles, search_alleles_bulk, get_allele_by_exact_symbol, get_allele_by_id, "
                "get_alleles_by_reference, "
                "get_species, get_data_providers, get_data_provider, "
                "get_ontology_term, get_ontology_terms, search_ontology_terms, "
                "get_vocabulary_term, search_vocabulary_terms, "
                "search_anatomy_terms, "
                "search_life_stage_terms, search_go_terms, "
                "map_entity_names_to_curies, map_entity_curies_to_info, "
                "map_curies_to_names".format(method=method),
                method=method,
                attempted_query=_attempt_query(method),
            )

    except Exception as e:
        # The structured transient result owns tool-level operational capture.
        # Keep this diagnostic as a breadcrumb when ERROR log promotion is enabled.
        error_info = _structured_error_payload(e)
        logger.error(
            "AGR query error (method=%s, exception_type=%s, cause_type=%s, category=%s, sqlstate=%s)",
            method,
            error_info.get("type"),
            error_info.get("cause_type"),
            error_info.get("category"),
            error_info.get("sqlstate"),
            extra={"sentry_skip_event": True},
        )
        return _err(
            f"Query error: {error_info['message']}",
            method=method,
            attempted_query=_transient_attempt_query(),
            failure_classification=LOOKUP_STATUS_TRANSIENT,
            error=e,
        )


def _unwrap_function_tool_callable(tool: Any, target_name: str) -> Any:
    """Extract original callable from a FunctionTool wrapper."""
    visited_ids = set()
    found: Optional[Any] = None

    def _walk(candidate: Any, depth: int = 0) -> None:
        nonlocal found
        if candidate is None or found is not None or depth > 6:
            return
        obj_id = id(candidate)
        if obj_id in visited_ids:
            return
        visited_ids.add(obj_id)

        candidate_name = getattr(candidate, "__name__", "") if callable(candidate) else ""
        # Decorator-form tools (``@function_tool def name``) expose the original
        # callable under its own ``__name__`` (== target_name). Call-form tools built
        # via ``function_tool(name_override="name")(_name_impl)`` wrap an impl whose
        # ``__name__`` is the impl symbol (``_name_impl``), which never equals the
        # overridden tool name -- accept the ``_{name}_impl`` convention as well.
        if candidate_name and (
            candidate_name == target_name
            or candidate_name.strip("_") in (target_name, f"{target_name}_impl")
        ):
            found = candidate
            return

        if callable(candidate):
            for cell in getattr(candidate, "__closure__", ()) or ():
                try:
                    _walk(cell.cell_contents, depth + 1)
                except Exception:
                    continue

        for attr in (
            "on_invoke_tool",
            "_invoke_tool_impl",
            "_function_tool",
            "func",
            "function",
            "_func",
            "_function",
            "handler",
        ):
            if not hasattr(candidate, attr):
                continue
            try:
                _walk(getattr(candidate, attr), depth + 1)
            except Exception:
                continue

        obj_dict = getattr(candidate, "__dict__", None)
        if isinstance(obj_dict, dict):
            for value in obj_dict.values():
                if callable(value) or hasattr(value, "__dict__"):
                    _walk(value, depth + 1)

    _walk(tool)
    if found is None:
        raise RuntimeError(f"Unable to locate callable for tool '{target_name}'")
    return found


_AGR_QUERY_CALLABLE = _unwrap_function_tool_callable(agr_curation_query, "agr_curation_query")


def _derive_agr_query_optional_arg_keys() -> Tuple[str, ...]:
    """Derive forwardable AGR query args from schema/signature (no hardcoded list)."""
    schema = getattr(agr_curation_query, "params_json_schema", {}) or {}
    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    if isinstance(properties, dict) and properties:
        keys = tuple(str(k) for k in properties.keys() if str(k) != "method")
        if keys:
            return keys

    try:
        params = inspect.signature(_AGR_QUERY_CALLABLE).parameters
        keys = tuple(str(k) for k in params.keys() if str(k) != "method")
        if keys:
            return keys
    except Exception:
        pass

    return ()


_AGR_QUERY_OPTIONAL_ARG_KEYS = _derive_agr_query_optional_arg_keys()


def _clean_string(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text or None


def _gene_expression_validation_result(
    *,
    message: str,
    issues: Sequence[Mapping[str, Any]],
    method: str,
    attempted_query: Optional[Dict[str, Any]] = None,
) -> AgrQueryResult:
    issue_list = [dict(issue) for issue in issues]
    _emit_gene_expression_builder_event(
        "gene_expression_builder.validation_failed",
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
        lookup_attempts=[
            _lookup_attempt(
                method=method,
                attempted_query=attempted_query or _attempt_query(method),
                lookup_status=LOOKUP_STATUS_BLOCKED,
                explanation=message,
            )
        ],
    )


def _emit_gene_expression_builder_event(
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
        domain_pack_id=GENE_EXPRESSION_DOMAIN_PACK_ID,
        input_summary=input_summary,
        output_summary=output_summary,
        validation=validation,
        metadata={
            "action": action,
            "builder_run_id": getattr(workspace, "run_id", None),
            "object_type": GENE_EXPRESSION_OBJECT_TYPE,
        },
    )


def _model_validation_issues(exc: ValidationError) -> List[Dict[str, Any]]:
    return [
        {
            "field_path": ".".join(str(part) for part in error.get("loc", ())),
            "reason": str(error.get("type") or "invalid"),
            "message": str(error.get("msg") or "Invalid value"),
        }
        for error in exc.errors()
    ]


def _gene_expression_controlled_value(
    *,
    field_path: str,
    mention: str,
    proposed_curie: Optional[str],
) -> Dict[str, Any]:
    """One controlled field's stored value: the paper wording, UNRESOLVED for its validator.

    A CURIE the paper itself states is kept as ``proposed_curie``, a validator
    input only; extraction never supplies a validated identity.
    """

    target_path, _ = _GENE_EXPRESSION_CONTROLLED_TARGETS[field_path]
    cleaned_curie = _clean_string(proposed_curie)
    if cleaned_curie is None:
        return staged_gene_expression_value(target_path, mention)
    return staged_gene_expression_value(target_path, mention, proposed_curie=cleaned_curie)


def _place_gene_expression_controlled_value(
    payload: Dict[str, Any],
    *,
    field_path: str,
    value: Dict[str, Any],
) -> None:
    target_path, multivalued = _GENE_EXPRESSION_CONTROLLED_TARGETS[field_path]
    if multivalued:
        _append_dotted_payload_value(payload, target_path, value)
    else:
        _set_dotted_payload_value(payload, target_path, value)


_PMID_REFERENCE_PATTERN = re.compile(r"PMID\s*:?\s*(\d+)", flags=re.IGNORECASE)
_DOI_REFERENCE_PATTERN = re.compile(
    r"(?:doi\s*:\s*|https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/\S+)",
    flags=re.IGNORECASE,
)


def _gene_expression_reference_value(mention: str) -> Dict[str, Any]:
    """The staged reference: its paper wording plus the PMID/DOI lookup input it names.

    ``pmid`` and ``doi`` are the reference validator's lookup inputs, not the
    reference identity; the validator writes reference_id, curie and title.
    """

    lookup_inputs: Dict[str, str] = {}
    pmid = _PMID_REFERENCE_PATTERN.fullmatch(mention.strip())
    doi = _DOI_REFERENCE_PATTERN.fullmatch(mention.strip())
    if pmid:
        lookup_inputs["pmid"] = f"PMID:{pmid.group(1)}"
    elif doi:
        lookup_inputs["doi"] = doi.group(1)
    return staged_gene_expression_value("single_reference", mention, **lookup_inputs)


def _gene_expression_subject_value(subject: GeneExpressionSubjectInput) -> Dict[str, Any]:
    """The staged subject gene: its paper wording, plus a gene ID only when the paper prints one."""

    proposed_id = _clean_string(subject.proposed_primary_external_id)
    if proposed_id is None:
        return staged_gene_expression_value("expression_annotation_subject", subject.mention)
    return staged_gene_expression_value(
        "expression_annotation_subject",
        subject.mention,
        proposed_primary_external_id=proposed_id,
    )


def _gene_expression_mention_value(target_path: str, mention: str) -> Dict[str, Any]:
    if target_path == "single_reference":
        return _gene_expression_reference_value(mention)
    return staged_gene_expression_value(target_path, mention)


def _set_dotted_payload_value(payload: Dict[str, Any], field_path: str, value: Any) -> None:
    if not field_path:
        return
    current = payload
    parts = field_path.split(".")
    for part in parts[:-1]:
        current = current.setdefault(part, {})
        if not isinstance(current, dict):
            return
    current[parts[-1]] = value


def _append_dotted_payload_value(payload: Dict[str, Any], field_path: str, value: Any) -> None:
    if not field_path:
        return
    current = payload
    parts = field_path.split(".")
    for part in parts[:-1]:
        current = current.setdefault(part, {})
        if not isinstance(current, dict):
            return
    current.setdefault(parts[-1], [])
    if isinstance(current[parts[-1]], list):
        current[parts[-1]].append(value)


def _staged_condition_relations(
    condition_relations: Optional[Sequence[ConditionRelationInput]],
) -> List[Dict[str, Any]]:
    """Serialize nested ConditionRelation inputs into staged-field dicts.

    Drops empty leaves so a condition carries only the components the paper stated. A relation with
    no resolvable conditions is dropped entirely. The structure mirrors the disease builder's staged
    shape (condition_relation_type + conditions[].<part>_mention/<part>_curie/text); the
    gene_expression materializer re-reads these into the concrete nested annotation payload.
    """

    staged: List[Dict[str, Any]] = []
    for relation in condition_relations or []:
        relation_type = relation.condition_relation_type.strip()
        conditions: List[Dict[str, Any]] = []
        for condition in relation.conditions:
            component: Dict[str, Any] = {}
            for field_name in (
                *(
                    f"{part}_{key}"
                    for part in CONDITION_TERM_COMPONENTS
                    for key in ("mention", "curie")
                ),
                *CONDITION_TEXT_FIELDS,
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


def _stage_payload_from_gene_expression_input(
    stage_input: GeneExpressionStageInput,
    controlled_values: Sequence[Tuple[str, Dict[str, Any]]],
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "domain_pack_id": GENE_EXPRESSION_DOMAIN_PACK_ID,
        "object_type": GENE_EXPRESSION_OBJECT_TYPE,
        "pending_ref_id": stage_input.pending_ref_id,
        "where_expressed_statement": stage_input.where_expressed_statement,
        "negated": stage_input.negated,
        "rationale": stage_input.rationale,
        "data_provider": staged_gene_expression_value("data_provider", stage_input.data_provider),
        "expression_annotation_subject": _gene_expression_subject_value(stage_input.subject),
        "single_reference": _gene_expression_reference_value(stage_input.reference.mention),
    }
    for field_path, value in controlled_values:
        _place_gene_expression_controlled_value(payload, field_path=field_path, value=value)
    staged_condition_relations = _staged_condition_relations(stage_input.condition_relations)
    if staged_condition_relations:
        payload["condition_relations"] = staged_condition_relations
    return payload


# Default page size for builder list tools when no explicit limit is given.
# Env-configurable via BUILDER_LIST_DEFAULT_LIMIT (default 50). This module runs
# in the isolated package subprocess (inherits the backend env), so it reads
# os.getenv directly using the same env var name the backend would honor.
_BUILDER_LIST_DEFAULT_LIMIT = int(os.getenv("BUILDER_LIST_DEFAULT_LIMIT", "50"))


def _builder_list_max_limit() -> int:
    """Largest builder list/find page (BUILDER_LIST_MAX_LIMIT, default 100).

    Same variable and default as the backend config getter
    ``get_builder_list_max_limit``; read directly because package code must
    not import backend.
    """
    return env_positive_int("BUILDER_LIST_MAX_LIMIT", 100)


def _builder_finalization_summary(summary: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Model-facing finalization receipt: identity, outcome and counts.

    The full finalization (every source candidate and evidence id) stays in
    the workspace and trace events; echoing those lists back grows with the
    extraction and repeats ids the model already supplied.
    """
    if summary is None:
        return None
    return {
        "status": summary.get("status"),
        "builder_run_id": summary.get("builder_run_id"),
        "builder_invocation_id": summary.get("builder_invocation_id"),
        "finalized_candidate_count": summary.get("finalized_candidate_count"),
        "candidate_ids": list(summary.get("candidate_ids") or []),
        "source_candidate_count": len(summary.get("source_candidate_ids") or []),
        "evidence_record_count": len(summary.get("evidence_record_ids") or []),
        "validation_errors": list(summary.get("validation_errors") or []),
    }


def _builder_summary(workspace: Any, *, include_discarded: bool = False) -> Dict[str, Any]:
    """Compact, model-facing builder acknowledgment.

    Reports workspace identity, state and counts only. Neither the per-candidate
    list nor the workspace-wide id lists are embedded: both scale with staged
    candidates, and echoing them on every mutation made acknowledgments grow
    without bound (a single ``patch_*_observation`` return once reached ~240K
    chars). The authoritative staged state stays in the backend workspace and
    in trace events. Candidate ids and each candidate's pending refs and
    evidence ids are paged by the ``list_staged_*`` and ``find_staged_*`` tools.
    """
    snapshot = workspace.snapshot(redact_payload=True)
    all_candidates = snapshot["candidates"]
    active = [c for c in all_candidates if c.get("status") != "discarded"]
    discarded = [c for c in all_candidates if c.get("status") == "discarded"]
    counted = all_candidates if include_discarded else active
    return {
        "builder_run_id": snapshot.get("run_id"),
        "workspace_revision": snapshot.get("workspace_revision"),
        "state": snapshot.get("state"),
        "candidate_count": len(counted),
        "discarded_candidate_count": len(discarded),
        "pending_ref_count": len(snapshot["pending_ref_ids"]),
        "evidence_record_count": len(snapshot["evidence_record_ids"]),
        "finalization": _builder_finalization_summary(snapshot.get("finalization")),
        "reference_access": (
            "Use list_staged_* for the versioned index. Use find_staged_* with the "
            "row's detail_read arguments for exact fields, refs, evidence and validation errors. "
            "Retain workspace_revision when paging; restart the index if it changes."
        ),
    }


def _builder_candidate_index(candidate: Mapping[str, Any]) -> Dict[str, Any]:
    """Small index; all scientific fields and validation records remain readable."""
    fields = candidate.get("staged_fields") or {}
    return {
        "candidate_id": candidate.get("candidate_id"),
        "revision": candidate.get("revision"),
        "status": candidate.get("status"),
        "label": fields.get("label") or fields.get("where_expressed_statement"),
        "class_key": fields.get("class_key"),
        "semantic_class": fields.get("semantic_class"),
        "staged_field_count": len(fields),
        "pending_ref_count": len(candidate.get("pending_ref_ids") or []),
        "evidence_record_count": len(candidate.get("evidence_record_ids") or []),
        "validation_error_count": len(candidate.get("validation_errors") or []),
        **{key: candidate[key] for key in ("attribute_keys", "attribute_key_notices") if key in candidate},
        "detail_read": {
            "candidate_id": candidate.get("candidate_id"),
            "detail_path": "candidate",
            "detail_cursor": 0,
            "result_sha256": content_sha256(candidate),
            "include_discarded": candidate.get("status") == "discarded",
        },
    }


def _builder_page(
    workspace: Any,
    candidates: List[Dict[str, Any]],
    *,
    include_discarded: bool,
    limit: Any,
    offset: Any,
    total_key: str,
    decorate: Optional[Any] = None,
) -> Dict[str, Any]:
    """Render one caller-selected page of complete candidate indexes.

    Requested limits above BUILDER_LIST_MAX_LIMIT clamp (reported, not an
    error). A malformed or
    out-of-range offset is an explicit ``invalid_request``.
    """
    base = _builder_summary(workspace, include_discarded=include_discarded)
    total = len(candidates)
    try:
        cap, limit_metadata = clamp_page_limit(
            limit,
            default=_BUILDER_LIST_DEFAULT_LIMIT,
            maximum=_builder_list_max_limit(),
        )
        start = parse_offset(offset, total=total)
    except ValueError as exc:
        return {
            **base,
            **invalid_cursor(str(exc)),
            total_key: total,
            "candidates": [],
        }
    items = list(candidates[:start]) + [
        _builder_candidate_index(candidate if decorate is None else decorate(candidate))
        for candidate in candidates[start : start + cap]
    ]
    for candidate in items[start:]:
        candidate["detail_read"]["workspace_revision"] = workspace.revision

    def render(page: List[Dict[str, Any]], returned: int) -> Dict[str, Any]:
        next_offset = start + returned
        has_more = total > next_offset
        ended_by = "limit" if has_more else "end"
        return {
            **base,
            "candidates": page,
            total_key: total,
            "returned_candidate_count": returned,
            "offset": start,
            "next_offset": next_offset if has_more else None,
            "next_page": {"offset": next_offset, "workspace_revision": workspace.revision} if has_more else None,
            "truncated": has_more,
            "page_ended_by": ended_by,
            **limit_metadata,

        }

    page, _ = fit_page(
        items,
        start=start,
        limit=cap,
        render=render,
    )
    return page


def _builder_revision_error(workspace: Any, revision: Any, offset: Any) -> Optional[Dict[str, Any]]:
    message = None
    if revision is not None and (isinstance(revision, bool) or not isinstance(revision, int) or revision < 0):
        message = "workspace_revision must be a non-negative integer."
    elif isinstance(offset, int) and offset > 0 and revision is None:
        message = "Continue with both offset and workspace_revision from next_page."
    elif revision is not None and revision != workspace.revision:
        return {**invalid_cursor("Workspace changed; restart listing at offset 0.", error_code="stale_result_cursor"),
                "workspace_revision": workspace.revision, "candidates": [],
                "candidate_count": len(workspace.candidates), "matched_candidate_count": 0}
    if message:
        return {**invalid_cursor(message), "candidates": [],
                "candidate_count": len(workspace.candidates), "matched_candidate_count": 0}
    return None


def _builder_candidate_list(
    workspace: Any,
    *,
    include_discarded: bool = False,
    limit: int = _BUILDER_LIST_DEFAULT_LIMIT,
    offset: int = 0,
    decorate: Optional[Any] = None,
    workspace_revision: Optional[int] = None,
) -> Dict[str, Any]:
    """Bounded, pageable per-candidate listing for the ``list_staged_*`` tools.

    Returns the compact builder ack plus one page of versioned candidate
    indexes, with ``truncated`` / ``total_listed_candidate_count`` so the
    model knows more exist. Pass ``offset`` to step past earlier candidates and
    read ``next_offset`` to continue. Pages are bounded by
    BUILDER_LIST_MAX_LIMIT; selected records and their per-candidate ``decorate``
    additions are returned completely.
    """
    revision_error = _builder_revision_error(workspace, workspace_revision, offset)
    if revision_error:
        return revision_error

    snapshot = workspace.snapshot(redact_payload=False)
    candidates = snapshot["candidates"]
    if not include_discarded:
        candidates = [c for c in candidates if c.get("status") != "discarded"]
    return _builder_page(
        workspace,
        candidates,
        include_discarded=include_discarded,
        limit=limit,
        offset=offset,
        total_key="total_listed_candidate_count",
        decorate=decorate,
    )


def _search_builder_candidates(
    workspace: Any,
    *,
    field_value_contains: Optional[str] = None,
    pending_ref_id: Optional[str] = None,
    evidence_record_id: Optional[str] = None,
    candidate_id: Optional[str] = None,
    has_validation_errors: Optional[bool] = None,
    include_discarded: bool = False,
    limit: int = _BUILDER_LIST_DEFAULT_LIMIT,
    offset: int = 0,
    decorate: Optional[Any] = None,
    detail_path: Optional[str] = None,
    detail_cursor: Optional[int] = None,
    result_sha256: Optional[str] = None,
    workspace_revision: Optional[int] = None,
) -> Dict[str, Any]:
    """Search complete staged values and return compact versioned indexes.

    Filters use AND semantics. Discarded drafts require include_discarded.
    Exact reads use detail_path='candidate' or a nested path such as
    'candidate.staged_fields.attributes'. Retain that detail's sha256 on
    subsequent chunks; a changed value returns stale_result_cursor.
    """
    revision_error = _builder_revision_error(workspace, workspace_revision, offset)
    if revision_error:
        return revision_error

    needle = field_value_contains.lower() if field_value_contains else None
    unredacted = workspace.snapshot(redact_payload=False)["candidates"]
    matched: List[Dict[str, Any]] = []
    for candidate in unredacted:
        if not include_discarded and candidate.get("status") == "discarded":
            continue
        if candidate_id is not None and candidate.get("candidate_id") != candidate_id:
            continue
        if pending_ref_id is not None and pending_ref_id not in (
            candidate.get("pending_ref_ids") or []
        ):
            continue
        if evidence_record_id is not None and evidence_record_id not in (
            candidate.get("evidence_record_ids") or []
        ):
            continue
        if has_validation_errors is not None:
            errors = candidate.get("validation_errors") or []
            if bool(errors) != has_validation_errors:
                continue
        if needle is not None:
            # Search the staged-field VALUES only (not the field names), so a
            # search term that happens to appear in a field name does not produce
            # a spurious match.
            serialized = json.dumps(
                list((candidate.get("staged_fields") or {}).values()), default=str
            )
            if needle not in serialized.lower():
                continue
        matched.append(candidate)

    if detail_path is not None or detail_cursor is not None or result_sha256 is not None:
        # Resolve only through this invocation's workspace and the same filters.
        if not candidate_id or not detail_path or not (detail_path == "candidate" or detail_path.startswith("candidate.")) or len(matched) != 1:
            return {
                **invalid_cursor("Detail reads require one matching candidate_id and a path rooted at candidate."),
                "matched_candidate_count": len(matched),
            }
        if isinstance(detail_cursor, int) and detail_cursor > 0 and not result_sha256:
            return {**invalid_cursor("Continue detail reads with the returned detail.sha256."),
                    "matched_candidate_count": 1}
        candidate = matched[0] if decorate is None else decorate(matched[0])
        try:
            detail = detail_chunk(
                {"candidate": candidate},
                path=detail_path,
                cursor=detail_cursor,
                expected_sha256=result_sha256,

                extra={"matched_candidate_count": 1, "candidate_revision": candidate.get("revision"),
                       "workspace_revision": workspace.revision},
            )
            return {**detail, "matched_candidate_count": 1}
        except ValueError as exc:
            return {**invalid_cursor(str(exc)), "matched_candidate_count": 1}

    return _builder_page(
        workspace,
        matched,
        include_discarded=include_discarded,
        limit=limit,
        offset=offset,
        total_key="matched_candidate_count",
        decorate=decorate,
    )


@document_rationale_arg
def _stage_gene_expression_observation_impl(
    negated: StrictBool,
    pending_ref_id: str,
    evidence_record_ids: Annotated[List[str], Field(min_length=1)],
    where_expressed_statement: str,
    rationale: str,
    data_provider: str,
    subject: GeneExpressionSubjectInput,
    reference: GeneExpressionReferenceInput,
    controlled_fields: Annotated[List[GeneExpressionControlledFieldInput], Field(min_length=1)],
    condition_relations: Optional[List[ConditionRelationInput]] = None,
) -> AgrQueryResult:
    """Stage one gene-expression observation candidate through the builder workspace.

    Every value is staged in the paper's own wording and stays UNRESOLVED until its
    validator looks it up; extraction never looks up or supplies a validated identity. A
    controlled field carries its wording as ``mention`` (for the relation or a stage slim
    term, the allowed term name you chose) and, only when the paper itself prints one, the
    ontology ID as ``proposed_curie``. The stage is the developmental_stage_start controlled
    field: its mention is the paper's stage wording; leave it out when the paper states no
    stage.

    ``condition_relations`` is required-but-nullable under the strict tool schema: pass ``null`` (or
    ``[]``) when the paper states no experimental conditions; otherwise pass the nested
    ConditionRelation list (see ``<experimental_condition_rules>`` in the extractor prompt).

    Args:
        negated: True only when the paper explicitly reports expression was not
            detected in the specified location or stage; false for a positive
            expression observation. Silence about expression is not evidence of
            absence. Preserve the supporting paper wording in the evidence record.
        data_provider: The Alliance member database for the paper's organism, as its
            abbreviation (for example ZFIN, MGI, FB, WB). The data-provider validator
            confirms it against the Alliance provider list.
    """

    attempted_query = _attempt_query(
        "stage_gene_expression_observation",
        negated=negated,
        pending_ref_id=pending_ref_id,
        evidence_record_ids=evidence_record_ids,
        where_expressed_statement=where_expressed_statement,
        rationale=rationale,
        data_provider=data_provider,
        subject=subject.model_dump(mode="json") if hasattr(subject, "model_dump") else subject,
        reference=reference.model_dump(mode="json") if hasattr(reference, "model_dump") else reference,
        controlled_fields=[
            item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            for item in (controlled_fields or [])
        ],
    )
    _emit_gene_expression_builder_event(
        "gene_expression_builder.stage_requested",
        action="stage",
        input_summary=attempted_query,
    )
    try:
        stage_input = GeneExpressionStageInput(
            negated=negated,
            pending_ref_id=pending_ref_id,
            evidence_record_ids=evidence_record_ids,
            where_expressed_statement=where_expressed_statement,
            rationale=rationale,
            data_provider=data_provider,
            subject=subject,
            reference=reference,
            controlled_fields=controlled_fields,
            condition_relations=list(condition_relations or []),
        )
    except ValidationError as exc:
        return _gene_expression_validation_result(
            message="stage_gene_expression_observation failed input validation.",
            issues=_model_validation_issues(exc),
            method="stage_gene_expression_observation",
            attempted_query=attempted_query,
        )

    issues: List[Dict[str, Any]] = []

    controlled_values: List[Tuple[str, Dict[str, Any]]] = []
    single_valued_paths: set[str] = set()
    for controlled_field in stage_input.controlled_fields:
        field_path = controlled_field.field_path
        if not _GENE_EXPRESSION_CONTROLLED_TARGETS[field_path][1]:
            if field_path in single_valued_paths:
                issues.append(
                    {
                        "field_path": field_path,
                        "reason": "duplicate_controlled_field",
                        "message": f"{field_path} holds one value; stage it once.",
                    }
                )
                continue
            single_valued_paths.add(field_path)
        controlled_values.append(
            (
                field_path,
                _gene_expression_controlled_value(
                    field_path=field_path,
                    mention=controlled_field.mention,
                    proposed_curie=controlled_field.proposed_curie,
                ),
            )
        )
    if issues:
        return _gene_expression_validation_result(
            message="stage_gene_expression_observation rejected invalid builder input.",
            issues=issues,
            method="stage_gene_expression_observation",
            attempted_query=attempted_query,
        )

    workspace = get_active_extraction_builder_workspace()
    payload = _stage_payload_from_gene_expression_input(stage_input, controlled_values)
    candidate = workspace.stage_candidate(
        id_prefix="gex-candidate",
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
    _emit_gene_expression_builder_event(
        "gene_expression_builder.stage_completed",
        action="stage",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=1, lookup_status=LOOKUP_STATUS_SUCCESS)


def _patch_gene_expression_observation_impl(
    candidate_id: str,
    pending_ref_id: str,
    updates: Annotated[
        List[GeneExpressionPatchUpdateInput],
        Field(min_length=1, max_length=get_builder_patch_max_updates()),
    ],
) -> AgrQueryResult:
    """Patch enumerated fields on one staged gene-expression observation.

    Args:
        updates: Field updates, each a field_path with its string_value, bool_value,
            mention, proposed_curie or evidence_record_ids. For negated, supply true or
            false in bool_value and null in every other value slot; bool_value must be
            null for other fields. subject, reference and data_provider take the new
            paper wording in string_value. A controlled field takes its paper wording
            in mention and, only when the paper prints one, its ontology ID in
            proposed_curie; a list field gains one more value. These lookup-dependent
            values stay UNRESOLVED until their validator looks them up.
            A `rationale` update must be non-empty; it cannot be cleared.
    """

    attempted_query = _attempt_query(
        "patch_gene_expression_observation",
        candidate_id=candidate_id,
        pending_ref_id=pending_ref_id,
        updates=[
            item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            for item in (updates or [])
        ],
    )
    _emit_gene_expression_builder_event(
        "gene_expression_builder.patch_requested",
        action="patch",
        input_summary=attempted_query,
    )
    try:
        patch_input = GeneExpressionPatchInput(
            candidate_id=candidate_id,
            pending_ref_id=pending_ref_id,
            updates=updates,
        )
    except ValidationError as exc:
        return _gene_expression_validation_result(
            message="patch_gene_expression_observation failed input validation.",
            issues=_model_validation_issues(exc),
            method="patch_gene_expression_observation",
            attempted_query=attempted_query,
        )

    workspace = get_active_extraction_builder_workspace()
    try:
        candidate = workspace.get_candidate(patch_input.candidate_id)
    except KeyError as exc:
        return _gene_expression_validation_result(
            message=str(exc),
            issues=[
                {
                    "field_path": "candidate_id",
                    "reason": "unknown_candidate_id",
                    "message": str(exc),
                }
            ],
            method="patch_gene_expression_observation",
            attempted_query=attempted_query,
        )
    if patch_input.pending_ref_id not in candidate.pending_ref_ids:
        return _gene_expression_validation_result(
            message="patch_gene_expression_observation pending_ref_id does not match the staged candidate.",
            issues=[
                {
                    "field_path": "pending_ref_id",
                    "reason": "pending_ref_id_mismatch",
                    "message": "pending_ref_id must match the staged candidate.",
                }
            ],
            method="patch_gene_expression_observation",
            attempted_query=attempted_query,
        )

    issues: List[Dict[str, Any]] = []
    payload = deepcopy(candidate.staged_fields)
    evidence_ids = list(candidate.evidence_record_ids)
    for update in patch_input.updates:
        if update.field_path == "negated":
            payload["negated"] = update.bool_value
            continue
        if update.field_path in _CONTROLLED_GENE_EXPRESSION_FIELD_PATHS:
            _place_gene_expression_controlled_value(
                payload,
                field_path=update.field_path,
                value=_gene_expression_controlled_value(
                    field_path=update.field_path,
                    mention=update.mention or "",
                    proposed_curie=update.proposed_curie,
                ),
            )
            continue
        if update.field_path in _GENE_EXPRESSION_MENTION_PATCH_TARGETS:
            mention = update.string_value or ""
            target_path = _GENE_EXPRESSION_MENTION_PATCH_TARGETS[update.field_path]
            payload[target_path] = _gene_expression_mention_value(target_path, mention)
            continue
        if update.field_path == "evidence_record_ids":
            evidence_ids = list(update.evidence_record_ids or [])
            continue
        if update.field_path == "rationale":
            try:
                payload["rationale"] = normalize_rationale(update.string_value or "")
            except ValueError as exc:
                issues.append(
                    {"field_path": "rationale", "reason": "invalid_rationale", "message": str(exc)}
                )
            continue
        _set_dotted_payload_value(payload, update.field_path, update.string_value)

    if issues:
        return _gene_expression_validation_result(
            message="patch_gene_expression_observation rejected invalid builder input.",
            issues=issues,
            method="patch_gene_expression_observation",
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
    _emit_gene_expression_builder_event(
        "gene_expression_builder.patch_completed",
        action="patch",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=1, lookup_status=LOOKUP_STATUS_SUCCESS)


def _discard_gene_expression_observation_impl(
    candidate_id: str,
    reason: Optional[str],
) -> AgrQueryResult:
    """Discard one staged gene-expression observation candidate."""

    attempted_query = _attempt_query(
        "discard_gene_expression_observation",
        candidate_id=candidate_id,
        reason=reason,
    )
    _emit_gene_expression_builder_event(
        "gene_expression_builder.discard_requested",
        action="discard",
        input_summary=attempted_query,
    )
    try:
        discard_input = GeneExpressionDiscardInput(candidate_id=candidate_id, reason=reason)
    except ValidationError as exc:
        return _gene_expression_validation_result(
            message="discard_gene_expression_observation failed input validation.",
            issues=_model_validation_issues(exc),
            method="discard_gene_expression_observation",
            attempted_query=attempted_query,
        )
    workspace = get_active_extraction_builder_workspace()
    try:
        workspace.discard_candidate(discard_input.candidate_id, reason=discard_input.reason)
    except (KeyError, ExtractionBuilderError) as exc:
        return _gene_expression_validation_result(
            message=str(exc),
            issues=[
                {
                    "field_path": "candidate_id",
                    "reason": "discard_failed",
                    "message": str(exc),
                }
            ],
            method="discard_gene_expression_observation",
            attempted_query=attempted_query,
        )
    summary = {
        **_builder_summary(workspace, include_discarded=True),
        "discarded_candidate_id": discard_input.candidate_id,
    }
    _emit_gene_expression_builder_event(
        "gene_expression_builder.discard_completed",
        action="discard",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=summary["candidate_count"], lookup_status=LOOKUP_STATUS_SUCCESS)


def _list_staged_gene_expression_observations_impl(
    include_discarded: bool,
    limit: int = 50,
    offset: int = 0,
    workspace_revision: Optional[int] = None,
) -> AgrQueryResult:
    """List compact summaries for staged gene-expression observations, one page at a time."""

    attempted_query = _attempt_query(
        "list_staged_gene_expression_observations",
        include_discarded=include_discarded,
        limit=limit,
        offset=offset,
    )
    _emit_gene_expression_builder_event(
        "gene_expression_builder.list_requested",
        action="list",
        input_summary=attempted_query,
    )
    try:
        list_input = GeneExpressionListInput(
            include_discarded=include_discarded,
            limit=limit,
            offset=offset,
        )
    except ValidationError as exc:
        return _gene_expression_validation_result(
            message="list_staged_gene_expression_observations failed input validation.",
            issues=_model_validation_issues(exc),
            method="list_staged_gene_expression_observations",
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
    _emit_gene_expression_builder_event(
        "gene_expression_builder.list_completed",
        action="list",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=summary["candidate_count"], lookup_status=LOOKUP_STATUS_SUCCESS)


def _find_staged_gene_expression_observations_impl(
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
        "find_staged_gene_expression_observations",
        field_value_contains=field_value_contains,
        pending_ref_id=pending_ref_id,
        evidence_record_id=evidence_record_id,
        candidate_id=candidate_id,
        has_validation_errors=has_validation_errors,
        include_discarded=include_discarded,
        limit=limit,
        offset=offset,
    )
    _emit_gene_expression_builder_event(
        "gene_expression_builder.find_requested",
        action="find",
        input_summary=attempted_query,
    )
    try:
        find_input = GeneExpressionFindInput(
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
        return _gene_expression_validation_result(
            message="find_staged_gene_expression_observations failed input validation.",
            issues=_model_validation_issues(exc),
            method="find_staged_gene_expression_observations",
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
    _emit_gene_expression_builder_event(
        "gene_expression_builder.find_completed",
        action="find",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(
        data=summary,
        count=summary["matched_candidate_count"],
        lookup_status=LOOKUP_STATUS_SUCCESS,
    )


def _materialize_gene_expression_with_events(
    *,
    workspace: Any,
    candidate_ids: Sequence[str],
    evidence_records: Sequence[Mapping[str, Any]],
) -> Any:
    """Domain materializer wrapper that emits gene-expression builder events.

    This is the only gene-expression-specific step the generic builder-finalize
    orchestration calls. It wraps ``materialize_gene_expression_builder_state``
    with the pack's started/validation/completed trace events so the
    structural finalize control flow can stay project-agnostic.
    """

    candidate_id_list = list(candidate_ids)
    _emit_gene_expression_builder_event(
        "gene_expression_materializer.started",
        action="materialize",
        input_summary={
            "candidate_ids": candidate_id_list,
            "materializer_id": GENE_EXPRESSION_MATERIALIZER_ID,
        },
    )
    materialization = materialize_gene_expression_builder_state(
        workspace=workspace,
        candidate_ids=candidate_id_list,
        evidence_records=evidence_records,
    )
    if not materialization.ok or materialization.payload is None:
        _emit_gene_expression_builder_event(
            "gene_expression_materializer.validation_failed",
            action="materialize",
            input_summary={"candidate_ids": candidate_id_list},
            output_summary=materialization.summary(),
            validation={
                "status": "failed",
                "issues": [dict(issue) for issue in materialization.issues],
            },
        )
        return materialization
    _emit_gene_expression_builder_event(
        "gene_expression_materializer.evidence_provenance_summary",
        action="materialize",
        input_summary={"candidate_ids": candidate_id_list},
        output_summary=materialization.summary(),
    )
    _emit_gene_expression_builder_event(
        "gene_expression_materializer.completed",
        action="materialize",
        input_summary={"candidate_ids": candidate_id_list},
        output_summary={
            **materialization.summary(),
            "curatable_objects": materialization.payload.get("curatable_objects", []),
            "materialized_envelope": materialization.payload,
        },
    )
    return materialization


def _finalize_gene_expression_extraction_impl(
    candidate_ids: List[str],
) -> AgrQueryResult:
    """Finalize staged gene-expression candidates through the builder handoff contract.

    Pass candidate_ids=[] to explicitly finalize with no retained gene-expression observations.
    Omitting the call or returning only prose does not finalize an empty result.

    Thin domain adapter: input-schema validation + run-state snapshots + the
    gene-expression result shape live here; all structural staging/finalize
    control flow is delegated to the project-agnostic
    ``finalize_builder_extraction`` orchestration.
    """

    attempted_query = _attempt_query(
        "finalize_gene_expression_extraction",
        candidate_ids=candidate_ids,
    )
    _emit_gene_expression_builder_event(
        "gene_expression_builder.finalize_requested",
        action="finalize",
        input_summary=attempted_query,
    )
    try:
        GeneExpressionFinalizeInput(candidate_ids=candidate_ids)
    except ValidationError as exc:
        return _gene_expression_validation_result(
            message="finalize_gene_expression_extraction failed input validation.",
            issues=_model_validation_issues(exc),
            method="finalize_gene_expression_extraction",
            attempted_query=attempted_query,
        )

    workspace = get_active_extraction_builder_workspace()
    try:
        evidence_records = get_active_evidence_records_snapshot()
    except RuntimeError:
        # Missing run-scoped context is not recoverable; empty inputs become
        # explicit materialization validation issues downstream.
        evidence_records = []

    # Extraction records the paper's wording only; validators look every value up.
    outcome = finalize_builder_extraction(
        workspace=workspace,
        candidate_ids=candidate_ids,
        materialize=_materialize_gene_expression_with_events,
        evidence_records=evidence_records,
        materialized_candidate_prefix="gene-expression-envelope",
    )

    if not outcome.ok:
        return _gene_expression_validation_result(
            message=f"finalize_gene_expression_extraction {outcome.message}",
            issues=list(outcome.issues),
            method="finalize_gene_expression_extraction",
            attempted_query=attempted_query,
        )

    finalization = outcome.finalization
    summary = {
        "builder_finalization": _builder_finalization_summary(finalization.summary()),
        "builder": _builder_summary(workspace, include_discarded=True),
    }
    _emit_gene_expression_builder_event(
        "gene_expression_builder.finalize_completed",
        action="finalize",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(
        data=summary,
        count=finalization.finalized_candidate_count,
        lookup_status=LOOKUP_STATUS_SUCCESS,
    )


@function_tool(strict_mode=False)
def agr_species_context_lookup(
    species: Optional[str] = None,
    data_provider: Optional[str] = None,
    provider_name: Optional[str] = None,
    taxon_id: Optional[str] = None,
    limit: Optional[int] = None,
) -> AgrQueryResult:
    """Resolve only species/provider/taxon context for extraction agents.

    This intentionally exposes no gene-name, gene-ID, synonym, or generic entity
    lookup parameters. Gene identity resolution belongs to validator agents.
    """

    provider_query = provider_name
    if not provider_query and species:
        provider_query = species

    if data_provider or provider_query or taxon_id:
        return _AGR_QUERY_CALLABLE(
            method="get_data_provider",
            abbreviation=data_provider,
            provider_name=provider_query,
            taxon_id=taxon_id,
            limit=limit,
        )

    return _AGR_QUERY_CALLABLE(
        method="get_data_providers",
        limit=limit,
    )


def create_groq_agr_curation_query_tool():
    """Create Groq-compatible wrapper for AGR query tool.

    Groq enforces that every property listed in tool `properties` appears in
    `required`. To preserve optional AGR parameters, this wrapper accepts a
    compact required schema: `method` + `payload_json`.
    """

    @function_tool(
        name_override="agr_curation_query",
        description_override=(
            "Query AGR curation DB. Provide method and payload_json. "
            "payload_json must be a JSON object string containing any optional AGR args "
            "(gene_symbol, allele_symbol, data_provider, term, go_aspect, limit, etc). "
            "For bounded continuation include result_offset/result_sha256 or "
            "detail_path/detail_cursor from the previous result in payload_json."
        ),
    )
    def agr_curation_query_groq(method: str, payload_json: str) -> Any:
        payload_raw = (payload_json or "").strip()
        if not payload_raw:
            payload: Dict[str, Any] = {}
        else:
            try:
                parsed = json.loads(payload_raw)
            except json.JSONDecodeError as exc:
                return _err(f"payload_json must be valid JSON object string: {exc}")
            if not isinstance(parsed, dict):
                return _err("payload_json must decode to a JSON object")
            payload = parsed

        forwarded_kwargs: Dict[str, Any] = {
            key: payload.get(key) for key in _AGR_QUERY_OPTIONAL_ARG_KEYS
        }
        result = _AGR_QUERY_CALLABLE(method=method, **forwarded_kwargs)
        if full_tool_results_are_requested():
            return result
        body = result.model_dump(mode="json")
        try:
            bounded = bounded_json_result(
                body,
                offset=payload.get("result_offset"),
                expected_sha256=payload.get("result_sha256"),
                detail_path=payload.get("detail_path"),
                detail_cursor=payload.get("detail_cursor"),
            )
        except ValueError as exc:
            bounded = invalid_cursor(str(exc))
        # Even a rejected cursor follows a fresh lookup. Preserve its outcome
        # for the host without changing the cursor error or the result digest.
        if bounded is not None and result.partial_source_failure and bounded["status"] == "invalid_request":
            bounded.update(lookup_status=result.lookup_status, partial_source_failure=True)
        if bounded is not None and result.lookup_failure_code is not None:
            bounded.update(
                lookup_status=result.lookup_status,
                failure_classification=result.failure_classification,
                lookup_failure_code=result.lookup_failure_code,
            )
        return result if bounded is None else bounded

    return agr_curation_query_groq


# ---------------------------------------------------------------------------------------
# Public, LLM-facing FunctionTools for the run-state builder/resolver tools.
#
# The raw ``_*_impl`` functions above are plain sync functions that read run-scoped state
# (builder workspace / evidence records) via the agr_ai_curation_runtime
# ``get_active_*`` shims. The OpenAI Agents SDK runs sync function tools on worker threads,
# where event-loop contextvars do not reliably appear -- so the core rebuilds each of these
# per run with a closure that binds the run state inside the worker thread (see
# ``streaming_tools._bind_run_state_into_tools``). These decorated exports back the tool
# bindings and the initial agent tool list; they are swapped for the closure-bound build at
# run time. The tool bodies themselves are unchanged.
# ---------------------------------------------------------------------------------------
stage_gene_expression_observation = function_tool(
    strict_mode=True, name_override="stage_gene_expression_observation"
)(_stage_gene_expression_observation_impl)
patch_gene_expression_observation = function_tool(
    strict_mode=True, name_override="patch_gene_expression_observation"
)(_patch_gene_expression_observation_impl)
discard_gene_expression_observation = function_tool(
    strict_mode=True, name_override="discard_gene_expression_observation"
)(_discard_gene_expression_observation_impl)
list_staged_gene_expression_observations = function_tool(
    strict_mode=True, name_override="list_staged_gene_expression_observations"
)(_list_staged_gene_expression_observations_impl)
find_staged_gene_expression_observations = function_tool(
    strict_mode=True, name_override="find_staged_gene_expression_observations"
)(_find_staged_gene_expression_observations_impl)
finalize_gene_expression_extraction = function_tool(
    strict_mode=True, name_override="finalize_gene_expression_extraction"
)(_finalize_gene_expression_extraction_impl)
