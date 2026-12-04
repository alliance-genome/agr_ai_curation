"""Alliance gene-expression builder tool tests."""

from __future__ import annotations

from copy import deepcopy
from collections.abc import Mapping
from typing import Any

import pytest

from agr_ai_curation_alliance.tools import agr_curation
from agr_ai_curation_alliance.domain_packs.gene_expression import (
    GeneExpressionExportAdapter,
    GENE_EXPRESSION_TARGET_KEY,
)
from src.schemas.curation_workspace import SubmissionMode
from src.lib.openai_agents import extraction_builder_workspace as builder
from src.lib.openai_agents.tools import evidence_workspace


def _tool_fn(tool: Any, name: str):
    return agr_curation._unwrap_function_tool_callable(tool, name)


def _workspace() -> builder.ExtractionBuilderWorkspace:
    return builder.ExtractionBuilderWorkspace(
        run_id="trace-gex",
        document_id="doc-1",
        domain_pack_id=agr_curation.GENE_EXPRESSION_DOMAIN_PACK_ID,
        agent_id="gene_expression_extraction",
    )


def _no_database_lookup(**kwargs: Any):
    raise AssertionError(f"extraction must never search a database; called with {kwargs}")


_SUBJECT = {"mention": "pef-1", "proposed_primary_external_id": None}
_REFERENCE = {"mention": "PMID:39550471"}
_NOT_VALIDATED = {
    "resolution_state": "unresolved",
    "lookup_outcome": "not_validated",
    "validator_explanation": "Not validated yet.",
}


def _relation_field(mention: str = "is_expressed_in") -> dict[str, Any]:
    return {"field_path": "relation.name", "mention": mention, "proposed_curie": None}


def _controlled_field(field_path: str, mention: str, proposed_curie: str | None = None) -> dict[str, Any]:
    return {"field_path": field_path, "mention": mention, "proposed_curie": proposed_curie}


@pytest.fixture
def active_builder_context(monkeypatch):
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(agr_curation, "write_extraction_trace_event", lambda **event: events.append(event) or event)
    monkeypatch.setattr(builder, "write_extraction_trace_event", lambda **event: events.append(event) or event)
    # Extraction reads the paper; any database lookup fails the test.
    monkeypatch.setattr(agr_curation, "_AGR_QUERY_CALLABLE", _no_database_lookup)
    workspace = _workspace()
    evidence_records = [
        {
            "evidence_record_id": "evidence-67598e5688f123c8",
            "entity": "pef-1",
            "verified_quote": "PEF-1::GFP expression was detected in the cilium.",
            "chunk_id": "chunk-1",
            "document_id": "doc-1",
            "page": 3,
            "section": "Results",
            "pending_ref_id": "gene-expression-annotation-pef-1",
            "field_path": "where_expressed_statement",
            "field_paths": [
                "where_expressed_statement",
                "expression_pattern.where_expressed.anatomical_structure",
            ],
            "envelope_target": {
                "pending_ref_id": "gene-expression-annotation-pef-1",
                "field_path": "where_expressed_statement",
            },
            "envelope_targets": [
                {
                    "pending_ref_id": "gene-expression-annotation-pef-1",
                    "field_path": "where_expressed_statement",
                },
                {
                    "pending_ref_id": "gene-expression-annotation-pef-1",
                    "field_path": "expression_pattern.where_expressed.anatomical_structure",
                },
                {
                    "pending_ref_id": "gene-expression-annotation-pef-2",
                    "field_path": "where_expressed_statement",
                },
                {
                    "pending_ref_id": "gene-expression-annotation-pef-2",
                    "field_path": "expression_pattern.where_expressed.anatomical_structure",
                },
            ],
        }
    ]
    builder_token = builder.set_active_extraction_builder_workspace(workspace)
    evidence_token = evidence_workspace.set_active_evidence_records(evidence_records)
    try:
        yield workspace, events
    finally:
        evidence_workspace.reset_active_evidence_records(evidence_token)
        builder.reset_active_extraction_builder_workspace(builder_token)


def _stage(**overrides: Any):
    arguments = {
        "pending_ref_id": "gene-expression-annotation-pef-1",
        "evidence_record_ids": ["evidence-67598e5688f123c8"],
        "where_expressed_statement": "PEF-1::GFP expression in the cilium",
        "rationale": "Anti-GFP staining localizes the reporter to the cilium, not the cell body.",
        "data_provider": "WB",
        "negated": False,
        "subject": _SUBJECT,
        "reference": _REFERENCE,
        "controlled_fields": [_relation_field()],
    }
    arguments.update(overrides)
    return _tool_fn(
        agr_curation.stage_gene_expression_observation,
        "stage_gene_expression_observation",
    )(**arguments)


def _stage_valid_observation():
    return _stage()


def _stage_materializable_observation(
    *extra_controlled_fields: dict[str, Any],
    anatomy: dict[str, Any] | None = None,
):
    return _stage(
        controlled_fields=[
            _relation_field(),
            _controlled_field("expression_experiment.expression_assay_used", "GFP reporter"),
            _controlled_field("expression_pattern.when_expressed.developmental_stage_start", "L2 larvae"),
            anatomy
            or _controlled_field("expression_pattern.where_expressed.anatomical_structure", "cilia"),
            *extra_controlled_fields,
        ],
    )


def _finalize(candidate_ids: list[str]):
    return _tool_fn(
        agr_curation.finalize_gene_expression_extraction,
        "finalize_gene_expression_extraction",
    )(candidate_ids=candidate_ids)


def _patch(updates: list[dict[str, Any]]):
    return _tool_fn(
        agr_curation.patch_gene_expression_observation,
        "patch_gene_expression_observation",
    )(
        candidate_id="gex-candidate-1",
        pending_ref_id="gene-expression-annotation-pef-1",
        updates=[
            {
                "string_value": None,
                "bool_value": None,
                "mention": None,
                "proposed_curie": None,
                "evidence_record_ids": None,
                **update,
            }
            for update in updates
        ],
    )


def _restage(workspace: builder.ExtractionBuilderWorkspace, staged_fields: dict[str, Any], **changes: Any) -> None:
    candidate = workspace.get_candidate("gex-candidate-1")
    workspace.upsert_candidate(
        candidate_id="gex-candidate-1",
        staged_fields=staged_fields,
        pending_ref_ids=candidate.pending_ref_ids,
        evidence_record_ids=changes.get("evidence_record_ids", candidate.evidence_record_ids),
        status=builder.CANDIDATE_STATUS_VALID,
    )


def test_gene_expression_builder_tool_schemas_are_strict():
    tools = [
        agr_curation.stage_gene_expression_observation,
        agr_curation.patch_gene_expression_observation,
        agr_curation.discard_gene_expression_observation,
        agr_curation.list_staged_gene_expression_observations,
        agr_curation.finalize_gene_expression_extraction,
    ]

    for tool in tools:
        schema = getattr(tool, "params_json_schema", {}) or {}
        assert schema.get("additionalProperties") is False
        assert set(schema.get("required") or []) == set((schema.get("properties") or {}).keys())
        _assert_closed_objects(schema)

    stage_schema = getattr(agr_curation.stage_gene_expression_observation, "params_json_schema", {})
    assert "maxItems" not in stage_schema["properties"]["evidence_record_ids"]
    controlled_schema = _defs_schema(stage_schema, "GeneExpressionControlledFieldInput")
    # Extraction stages paper wording (and a paper-stated ID); it never takes a resolved value.
    assert set(controlled_schema["properties"]) == {"field_path", "mention", "proposed_curie"}
    assert "never the validated value" in controlled_schema["properties"]["proposed_curie"]["description"]

    patch_schema = getattr(agr_curation.patch_gene_expression_observation, "params_json_schema", {})
    update_schema = _defs_schema(patch_schema, "GeneExpressionPatchUpdateInput")
    assert "enum" in update_schema["properties"]["field_path"]
    assert "free_form.path" not in update_schema["properties"]["field_path"]["enum"]


def _assert_closed_objects(schema: Mapping[str, Any]) -> None:
    if schema.get("type") == "object":
        assert schema.get("additionalProperties") is False
        assert set(schema.get("required") or []) == set((schema.get("properties") or {}).keys())
    for value in schema.values():
        if isinstance(value, Mapping):
            _assert_closed_objects(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, Mapping):
                    _assert_closed_objects(item)


def _defs_schema(schema: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    defs = schema.get("$defs") or schema.get("definitions") or {}
    return defs[name]


# ---------------------------------------------------------------------------------------
# Extraction never searches: every value is staged in the paper's wording, not validated.
# ---------------------------------------------------------------------------------------


def test_stage_records_every_value_as_paper_wording_not_yet_validated(active_builder_context):
    workspace, events = active_builder_context

    result = _stage_materializable_observation()

    assert result.status == "ok"
    candidate = workspace.candidates["gex-candidate-1"]
    assert candidate.evidence_record_ids == ["evidence-67598e5688f123c8"]
    staged = candidate.staged_fields
    assert "metadata" not in staged
    assert staged["relation"] == {
        "name": None,
        "vocabulary": None,
        "id": None,
        "mention": "is_expressed_in",
        **_NOT_VALIDATED,
    }
    assert staged["data_provider"] == {"abbreviation": None, "mention": "WB", **_NOT_VALIDATED}
    anatomy = staged["expression_pattern"]["where_expressed"]["anatomical_structure"]
    assert anatomy == {"curie": None, "name": None, "mention": "cilia", **_NOT_VALIDATED}
    stage = staged["expression_pattern"]["when_expressed"]["developmental_stage_start"]
    assert (stage["curie"], stage["name"], stage["mention"]) == (None, None, "L2 larvae")
    assert stage["lookup_outcome"] == "not_validated"
    # The paper's stage wording is the stage term's mention; validation fills the stage name.
    assert "when_expressed_stage_name" not in staged
    assert any(event["event_type"] == "gene_expression_builder.stage_completed" for event in events)


def test_stage_keeps_a_curie_the_paper_states_only_as_a_proposal(active_builder_context):
    workspace, _events = active_builder_context

    result = _stage_materializable_observation(
        anatomy=_controlled_field(
            "expression_pattern.where_expressed.anatomical_structure", "cilia", "WBbt:0005733"
        ),
    )

    assert result.status == "ok"
    anatomy = workspace.candidates["gex-candidate-1"].staged_fields["expression_pattern"][
        "where_expressed"
    ]["anatomical_structure"]
    assert anatomy == {
        "curie": None,
        "name": None,
        "mention": "cilia",
        "proposed_curie": "WBbt:0005733",
        **_NOT_VALIDATED,
    }


def test_stage_keeps_a_gene_id_the_paper_states_only_as_a_proposal(active_builder_context):
    workspace, _events = active_builder_context

    result = _stage(subject={"mention": "pef-1", "proposed_primary_external_id": "WBGene00003914"})

    assert result.status == "ok"
    assert workspace.candidates["gex-candidate-1"].staged_fields["expression_annotation_subject"] == {
        "primary_external_id": None,
        "gene_symbol": None,
        "mention": "pef-1",
        "proposed_primary_external_id": "WBGene00003914",
        **_NOT_VALIDATED,
    }


@pytest.mark.parametrize(
    "field_path",
    ["relation.name", "expression_pattern.when_expressed.stage_uberon_slim_terms"],
)
def test_stage_rejects_a_curie_on_a_fixed_choice_field(active_builder_context, field_path):
    result = _stage(
        controlled_fields=[
            _relation_field(),
            _controlled_field(field_path, "UBERON:0000068", "UBERON:0000068"),
        ]
    )

    assert result.status == "error"
    [issue] = result.data["validation_issues"]
    assert "fixed choice named by its term name; pass proposed_curie null" in issue["message"]


def test_stage_rejects_missing_evidence_ids(active_builder_context):
    result = _stage(evidence_record_ids=[])

    assert {issue["reason"] for issue in result.data["validation_issues"]} == {"too_short"}


@pytest.mark.parametrize("mention", ["PMID:12345678", "PMID12345678", "WB:..."])
def test_stage_preserves_reference_wording_without_placeholder_blacklist(active_builder_context, mention):
    workspace, _events = active_builder_context
    result = _stage(reference={"mention": mention})
    assert result.status == "ok"
    assert workspace.candidates["gex-candidate-1"].staged_fields["single_reference"]["mention"] == mention


def test_patch_rejects_free_form_field_and_requires_wording_for_controlled_patch(
    active_builder_context,
):
    _stage_valid_observation()

    result = _patch(
        [
            {"field_path": "free_form.path", "string_value": "nope"},
            {"field_path": "relation.name"},
        ]
    )

    reasons = {issue["reason"] for issue in result.data["validation_issues"]}
    assert "literal_error" in reasons
    assert "value_error" in reasons


def test_patch_takes_no_resolved_value_for_a_controlled_field(active_builder_context):
    _stage_valid_observation()

    result = _patch(
        [{"field_path": "relation.name", "mention": "is_expressed_in", "string_value": "is_expressed_in"}]
    )

    assert result.status == "error"
    assert "pass string_value null" in str(result.data["validation_issues"])


def test_patch_updates_reference_and_controlled_field_as_paper_wording(active_builder_context):
    workspace, _events = active_builder_context
    _stage_materializable_observation()

    result = _patch(
        [
            {"field_path": "reference", "string_value": "PMID 39550472"},
            {
                "field_path": "expression_pattern.where_expressed.anatomical_structure",
                "mention": "cilium base",
                "proposed_curie": "WBbt:0005733",
            },
        ]
    )

    assert result.status == "ok"
    candidate = workspace.candidates["gex-candidate-1"]
    reference = candidate.staged_fields["single_reference"]
    assert reference["mention"] == "PMID 39550472"
    assert reference["pmid"] == "PMID:39550472"
    assert reference["reference_id"] is None
    assert reference["resolution_state"] == "unresolved"
    anatomy = candidate.staged_fields["expression_pattern"]["where_expressed"]["anatomical_structure"]
    assert (anatomy["mention"], anatomy["proposed_curie"], anatomy["curie"]) == (
        "cilium base",
        "WBbt:0005733",
        None,
    )
    assert anatomy["lookup_outcome"] == "not_validated"


def test_patch_restages_a_controlled_field_unresolved_with_its_wording(active_builder_context):
    workspace, _events = active_builder_context
    _stage_materializable_observation()

    result = _patch(
        [{"field_path": "expression_pattern.where_expressed.anatomical_structure", "mention": _RESIDUAL_BODY}]
    )

    assert result.status == "ok"
    anatomy = workspace.candidates["gex-candidate-1"].staged_fields["expression_pattern"][
        "where_expressed"
    ]["anatomical_structure"]
    assert anatomy == {"curie": None, "name": None, "mention": _RESIDUAL_BODY, **_NOT_VALIDATED}


def test_finalize_returns_compact_builder_summary(active_builder_context):
    workspace, events = active_builder_context
    _stage_materializable_observation()

    result = _finalize(["gex-candidate-1"])

    assert result.status == "ok"
    assert workspace.finalization is not None
    finalization = result.data["builder_finalization"]
    assert finalization["status"] == "finalized"
    assert finalization["candidate_ids"] == ["gex-candidate-1"]
    # ALL-1278: the model-facing receipt carries counts; the full id lists stay
    # on the workspace finalization.
    assert finalization["source_candidate_count"] == 1
    assert finalization["evidence_record_count"] == 1
    assert "source_candidate_ids" not in finalization
    assert "evidence_record_ids" not in finalization
    assert workspace.finalization.source_candidate_ids == ("gex-candidate-1",)
    assert workspace.finalization.evidence_record_ids == ("evidence-67598e5688f123c8",)
    assert "GeneExpressionEnvelope" not in result.data
    payload = workspace.finalization.payload
    assert payload["curatable_objects"][0]["object_type"] == "GeneExpressionAnnotation"
    annotation = payload["curatable_objects"][0]
    assert annotation["evidence_record_ids"] == ["evidence-67598e5688f123c8"]
    assert payload["metadata"]["evidence_records"][0]["evidence_record_id"] == (
        "evidence-67598e5688f123c8"
    )
    assert "helper_selections" not in payload["metadata"]["provenance"]
    assert annotation["payload"]["relation"]["mention"] == "is_expressed_in"
    assert annotation["payload"]["relation"]["lookup_outcome"] == "not_validated"
    assert annotation["payload"]["data_provider"]["mention"] == "WB"
    assert annotation["payload"]["data_provider"]["abbreviation"] is None
    assert annotation["payload"]["date_created"] == workspace.created_at
    assert annotation["payload"]["expression_experiment"]["unique_id"].startswith(
        "gene-expression-experiment-"
    )
    assert any(event["event_type"] == "gene_expression_builder.finalize_completed" for event in events)
    completed_event = next(
        event
        for event in events
        if event["event_type"] == "gene_expression_materializer.completed"
    )
    assert completed_event["output_summary"]["curatable_objects"] == payload["curatable_objects"]
    assert completed_event["output_summary"]["materialized_envelope"] == payload


def test_finalize_preserves_multi_observation_source_candidate_identity(active_builder_context):
    workspace, _events = active_builder_context
    _stage_materializable_observation()
    first = workspace.get_candidate("gex-candidate-1")
    second_payload = dict(first.staged_fields)
    second_payload["pending_ref_id"] = "gene-expression-annotation-pef-2"
    workspace.upsert_candidate(
        candidate_id="gex-candidate-2",
        staged_fields=second_payload,
        pending_ref_ids=["gene-expression-annotation-pef-2"],
        evidence_record_ids=first.evidence_record_ids,
        status=builder.CANDIDATE_STATUS_VALID,
    )

    result = _finalize(["gex-candidate-1", "gex-candidate-2"])

    assert result.status == "ok"
    finalization = workspace.finalization
    assert finalization is not None
    assert finalization.candidate_ids == ("gene-expression-envelope-818f1fdf2501",)
    assert finalization.source_candidate_ids == ("gex-candidate-1", "gex-candidate-2")
    assert finalization.summary()["source_candidate_ids"] == [
        "gex-candidate-1",
        "gex-candidate-2",
    ]
    assert finalization.payload["metadata"]["provenance"]["source_candidate_ids"] == [
        "gex-candidate-1",
        "gex-candidate-2",
    ]
    assert len(finalization.payload["curatable_objects"]) == 2


def test_duplicate_finalize_conflicts_when_source_candidates_change(active_builder_context):
    workspace, _events = active_builder_context
    _stage_materializable_observation()
    first_candidate = workspace.get_candidate("gex-candidate-1")
    second_payload = dict(first_candidate.staged_fields)
    second_payload["pending_ref_id"] = "gene-expression-annotation-pef-2"
    workspace.upsert_candidate(
        candidate_id="gex-candidate-2",
        staged_fields=second_payload,
        pending_ref_ids=["gene-expression-annotation-pef-2"],
        evidence_record_ids=first_candidate.evidence_record_ids,
        status=builder.CANDIDATE_STATUS_VALID,
    )

    first = _finalize(["gex-candidate-1"])
    duplicate = _finalize(["gex-candidate-1"])
    conflict = _finalize(["gex-candidate-2"])

    assert first.status == "ok"
    assert duplicate.status == "ok"
    assert conflict.status == "error"
    assert conflict.failure_classification == "validation_failed"
    assert conflict.data["validation_issues"][0]["reason"] == "finalization_conflict"
    assert conflict.data["validation_issues"][0]["existing_candidate_ids"] == [
        "gex-candidate-1"
    ]
    assert conflict.data["validation_issues"][0]["requested_candidate_ids"] == [
        "gex-candidate-2"
    ]


def test_finalize_rejects_duplicate_candidate_ids_before_materialization(active_builder_context):
    workspace, _events = active_builder_context
    _stage_materializable_observation()

    result = _finalize(["gex-candidate-1", "gex-candidate-1"])

    assert result.status == "error"
    assert workspace.finalization is None
    assert result.data["validation_issues"] == [
        {
            "field_path": "candidate_ids",
            "reason": "duplicate_candidate_id",
            "message": "candidate_ids must not contain duplicate candidate IDs.",
            "duplicate_candidate_ids": ["gex-candidate-1"],
        }
    ]


def test_finalize_rejects_missing_evidence_records(active_builder_context):
    workspace, _events = active_builder_context
    _stage_materializable_observation()
    _restage(
        workspace,
        workspace.get_candidate("gex-candidate-1").staged_fields,
        evidence_record_ids=["{}"],
    )

    result = _finalize(["gex-candidate-1"])

    assert result.status == "error"
    reasons = {issue["reason"] for issue in result.data["validation_issues"]}
    assert "unknown_evidence_record_id" in reasons


def test_finalize_rejects_a_value_staged_as_validated(active_builder_context):
    """No path lets extraction supply an identity: a resolved value never finalizes."""

    workspace, _events = active_builder_context
    _stage_materializable_observation()
    staged_fields = dict(workspace.get_candidate("gex-candidate-1").staged_fields)
    staged_fields["relation"] = {
        "name": "is_expressed_in",
        "vocabulary": "Expression Relation",
        "id": 1,
        "mention": "is_expressed_in",
        "resolution_state": "resolved",
        "lookup_outcome": "matched",
        "validator_explanation": None,
    }
    _restage(workspace, staged_fields)

    result = _finalize(["gex-candidate-1"])

    assert result.status == "error"
    assert "relation must be staged not yet validated" in str(result.data["validation_issues"])


def test_finalize_rejects_relation_without_contract_state(active_builder_context):
    workspace, _events = active_builder_context
    _stage_materializable_observation()
    staged_fields = dict(workspace.get_candidate("gex-candidate-1").staged_fields)
    staged_fields["relation"] = {"name": "is_expressed_in"}
    _restage(workspace, staged_fields)

    result = _finalize(["gex-candidate-1"])

    assert result.status == "error"
    assert "relation: resolution_state must be one of" in str(
        result.data["validation_issues"]
    )


def test_finalize_preserves_example_looking_pmid(active_builder_context):
    workspace, events = active_builder_context
    _stage_materializable_observation()
    staged_fields = dict(workspace.get_candidate("gex-candidate-1").staged_fields)
    staged_fields["single_reference"] = {
        **staged_fields["single_reference"],
        "mention": "PMID:12345678",
    }
    _restage(workspace, staged_fields)

    result = _finalize(["gex-candidate-1"])

    assert result.status == "ok"
    assert not any(
        event["event_type"] == "gene_expression_materializer.placeholder_reference_rejected"
        for event in events
    )


def test_stage_schema_requires_rationale_with_shared_description():
    from agr_ai_curation_alliance.tools.builder_rationale import RATIONALE_ARG_DESCRIPTION

    stage_schema = agr_curation.stage_gene_expression_observation.params_json_schema
    assert "rationale" in stage_schema["required"]
    assert stage_schema["properties"]["rationale"]["type"] == "string"
    assert stage_schema["properties"]["rationale"]["description"] == RATIONALE_ARG_DESCRIPTION

    patch_schema = agr_curation.patch_gene_expression_observation.params_json_schema
    update_schema = _defs_schema(patch_schema, "GeneExpressionPatchUpdateInput")
    assert "rationale" in update_schema["properties"]["field_path"]["enum"]
    assert "A `rationale` update must be non-empty; it cannot be" in patch_schema["properties"]["updates"]["description"]


@pytest.mark.parametrize(
    ("rationale", "message"),
    [("   ", "rationale must be non-empty"), ("", "rationale must be non-empty")],
)
def test_stage_rejects_blank_rationale(active_builder_context, rationale, message):
    result = _stage(rationale=rationale)

    assert result.status == "error"
    issues = result.data["validation_issues"]
    assert [issue["field_path"] for issue in issues] == ["rationale"]
    assert message in issues[0]["message"]


def test_stage_stores_stripped_rationale(active_builder_context):
    workspace, _events = active_builder_context
    _stage_valid_observation()

    assert workspace.candidates["gex-candidate-1"].staged_fields["rationale"] == (
        "Anti-GFP staining localizes the reporter to the cilium, not the cell body."
    )


def _patch_rationale(value: Any):
    return _patch([{"field_path": "rationale", "string_value": value}])


def test_patch_rewrites_rationale(active_builder_context):
    workspace, _events = active_builder_context
    _stage_valid_observation()

    result = _patch_rationale("  Reporter signal is ciliary in every imaged neuron.  ")

    assert result.status == "ok"
    assert workspace.candidates["gex-candidate-1"].staged_fields["rationale"] == (
        "Reporter signal is ciliary in every imaged neuron."
    )


@pytest.mark.parametrize("value", [None, "", "   "])
def test_patch_cannot_clear_rationale(active_builder_context, value):
    workspace, _events = active_builder_context
    _stage_valid_observation()

    result = _patch_rationale(value)

    assert result.status == "error"
    assert [issue["reason"] for issue in result.data["validation_issues"]] == ["invalid_rationale"]
    assert workspace.candidates["gex-candidate-1"].staged_fields["rationale"] == (
        "Anti-GFP staining localizes the reporter to the cilium, not the cell body."
    )


def test_finalize_carries_rationale_into_the_annotation_payload(active_builder_context):
    workspace, _events = active_builder_context
    _stage_materializable_observation()

    result = _finalize(["gex-candidate-1"])

    assert result.status == "ok"
    annotation = workspace.finalization.payload["curatable_objects"][0]
    assert annotation["payload"]["rationale"] == (
        "Anti-GFP staining localizes the reporter to the cilium, not the cell body."
    )


def test_finalize_rejects_new_candidate_without_rationale(active_builder_context):
    workspace, _events = active_builder_context
    _stage_materializable_observation()
    staged_fields = dict(workspace.get_candidate("gex-candidate-1").staged_fields)
    staged_fields.pop("rationale")
    _restage(workspace, staged_fields)

    result = _finalize(["gex-candidate-1"])

    assert result.status == "error"
    assert {issue["reason"] for issue in result.data["validation_issues"]} == {
        "missing_rationale"
    }
    assert result.data["validation_issues"][0]["message"].endswith(
        "patch the candidate with a rationale saying why you selected it."
    )


# ---------------------------------------------------------------------------------------
# ALL-1283: every staged value keeps the paper's wording; validators supply the identity.
# ---------------------------------------------------------------------------------------

_RESIDUAL_BODY = "structures associated with the residual body"


def test_stage_keeps_wording_no_term_may_match_unresolved(active_builder_context):
    """Daniela's case: an anatomy phrase no term may match is staged, never rejected or dropped."""

    workspace, _events = active_builder_context

    result = _stage_materializable_observation(
        anatomy=_controlled_field(
            "expression_pattern.where_expressed.anatomical_structure", _RESIDUAL_BODY
        ),
    )

    assert result.status == "ok"
    staged = workspace.candidates["gex-candidate-1"].staged_fields
    assert staged["expression_pattern"]["where_expressed"]["anatomical_structure"] == {
        "curie": None,
        "name": None,
        "mention": _RESIDUAL_BODY,
        **_NOT_VALIDATED,
    }
    finalized = _finalize(["gex-candidate-1"])
    assert finalized.status == "ok"
    payload = workspace.finalization.payload["curatable_objects"][0]["payload"]
    anatomy = payload["expression_pattern"]["where_expressed"]["anatomical_structure"]
    assert anatomy["mention"] == _RESIDUAL_BODY
    assert anatomy["resolution_state"] == "unresolved"


def test_stage_writes_subject_and_reference_as_paper_wording_only(active_builder_context):
    workspace, _events = active_builder_context

    _stage_valid_observation()

    staged = workspace.candidates["gex-candidate-1"].staged_fields
    assert staged["expression_annotation_subject"] == {
        "primary_external_id": None,
        "gene_symbol": None,
        "mention": "pef-1",
        **_NOT_VALIDATED,
    }
    reference = staged["single_reference"]
    assert (reference["mention"], reference["pmid"]) == ("PMID:39550471", "PMID:39550471")
    assert (reference["reference_id"], reference["curie"], reference["title"]) == (None, None, None)
    assert reference["resolution_state"] == "unresolved"


@pytest.mark.parametrize(
    ("mention", "lookup_inputs"),
    [
        ("PMID 39550471", {"pmid": "PMID:39550471"}),
        ("doi:10.1242/dev.201234", {"doi": "10.1242/dev.201234"}),
        ("WB:WBPaper00065432", {}),
    ],
)
def test_reference_mention_becomes_lookup_input_never_identity(mention, lookup_inputs):
    reference = agr_curation._gene_expression_reference_value(mention)

    assert reference["mention"] == mention
    assert {key: reference[key] for key in ("pmid", "doi") if key in reference} == lookup_inputs
    assert (reference["reference_id"], reference["curie"], reference["title"]) == (None, None, None)


def test_stage_records_the_data_provider_as_named_without_a_lookup(active_builder_context):
    """The data provider is paper/species context; its validator confirms it."""

    workspace, _events = active_builder_context

    for pending_ref_id, provider in (
        ("gene-expression-annotation-pef-1", "wb"),
        ("gene-expression-annotation-pef-2", "C. elegans"),
    ):
        result = _stage(pending_ref_id=pending_ref_id, data_provider=provider)
        assert result.status == "ok"

    for candidate_id, provider in (("gex-candidate-1", "wb"), ("gex-candidate-2", "C. elegans")):
        assert workspace.candidates[candidate_id].staged_fields["data_provider"] == {
            "abbreviation": None,
            "mention": provider,
            **_NOT_VALIDATED,
        }


def test_stage_keeps_every_slim_term_as_its_own_value(active_builder_context):
    """Stage slims are Stage Uberon Slim Terms vocabulary terms, each its own value."""

    workspace, _events = active_builder_context

    result = _stage_materializable_observation(
        _controlled_field(
            "expression_pattern.when_expressed.stage_uberon_slim_terms", "post embryonic, pre-adult"
        ),
        _controlled_field("expression_pattern.when_expressed.stage_uberon_slim_terms", "late larval"),
    )

    assert result.status == "ok"
    slims = workspace.candidates["gex-candidate-1"].staged_fields["expression_pattern"][
        "when_expressed"
    ]["stage_uberon_slim_terms"]
    assert [
        (term["mention"], term["name"], term["vocabulary"], term["id"], term["lookup_outcome"])
        for term in slims
    ] == [
        ("post embryonic, pre-adult", None, None, None, "not_validated"),
        ("late larval", None, None, None, "not_validated"),
    ]


def test_stage_rejects_a_single_valued_field_staged_twice(active_builder_context):
    result = _stage_materializable_observation(
        _controlled_field("expression_pattern.where_expressed.anatomical_structure", "hypodermis"),
    )

    assert result.status == "error"
    assert [issue["reason"] for issue in result.data["validation_issues"]] == [
        "duplicate_controlled_field"
    ]


def test_stage_requires_paper_wording_for_every_controlled_field(active_builder_context):
    result = _stage(controlled_fields=[_relation_field("  ")])

    assert result.status == "error"
    assert result.data["validation_issues"][0]["field_path"].endswith("mention")






# ---------------------------------------------------------------------------------------
# Shared builder list/search helpers (_builder_candidate_list / _search_builder_candidates).
# These back every domain's list_staged_*/find_staged_* tools, so they are exercised once here
# against a plain workspace built directly through upsert_candidate.
# ---------------------------------------------------------------------------------------


def _seed_search_workspace() -> builder.ExtractionBuilderWorkspace:
    workspace = _workspace()
    workspace.upsert_candidate(
        candidate_id="cand-alpha",
        staged_fields={"where_expressed_statement": "GFP detected in the cilium"},
        pending_ref_ids=["pending-alpha"],
        evidence_record_ids=["evidence-alpha"],
    )
    workspace.upsert_candidate(
        candidate_id="cand-beta",
        staged_fields={"where_expressed_statement": "mCherry in the gut"},
        pending_ref_ids=["pending-beta"],
        evidence_record_ids=["evidence-beta", "evidence-shared"],
    )
    third = workspace.upsert_candidate(
        candidate_id="cand-gamma",
        staged_fields={"where_expressed_statement": "GFP in the pharynx"},
        pending_ref_ids=["pending-gamma"],
        evidence_record_ids=["evidence-shared"],
    )
    third.validation_errors = [{"field_path": "relation.name", "reason": "unresolved"}]
    return workspace


def test_builder_candidate_list_pages_with_offset_and_next_offset():
    workspace = _seed_search_workspace()

    first = agr_curation._builder_candidate_list(workspace, limit=2, offset=0)
    assert first["returned_candidate_count"] == 2
    assert first["total_listed_candidate_count"] == 3
    assert first["offset"] == 0
    assert first["next_offset"] == 2
    assert first["truncated"] is True
    assert [c["candidate_id"] for c in first["candidates"]] == ["cand-alpha", "cand-beta"]

    second = agr_curation._builder_candidate_list(workspace, limit=2, offset=2, workspace_revision=first["workspace_revision"])
    assert second["returned_candidate_count"] == 1
    assert second["offset"] == 2
    assert second["next_offset"] is None
    assert second["truncated"] is False
    assert [c["candidate_id"] for c in second["candidates"]] == ["cand-gamma"]


def test_builder_candidate_list_returns_index_and_exact_read_reference():
    workspace = _seed_search_workspace()

    result = agr_curation._builder_candidate_list(workspace, limit=10, offset=0)

    first_candidate = result["candidates"][0]
    assert "staged_fields" not in first_candidate
    assert first_candidate["staged_field_count"] == 1
    assert first_candidate["detail_read"]["detail_path"] == "candidate"


def test_search_builder_candidates_filters_by_field_value_contains():
    workspace = _seed_search_workspace()

    result = agr_curation._search_builder_candidates(
        workspace, field_value_contains="gfp"
    )

    assert result["matched_candidate_count"] == 2
    assert {c["candidate_id"] for c in result["candidates"]} == {"cand-alpha", "cand-gamma"}
    assert "staged_fields" not in result["candidates"][0]
    assert result["candidates"][0]["staged_field_count"] == 1


def test_search_builder_candidates_filters_by_pending_ref_and_evidence_and_candidate_id():
    workspace = _seed_search_workspace()

    by_pending = agr_curation._search_builder_candidates(
        workspace, pending_ref_id="pending-beta"
    )
    assert [c["candidate_id"] for c in by_pending["candidates"]] == ["cand-beta"]

    by_evidence = agr_curation._search_builder_candidates(
        workspace, evidence_record_id="evidence-shared"
    )
    assert {c["candidate_id"] for c in by_evidence["candidates"]} == {
        "cand-beta",
        "cand-gamma",
    }

    by_candidate_id = agr_curation._search_builder_candidates(
        workspace, candidate_id="cand-alpha"
    )
    assert [c["candidate_id"] for c in by_candidate_id["candidates"]] == ["cand-alpha"]


def test_search_builder_candidates_filters_by_has_validation_errors():
    workspace = _seed_search_workspace()

    with_errors = agr_curation._search_builder_candidates(
        workspace, has_validation_errors=True
    )
    assert [c["candidate_id"] for c in with_errors["candidates"]] == ["cand-gamma"]

    without_errors = agr_curation._search_builder_candidates(
        workspace, has_validation_errors=False
    )
    assert {c["candidate_id"] for c in without_errors["candidates"]} == {
        "cand-alpha",
        "cand-beta",
    }


def test_search_builder_candidates_combines_filters_with_and_semantics():
    workspace = _seed_search_workspace()

    result = agr_curation._search_builder_candidates(
        workspace,
        field_value_contains="gfp",
        has_validation_errors=True,
    )

    assert [c["candidate_id"] for c in result["candidates"]] == ["cand-gamma"]


def test_search_builder_candidates_respects_include_discarded():
    workspace = _seed_search_workspace()
    workspace.discard_candidate("cand-alpha", reason="duplicate")

    default_search = agr_curation._search_builder_candidates(
        workspace, field_value_contains="gfp"
    )
    assert [c["candidate_id"] for c in default_search["candidates"]] == ["cand-gamma"]

    with_discarded = agr_curation._search_builder_candidates(
        workspace, field_value_contains="gfp", include_discarded=True
    )
    assert {c["candidate_id"] for c in with_discarded["candidates"]} == {
        "cand-alpha",
        "cand-gamma",
    }


def test_search_builder_candidates_pages_matches():
    workspace = _seed_search_workspace()

    first = agr_curation._search_builder_candidates(workspace, limit=2, offset=0)
    assert first["matched_candidate_count"] == 3
    assert first["returned_candidate_count"] == 2
    assert first["offset"] == 0
    assert first["next_offset"] == 2
    assert first["truncated"] is True

    second = agr_curation._search_builder_candidates(workspace, limit=2, offset=2, workspace_revision=first["workspace_revision"])
    assert second["matched_candidate_count"] == 3
    assert second["returned_candidate_count"] == 1
    assert second["next_offset"] is None
    assert second["truncated"] is False


@pytest.mark.parametrize("negated", [True, False])
@pytest.mark.parametrize("site", ["body wall muscle basement membrane", "intestinal basement membrane"])
@pytest.mark.asyncio
async def test_negated_observation_survives_stage_patch_and_materialization(active_builder_context, negated, site):
    workspace, _ = active_builder_context
    evidence = evidence_workspace.find_active_evidence_record("evidence-67598e5688f123c8", document_id="doc-1")
    statement = f"Endogenous AGR-1 is {'not detectable' if negated else 'detected'} in the {site}."
    evidence["verified_quote"] = statement
    evidence.pop("pending_ref_id")
    evidence["envelope_target"] = {"field_path": "where_expressed_statement"}
    evidence["envelope_targets"] = [{"field_path": "where_expressed_statement"}]
    attach = evidence_workspace.create_attach_evidence_to_object_tool("doc-1", "user-1")
    await _tool_fn(attach, "attach_evidence_to_object")(evidence["evidence_record_id"], pending_ref_id="gene-expression-annotation-pef-1", field_path="where_expressed_statement")
    result = _stage(
        subject={"mention": "agr-1", "proposed_primary_external_id": None},
        where_expressed_statement=statement,
        negated=negated,
        controlled_fields=[
            _relation_field(),
            _controlled_field("expression_experiment.expression_assay_used", "confocal microscopy"),
            _controlled_field("expression_pattern.when_expressed.developmental_stage_start", "L4 larvae"),
            _controlled_field("expression_pattern.where_expressed.anatomical_structure", site),
        ],
    )
    assert result.status == "ok"
    candidate = workspace.get_candidate("gex-candidate-1")
    assert candidate.staged_fields["negated"] is negated
    assert _patch([{"field_path": "negated", "bool_value": not negated}]).status == "ok"
    assert workspace.get_candidate("gex-candidate-1").staged_fields["negated"] is not negated
    assert _patch([{"field_path": "negated", "bool_value": negated}]).status == "ok"
    assert _finalize(["gex-candidate-1"]).status == "ok"
    annotation = workspace.finalization.payload["curatable_objects"][0]
    assert annotation["payload"]["negated"] is negated
    assert annotation["payload"]["where_expressed_statement"] == statement
    assert annotation["evidence_record_ids"] == [evidence["evidence_record_id"]]
    assert workspace.finalization.payload["metadata"]["evidence_records"][0]["verified_quote"] == statement

    # Deterministic validator results make the materialized object export-ready.
    # Keep its actual polarity, statement and evidence; no live database/model calls.
    exported_annotation = deepcopy(annotation)
    payload = exported_annotation["payload"]
    resolved = {
        "data_provider": {"abbreviation": "WB"},
        "expression_annotation_subject": {"primary_external_id": "WB:WBGene00018304", "gene_symbol": "agr-1"},
        "relation": {"name": "is_expressed_in"},
        "single_reference": {"reference_id": 39550471},
        "expression_experiment.single_reference": {"reference_id": 39550471},
        "expression_experiment.entity_assayed": {"primary_external_id": "WB:WBGene00018304", "gene_symbol": "agr-1"},
        "expression_experiment.expression_assay_used": {"curie": "MMO:0000685", "name": "confocal microscopy"},
        "expression_pattern.when_expressed.developmental_stage_start": {"curie": "WBls:0000038", "name": "L4 larva Ce"},
        "expression_pattern.where_expressed.anatomical_structure": {
            "curie": "WBbt:0006804" if site.startswith("body") else "WBbt:0005772", "name": site,
        },
    }
    for path, identity in resolved.items():
        value = payload
        for part in path.split("."):
            value = value[part]
        value.update(identity, resolution_state="resolved", lookup_outcome="matched", validator_explanation=None)
    payload["when_expressed_stage_name"] = "L4 larva Ce"
    candidate = {
        **exported_annotation,
        "candidate_id": "gex-candidate-1",
        "object": exported_annotation,
        "object_id": exported_annotation["pending_ref_id"],
        "projection_ref": {"envelope_id": "negated-envelope", "object_id": exported_annotation["pending_ref_id"], "envelope_revision": 1},
        "envelope_id": "negated-envelope", "envelope_revision": 1,
        "domain_pack_id": agr_curation.GENE_EXPRESSION_DOMAIN_PACK_ID,
    }
    result = GeneExpressionExportAdapter().build_submission_payload(
        mode=SubmissionMode.EXPORT,
        target_key=GENE_EXPRESSION_TARGET_KEY,
        payload_context={
            "session_id": "negated-regression", "candidate_ids": ["gex-candidate-1"],
            "candidate_count": 1, "candidates": [], "domain_envelope_candidates": [candidate],
            "domain_envelopes": [], "readiness_blockers": [], "warnings": [],
        },
    )
    exported = result.payload_json["gene_expression_annotations"][0]
    assert exported["target_rows"]["geneexpressionannotation"]["columns"]["negated"] is negated
    assert exported["evidence"]["evidence_record_ids"] == [evidence["evidence_record_id"]]
    detach = evidence_workspace.create_detach_evidence_from_object_tool("doc-1", "user-1")
    await _tool_fn(detach, "detach_evidence_from_object")(evidence["evidence_record_id"], pending_ref_id="gene-expression-annotation-pef-1")
    assert evidence["envelope_targets"] == [{"field_path": "where_expressed_statement"}]
    assert "object_ref" not in evidence


@pytest.mark.parametrize("value", [None, "true", "false", 0, 1])
def test_stage_rejects_non_boolean_negated(active_builder_context, value):
    workspace, _ = active_builder_context
    assert _stage(negated=value).status != "ok"
    assert not workspace.candidates


@pytest.mark.parametrize("value", [None, "true", "false", 0, 1])
def test_patch_rejects_non_boolean_negated_without_mutation(active_builder_context, value):
    workspace, _ = active_builder_context
    assert _stage(negated=True).status == "ok"
    assert _patch([{"field_path": "negated", "bool_value": value}]).status != "ok"
    assert workspace.get_candidate("gex-candidate-1").staged_fields["negated"] is True


def test_negated_tool_schema_exposes_required_boolean_and_typed_patch():
    stage = agr_curation.stage_gene_expression_observation.params_json_schema
    assert stage["properties"]["negated"]["type"] == "boolean"
    assert "negated" in stage["required"]
    patch = _defs_schema(agr_curation.patch_gene_expression_observation.params_json_schema, "GeneExpressionPatchUpdateInput")
    assert "negated" in patch["properties"]["field_path"]["enum"]
    assert {x["type"] for x in patch["properties"]["bool_value"]["anyOf"]} == {"boolean", "null"}


@pytest.mark.parametrize("update", [
    {"field_path": "negated", "bool_value": True, "string_value": "false"},
    {"field_path": "rationale", "string_value": "Supported by the paper.", "bool_value": True},
])
def test_patch_rejects_boolean_in_wrong_value_slot(active_builder_context, update):
    workspace, _ = active_builder_context
    _stage(negated=False)
    assert _patch([update]).status != "ok"
    assert workspace.get_candidate("gex-candidate-1").staged_fields["negated"] is False


@pytest.mark.parametrize("mention", [
    "Folliculin regulates embryonic brain development",
    "PMID:39550471",
    "doi:10.1242/dev.201234",
])
def test_stage_and_patch_preserve_reference_wording(active_builder_context, mention):
    workspace, _ = active_builder_context
    assert _stage(reference={"mention": mention}).status == "ok"
    reference = workspace.candidates["gex-candidate-1"].staged_fields["single_reference"]
    assert reference == agr_curation._gene_expression_reference_value(mention)
    assert reference["reference_id"] is None
    title = "A second paper title without an identifier"
    assert _patch([{"field_path": "reference", "string_value": title}]).status == "ok"
    reference = workspace.candidates["gex-candidate-1"].staged_fields["single_reference"]
    assert reference["mention"] == title
    assert reference.get("pmid") is None and reference.get("doi") is None
    assert reference["reference_id"] is None


def test_reference_wording_cannot_be_empty_on_stage_or_patch(active_builder_context):
    workspace, _ = active_builder_context
    assert _stage(reference={"mention": "   "}).status != "ok"
    assert not workspace.candidates
    assert _stage().status == "ok"
    before = deepcopy(workspace.candidates["gex-candidate-1"].staged_fields)
    assert _patch([{"field_path": "reference", "string_value": "   "}]).status != "ok"
    assert workspace.candidates["gex-candidate-1"].staged_fields == before


def test_staged_title_reaches_reference_validator_request(active_builder_context):
    from agr_ai_curation_alliance.domain_packs.gene_expression.conversion import gene_expression_extraction_output_to_pending_envelope
    from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
    from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry, ValidationBindingState
    from src.lib.domain_packs.input_selectors import build_domain_validation_request

    workspace, _ = active_builder_context
    _stage_materializable_observation()
    title = "Folliculin regulates embryonic brain development"
    assert _patch([{"field_path": "reference", "string_value": title}]).status == "ok"
    assert _finalize(["gex-candidate-1"]).status == "ok"
    envelope = gene_expression_extraction_output_to_pending_envelope(
        workspace.finalization.payload, envelope_id="title-regression", document_id="doc-1")
    pack = resolve_curation_domain_pack_by_id(envelope.domain_pack_id)
    assert pack is not None
    registry = DomainPackValidationRegistry.from_domain_pack(pack)
    matches = [match for match in registry.match_bindings(envelope, states=[ValidationBindingState.ACTIVE])
               if match.binding.binding_id == "source_reference_validation"]
    assert matches
    for match in matches:
        result = build_domain_validation_request(match)
        assert result.request is not None
        assert result.request.selected_inputs["reference_mention"] == title
        assert not result.request.selected_inputs.get("reference_id")


def test_patch_gene_expression_observation_schema_advertises_builder_patch_max_updates():
    from agr_ai_curation_alliance.tools.agr_curation import (
        get_builder_patch_max_updates,
        patch_gene_expression_observation,
    )

    updates_schema = patch_gene_expression_observation.params_json_schema["properties"][
        "updates"
    ]
    assert updates_schema["minItems"] == 1
    assert updates_schema["maxItems"] == get_builder_patch_max_updates()
