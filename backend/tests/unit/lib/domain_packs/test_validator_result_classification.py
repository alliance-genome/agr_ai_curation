"""The full outcome matrix of an unresolved validator result's classification (ALL-1283 fix4).

A decisive classification (not_found, ambiguous, conflict, rejected_candidates)
overrules a value that reads as resolved; a non-decisive one never does.
"""

from __future__ import annotations

import pytest

from src.lib.domain_packs.resolvable_values import DECISIVE_OUTCOMES, lookup_outcome_for_failure
from src.lib.domain_packs.validator_result_classification import validator_failure_classification
from src.schemas.domain_validator import DomainValidatorResultBase

# Every single lookup outcome and every pair, as the lookups of one unresolved result.
MATRIX = {
    ("success",): "rejected_candidates",
    ("not_found",): "not_found",
    ("ambiguous",): "ambiguous",
    ("conflict",): "conflict",
    ("blocked",): "blocked",
    ("error",): "transient",
    ("success", "not_found"): "rejected_candidates",
    ("success", "ambiguous"): "ambiguous",
    ("success", "conflict"): "conflict",
    ("success", "blocked"): "blocked",
    ("success", "error"): "transient",
    ("not_found", "ambiguous"): "ambiguous",
    ("not_found", "conflict"): "conflict",
    ("not_found", "blocked"): "blocked",
    ("not_found", "error"): "transient",
    ("ambiguous", "conflict"): "ambiguous",
    ("ambiguous", "blocked"): "blocked",
    ("ambiguous", "error"): "transient",
    ("conflict", "blocked"): "blocked",
    ("conflict", "error"): "transient",
    ("blocked", "error"): "transient",
}


def _result(outcomes, *, missing=(), resolved_values=None, methods=None):
    return DomainValidatorResultBase.model_validate({
        "status": "unresolved", "request_id": "request-1", "validator_binding_id": "fixture.lookup",
        "validator_agent": {"package_id": "fixture.validators", "agent_id": "lookup"},
        "target": {"object_type": "Observation", "field_path": "site", "domain_pack_id": "fixture.pack"},
        "resolved_values": resolved_values or {}, "resolved_objects": [],
        "missing_expected_fields": list(missing), "candidates": [],
        "lookup_attempts": [
            {"provider": "fixture", "method": (methods or {}).get(index, "lookup"), "query": {},
             "result_count": 0, "outcome": outcome}
            for index, outcome in enumerate(outcomes)
        ],
        "curator_message": None, "explanation": "Fixture.",
    })


@pytest.mark.parametrize("missing", [(), ("curie", "name")], ids=["no_missing", "all_missing"])
@pytest.mark.parametrize(("outcomes", "classification"), list(MATRIX.items()), ids=lambda value: str(value))
def test_every_lookup_outcome_combination_classifies_as_the_table_says(outcomes, classification, missing):
    """An unresolved result that filled no expected field lists them all as missing whatever the
    reason; the lookups decide, in either order."""

    assert validator_failure_classification(_result(outcomes, missing=missing)) == classification
    assert validator_failure_classification(_result(tuple(reversed(outcomes)), missing=missing)) == classification


@pytest.mark.parametrize("outcomes", [key for key in MATRIX if {"error", "blocked"} & set(key)])
def test_a_lookup_that_could_not_run_never_makes_a_result_decisive(outcomes):
    """S1: an outage (error) or a blocked lookup never overrules a value."""

    classification = validator_failure_classification(_result(outcomes, missing=("curie", "name")))
    assert lookup_outcome_for_failure(classification) not in DECISIVE_OUTCOMES


@pytest.mark.parametrize("outcomes", [("success",), ("not_found",), ("ambiguous",), ("success", "not_found")])
def test_a_partly_filled_result_is_incomplete(outcomes):
    """Some expected fields filled, others missing: a genuinely incomplete result, non-decisive."""

    result = _result(outcomes, missing=("name",), resolved_values={"curie": "ONT:1"})
    assert validator_failure_classification(result) == "missing_expected_result_field"


def test_a_result_without_lookups_preserves_an_explicit_unresolved_judgment():
    assert validator_failure_classification(_result((), missing=("curie",))) == "unresolved"
    assert validator_failure_classification(_result(())) == "unresolved"


@pytest.mark.parametrize(("method", "classification"), [
    ("invalid_schema", "invalid_schema"), ("validator_agent_error", "transient"),
])
def test_a_validator_that_failed_to_produce_a_result_is_never_decisive(method, classification):
    for outcomes in MATRIX:
        result = _result(outcomes, missing=("curie",), methods={0: method})
        assert validator_failure_classification(result) == classification


@pytest.mark.parametrize("empty", [None, "", [], {}])
@pytest.mark.parametrize(("outcomes", "classification"), [
    (("not_found",), "not_found"), (("success",), "rejected_candidates"),
])
def test_an_empty_resolved_value_fills_nothing(empty, outcomes, classification):
    """V1: a result carrying an expected field with no value is not partly filled."""

    result = _result(outcomes, missing=("curie", "name"), resolved_values={"curie": empty})
    assert validator_failure_classification(result) == classification


def test_single_retained_candidate_classifies_as_unresolved_not_ambiguous():
    """Single plausible candidate (with or without excluded rows) is not 'Several matches'."""
    from src.schemas.domain_validator import CandidateSearchSummary

    class SearchResult(DomainValidatorResultBase):
        search_summary: CandidateSearchSummary

    single_hit = SearchResult.model_validate({
        **_result(("ambiguous",)).model_dump(),
        "candidates": [
            {
                "value": "ENTITY:5750793",
                "label": "Gt(ROSA)26Sor<sup>tm47(CAG-EGFP*)Hze</sup>",
                "details": {"scientific_assessment": {"disposition": "plausible", "explanation": "Sole Ai47 hit."}},
            },
            {
                "value": "ENTITY:9999999",
                "label": "Other<sup>1</sup>",
                "details": {"scientific_assessment": {"disposition": "excluded", "explanation": "Wrong gene."}},
            },
        ],
        "search_summary": {
            "discovered_count": 2,
            "displayed_count": 2,
            "assessed_count": 2,
            "retained_count": 1,
            "resolved_count": 0,
            "search_incomplete": False,
        },
    })
    assert validator_failure_classification(single_hit) == "unresolved"
    assert lookup_outcome_for_failure("unresolved") == "unresolved"
    assert "unresolved" in DECISIVE_OUTCOMES

    multi_hit = SearchResult.model_validate({
        **_result(("ambiguous",)).model_dump(),
        "candidates": [
            {
                "value": "ENTITY:3590684",
                "label": "Pvalb<sup>tm1(cre)Arbr</sup>",
                "details": {"scientific_assessment": {"disposition": "plausible"}},
            },
            {
                "value": "ENTITY:4421793",
                "label": "Pvalb<sup>tm1.1(cre)Aibs</sup>",
                "details": {"scientific_assessment": {"disposition": "plausible"}},
            },
        ],
        "search_summary": {
            "discovered_count": 2,
            "displayed_count": 2,
            "assessed_count": 2,
            "retained_count": 2,
            "resolved_count": 0,
            "search_incomplete": False,
        },
    })
    assert validator_failure_classification(multi_hit) == "ambiguous"


def test_single_assessed_candidate_without_search_summary_classifies_as_unresolved():
    base = _result(("ambiguous",)).model_dump()
    single_without_summary = DomainValidatorResultBase.model_validate({
        **base,
        "candidates": [
            {"value": "ENTITY:5750793", "label": "Ai47", "details": {"scientific_assessment": {"disposition": "plausible"}}},
            {"value": "ENTITY:111", "label": "Wrong", "details": {"scientific_assessment": {"disposition": "excluded"}}},
        ],
    })
    assert validator_failure_classification(single_without_summary) == "unresolved"

    two_without_summary = DomainValidatorResultBase.model_validate({
        **base,
        "candidates": [
            {"value": "ENTITY:1", "label": "A"},
            {"value": "ENTITY:2", "label": "B"},
        ],
    })
    assert validator_failure_classification(two_without_summary) == "ambiguous"

    unassessed_single_without_summary = DomainValidatorResultBase.model_validate({
        **base,
        "lookup_attempts": [
            {"provider": "fixture", "method": "search", "query": {}, "result_count": 1, "outcome": "ambiguous"},
        ],
        "candidates": [
            {"value": "ENTITY:1", "label": "A"},
        ],
    })
    assert validator_failure_classification(unassessed_single_without_summary) == "ambiguous"

    all_excluded_without_summary = DomainValidatorResultBase.model_validate({
        **base,
        "lookup_attempts": [
            {
                "provider": "fixture",
                "method": "search",
                "query": {},
                "result_count": 1,
                "outcome": "ambiguous",
                "coverage": {"complete": True},
            },
        ],
        "candidates": [
            {"value": "ENTITY:1", "label": "A", "details": {"scientific_assessment": {"disposition": "excluded"}}},
        ],
    })
    assert validator_failure_classification(all_excluded_without_summary) == "rejected_candidates"

    incomplete_excluded_without_summary = DomainValidatorResultBase.model_validate({
        **base,
        "lookup_attempts": [
            {
                "provider": "fixture",
                "method": "search",
                "query": {},
                "result_count": 2,
                "outcome": "ambiguous",
                "coverage": {"complete": False, "result_capped": True},
            },
        ],
        "candidates": [
            {"value": "ENTITY:1", "label": "A", "details": {"scientific_assessment": {"disposition": "excluded"}}},
        ],
    })
    assert validator_failure_classification(incomplete_excluded_without_summary) == "unresolved"

    mixed_attempts_unassessed_row = DomainValidatorResultBase.model_validate({
        **base,
        "lookup_attempts": [
            {
                "provider": "fixture",
                "method": "search",
                "query": {},
                "result_count": 2,
                "outcome": "ambiguous",
                "coverage": {"complete": True},
            },
            {
                "provider": "fixture",
                "method": "get_by_id",
                "query": {},
                "result_count": 1,
                "outcome": "success",
                "coverage": {"complete": True},
            },
        ],
        "candidates": [
            {"value": "ENTITY:1", "label": "A", "details": {"scientific_assessment": {"disposition": "excluded"}}},
            {"value": "ENTITY:2", "label": "B", "details": {"scientific_assessment": {"disposition": "excluded"}}},
        ],
    })
    assert validator_failure_classification(mixed_attempts_unassessed_row) == "unresolved"


def test_ambiguous_lookup_with_zero_retained_candidates_classifies_rejected_or_unresolved():
    from src.schemas.domain_validator import CandidateSearchSummary

    class SearchResult(DomainValidatorResultBase):
        search_summary: CandidateSearchSummary

    all_excluded_complete = SearchResult.model_validate({
        **_result(("ambiguous",)).model_dump(),
        "candidates": [
            {
                "value": "ENTITY:1",
                "label": "Wrong<sup>1</sup>",
                "details": {"scientific_assessment": {"disposition": "excluded"}},
            },
        ],
        "search_summary": {
            "discovered_count": 1,
            "displayed_count": 1,
            "assessed_count": 1,
            "retained_count": 0,
            "resolved_count": 0,
            "search_incomplete": False,
        },
    })
    assert validator_failure_classification(all_excluded_complete) == "rejected_candidates"

    incomplete_zero_retained = SearchResult.model_validate({
        **_result(("ambiguous",)).model_dump(),
        "candidates": [],
        "search_summary": {
            "discovered_count": 2,
            "displayed_count": 0,
            "assessed_count": 0,
            "retained_count": 0,
            "resolved_count": 0,
            "search_incomplete": True,
        },
    })
    assert validator_failure_classification(incomplete_zero_retained) == "unresolved"


def test_validation_runtime_maps_single_candidate_unresolved_finding_not_ambiguous():
    from src.lib.curation_workspace.validation_runtime import _field_status_for_finding
    from src.schemas.curation_workspace import (
        DomainEnvelopeValidationFindingProjection,
        DomainEnvelopeValidationStatus,
        FieldValidationStatus,
    )

    finding = DomainEnvelopeValidationFindingProjection(
        envelope_id="env-1",
        envelope_revision=1,
        finding_id="f-single",
        severity="warning",
        finding_status="open",
        summary_status=DomainEnvelopeValidationStatus.UNRESOLVED,
        code="domain_pack.validator_unresolved",
        message="Single plausible candidate requires confirmation.",
        details={
            "failure_classification": "unresolved",
            "lookup_attempts": [{"lookup_status": "ambiguous"}],
        },
    )
    assert _field_status_for_finding(finding) is FieldValidationStatus.UNRESOLVED

    multi_finding = finding.model_copy(
        update={"details": {"failure_classification": "ambiguous", "lookup_attempts": [{"lookup_status": "ambiguous"}]}},
    )
    assert _field_status_for_finding(multi_finding) is FieldValidationStatus.AMBIGUOUS
