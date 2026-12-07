"""Tests for shared domain validator result contracts."""

from typing import ClassVar

import pytest
from pydantic import BaseModel, Field, ValidationError

from src.schemas.domain_validator import (
    DomainValidatorBaseModel,
    DomainValidatorResultBase,
    ValidationTarget,
    ValidatorAgentRef,
    ValidatorCandidate,
    ValidatorOutputProjection,
    ValidatorPacketCandidateList,
    ValidatorPacketComponentList,
    ValidatorPacketContract,
    is_domain_validator_result_schema,
)


def _base_payload(status: str = "resolved") -> dict:
    return {
        "status": status,
        "request_id": "request-1",
        "validator_binding_id": "entity.lookup",
        "validator_agent": {
            "package_id": "demo.validators",
            "agent_id": "entity_validation",
        },
        "target": {
            "domain_pack_id": "demo.entity",
            "object_type": "entity_evidence",
            "field_path": "entity_id",
        },
        "resolved_values": {"entity_id": "DEMO:Entity0001"},
        "resolved_objects": [],
        "missing_expected_fields": [],
        "candidates": [],
        "lookup_attempts": [],
        "curator_message": "Entity reference resolved.",
        "explanation": "The lookup returned an exact primary ID match.",
    }


def test_domain_validator_result_accepts_resolved_and_unresolved_only():
    assert DomainValidatorResultBase.model_validate(_base_payload("resolved")).status == "resolved"
    assert DomainValidatorResultBase.model_validate(_base_payload("unresolved")).status == "unresolved"

    with pytest.raises(ValidationError):
        DomainValidatorResultBase.model_validate(_base_payload("under_development"))


def test_domain_validator_accepts_canonical_lookup_query_and_confidence_score():
    payload = _base_payload()
    payload["candidates"] = [
        {
            "value": "CHEBI:17160",
            "label": "17alpha-estradiol",
            "object_type": "ChemicalTerm",
            "score": 0.91,
            "matched_fields": {"name": "estradiol"},
            "details": {"source": "ebi_chebi", "raw_score": 48.159214},
        }
    ]
    payload["lookup_attempts"] = [
        {
            "provider": "ebi_chebi",
            "method": "compound",
            "query": {"chebi_id": "CHEBI:17160"},
            "result_count": 1,
            "outcome": "success",
        },
    ]

    result = DomainValidatorResultBase.model_validate(payload)

    assert result.candidates[0].score == 0.91
    assert result.candidates[0].details["raw_score"] == 48.159214
    assert result.lookup_attempts[0].query == {"chebi_id": "CHEBI:17160"}


@pytest.mark.parametrize(
    "query",
    [
        "https://www.ebi.ac.uk/chebi/backend/api/public/compound/17160/",
        "64153",
        None,
        ["CHEBI:17160"],
    ],
)
def test_domain_validator_rejects_non_object_lookup_query(query):
    payload = _base_payload()
    payload["lookup_attempts"] = [
        {
            "provider": "ebi_chebi",
            "method": "compound",
            "query": query,
            "result_count": 1,
            "outcome": "success",
        }
    ]

    with pytest.raises(ValidationError):
        DomainValidatorResultBase.model_validate(payload)


def test_domain_validator_requires_lookup_query():
    payload = _base_payload()
    payload["lookup_attempts"] = [
        {
            "provider": "ebi_chebi",
            "method": "compound",
            "result_count": 1,
            "outcome": "success",
        }
    ]

    with pytest.raises(ValidationError):
        DomainValidatorResultBase.model_validate(payload)


@pytest.mark.parametrize("score", [-0.01, 1.01, 48.159214])
def test_domain_validator_rejects_out_of_range_confidence_scores(score):
    payload = _base_payload()
    payload["candidates"] = [
        {
            "value": "CHEBI:17160",
            "score": score,
            "details": {"source": "ebi_chebi"},
        }
    ]

    with pytest.raises(ValidationError):
        DomainValidatorResultBase.model_validate(payload)


def test_domain_validator_accepts_blocked_lookup_attempt_outcome():
    payload = _base_payload("unresolved")
    payload["resolved_values"] = {}
    payload["missing_expected_fields"] = ["entity_id"]
    payload["lookup_attempts"] = [
        {
            "provider": "agr_curation_query",
            "method": "search_alleles",
            "query": {"allele_symbol": "N fa-g"},
            "result_count": 0,
            "outcome": "blocked",
        }
    ]

    result = DomainValidatorResultBase.model_validate(payload)

    assert result.lookup_attempts[0].outcome == "blocked"


def test_domain_validator_requires_explicit_status():
    payload = _base_payload()
    del payload["status"]
    payload["resolved_objects"] = [{"curie": "DOID:898", "name": "ADPKD"}]
    payload["lookup_attempts"] = [
        {
            "provider": "agr_curation_query",
            "method": "search_ontology_terms",
            "query": {"term": "autosomal dominant polycystic kidney disease"},
            "result_count": 1,
            "outcome": "success",
        }
    ]

    with pytest.raises(ValidationError):
        DomainValidatorResultBase.model_validate(payload)


def test_domain_validator_schema_detection_requires_inheritance():
    class InheritedResult(DomainValidatorResultBase):
        pass

    class EmbeddedResult(BaseModel):
        result: DomainValidatorResultBase

    class SummaryOnly(BaseModel):
        summary: str

    assert is_domain_validator_result_schema(InheritedResult)
    assert not is_domain_validator_result_schema(EmbeddedResult)
    assert not is_domain_validator_result_schema(SummaryOnly)


def test_support_models_are_strict():
    with pytest.raises(ValidationError):
        ValidatorAgentRef.model_validate(
            {"package_id": "demo.validators", "agent_id": "entity_validation", "extra": True}
        )

    with pytest.raises(ValidationError):
        ValidationTarget.model_validate({"domain_pack_id": "demo.entity", "extra": True})


def test_validator_output_projection_requires_explicit_safe_field_names():
    projection = ValidatorOutputProjection.model_validate(
        {
            "row_list_field": "projected_records",
            "identity_fields": ["record_key"],
            "label_fields": ["label"],
            "inherited_parent_fields": ["source_name"],
        }
    )

    assert projection.row_list_field == "projected_records"
    assert projection.identity_fields == ("record_key",)
    assert projection.label_fields == ("label",)
    assert projection.inherited_parent_fields == ("source_name",)

    for invalid in (
        {"row_list_field": "", "identity_fields": ["record_key"]},
        {"row_list_field": "records", "identity_fields": []},
        {"row_list_field": "records", "identity_fields": ["record.key"]},
        {
            "row_list_field": "records",
            "identity_fields": ["record_key", "record_key"],
        },
        {
            "row_list_field": "records",
            "identity_fields": ["record_key"],
            "unexpected": True,
        },
    ):
        with pytest.raises(ValidationError):
            ValidatorOutputProjection.model_validate(invalid)


def test_validator_packet_contract_validates_declared_fields_without_changing_json_schema():
    class SampleRow(DomainValidatorBaseModel):
        item_id: str

    class SampleComponent(DomainValidatorBaseModel):
        status: str
        candidates: list[ValidatorCandidate] = Field(default_factory=list)
        resolved_values: dict = Field(default_factory=dict)

    class PlainResult(DomainValidatorResultBase):
        item_candidates: list[SampleRow] = Field(default_factory=list)
        parts: list[SampleComponent] = Field(default_factory=list)

    class ContractedResult(DomainValidatorResultBase):
        __packet_contract__: ClassVar[ValidatorPacketContract] = ValidatorPacketContract(
            candidate_lists=(
                ValidatorPacketCandidateList(
                    field_name="item_candidates",
                    identity_fields=("item_id",),
                ),
            ),
            component_lists=(ValidatorPacketComponentList(field_name="parts"),),
            candidate_label_fields=("title",),
            candidate_detail_fields=("short_citation",),
        )

        item_candidates: list[SampleRow] = Field(default_factory=list)
        parts: list[SampleComponent] = Field(default_factory=list)

    plain_schema = PlainResult.model_json_schema()
    contracted_schema = ContractedResult.model_json_schema()
    plain_schema["title"] = contracted_schema["title"] = "SameTitle"
    assert plain_schema == contracted_schema, "ClassVar packet contract never alters JSON schema"

    with pytest.raises(ValueError, match="must name a list field"):
        class UnknownCandidateList(DomainValidatorResultBase):
            __packet_contract__: ClassVar[ValidatorPacketContract] = ValidatorPacketContract(
                candidate_lists=(
                    ValidatorPacketCandidateList(field_name="missing_list", identity_fields=("item_id",)),
                ),
            )

    with pytest.raises(ValueError, match="not declared by SampleRow"):
        class UnknownIdentityField(DomainValidatorResultBase):
            __packet_contract__: ClassVar[ValidatorPacketContract] = ValidatorPacketContract(
                candidate_lists=(
                    ValidatorPacketCandidateList(field_name="item_candidates", identity_fields=("wrong_id",)),
                ),
            )

            item_candidates: list[SampleRow] = Field(default_factory=list)

    with pytest.raises(ValueError, match="must be a validator-specific field"):
        class BaseFieldNotAllowed(DomainValidatorResultBase):
            __packet_contract__: ClassVar[ValidatorPacketContract] = ValidatorPacketContract(
                candidate_lists=(
                    ValidatorPacketCandidateList(field_name="candidates", identity_fields=("value",)),
                ),
            )

    with pytest.raises(ValueError, match="not declared by SampleRow"):
        class BadComponentModel(DomainValidatorResultBase):
            __packet_contract__: ClassVar[ValidatorPacketContract] = ValidatorPacketContract(
                component_lists=(ValidatorPacketComponentList(field_name="parts"),),
            )

            parts: list[SampleRow] = Field(default_factory=list)
