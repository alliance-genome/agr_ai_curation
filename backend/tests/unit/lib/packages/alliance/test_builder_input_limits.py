"""Contract tests for Alliance builder input limits and published patch schemas."""

from __future__ import annotations

import importlib
import json

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from agr_ai_curation_alliance.tools.agr_curation import (
    ConditionRelationInput as ExpressionConditionRelationInput,
    ExperimentalConditionInput as ExpressionConditionInput,
    GeneExpressionControlledFieldInput,
    GeneExpressionPatchInput,
    GeneExpressionPatchUpdateInput,
    GeneExpressionReferenceInput,
    GeneExpressionStageInput,
    GeneExpressionSubjectInput,
    get_builder_patch_max_updates,
)
from agr_ai_curation_alliance.tools.allele_builder_tools import (
    AllelePatchInput,
    AllelePatchUpdateInput,
    AlleleStageInput,
    patch_allele_observation,
)
from agr_ai_curation_alliance.tools.disease_builder_tools import (
    ConditionRelationInput as DiseaseConditionRelationInput,
    DiseasePatchInput,
    DiseasePatchUpdateInput,
    DiseaseStageInput,
    EvidenceCodeInput,
    ExperimentalConditionInput as DiseaseConditionInput,
    WithGeneInput,
    patch_disease_observation,
)
from agr_ai_curation_alliance.tools.gene_builder_tools import (
    GenePatchInput,
    GenePatchUpdateInput,
    GeneStageInput,
    patch_gene_mention_evidence,
)
from agr_ai_curation_alliance.tools.generic_builder_tools import (
    GenericPatchInput,
    GenericPatchUpdateInput,
    patch_generic_object,
)
from agr_ai_curation_alliance.tools.go_builder_tools import (
    GOPatchInput,
    GOPatchUpdateInput,
    patch_go_recommendation,
)
from agr_ai_curation_alliance.tools.phenotype_builder_tools import (
    ConditionRelationInput as PhenotypeConditionRelationInput,
    ExperimentalConditionInput as PhenotypeConditionInput,
    PhenotypePatchInput,
    PhenotypePatchUpdateInput,
    PhenotypeStageInput,
    patch_phenotype_observation,
)
from src.lib.openai_agents.config import (
    get_builder_patch_max_updates as get_backend_builder_patch_max_updates,
)


def _many_ids(prefix: str, count: int = 25) -> list[str]:
    return [f"{prefix}-{idx:02d}" for idx in range(1, count + 1)]


def _expression_condition(idx: int) -> ExpressionConditionInput:
    return ExpressionConditionInput(
        condition_class_mention="temperature",
        condition_class_curie=None,
        condition_id_mention=f"temperature {idx}C",
        condition_id_curie=None,
        condition_chemical_mention=None,
        condition_chemical_curie=None,
        condition_taxon_mention=None,
        condition_taxon_curie=None,
        condition_free_text=f"{idx} C",
        condition_summary=f"temp {idx}C",
    )


def _phenotype_condition(idx: int) -> PhenotypeConditionInput:
    return PhenotypeConditionInput(
        condition_class_mention="temperature",
        condition_id_mention=f"temperature {idx}C",
        condition_summary=f"temp {idx}C",
    )


def _disease_condition(idx: int) -> DiseaseConditionInput:
    return DiseaseConditionInput(
        condition_class_mention="temperature",
        condition_id_mention=f"temperature {idx}C",
        condition_summary=f"temp {idx}C",
    )


def test_gene_expression_builder_accepts_over_20_per_record_entries():
    evidence_ids = _many_ids("ev", 25)
    conditions = [_expression_condition(i) for i in range(25)]
    condition_relations = [
        ExpressionConditionRelationInput(
            condition_relation_type="has_condition",
            conditions=conditions,
        )
        for _ in range(25)
    ]
    controlled_fields = [
        GeneExpressionControlledFieldInput(
            field_path="expression_experiment.expression_assay_used",
            mention=f"assay wording {i}",
            proposed_curie=None,
        )
        for i in range(25)
    ]

    staged = GeneExpressionStageInput(
        negated=False,
        pending_ref_id="ref-1",
        evidence_record_ids=evidence_ids,
        where_expressed_statement="Expressed in embryonic tissue.",
        rationale="Observed in Figure 1.",
        data_provider="GROUP_A",
        subject=GeneExpressionSubjectInput(
            mention="geneA",
            proposed_primary_external_id=None,
        ),
        reference=GeneExpressionReferenceInput(
            mention="PMID:12345678",
        ),
        controlled_fields=controlled_fields,
        condition_relations=condition_relations,
    )
    assert len(staged.evidence_record_ids) == 25
    assert len(staged.controlled_fields) == 25
    assert staged.condition_relations is not None
    assert len(staged.condition_relations) == 25
    assert len(staged.condition_relations[0].conditions) == 25

    patch_update = GeneExpressionPatchUpdateInput(
        field_path="evidence_record_ids",
        string_value=None,
        bool_value=None,
        mention=None,
        proposed_curie=None,
        evidence_record_ids=evidence_ids,
    )
    assert patch_update.evidence_record_ids == evidence_ids


def test_gene_builder_accepts_over_20_per_record_entries():
    evidence_ids = _many_ids("ev", 25)
    notes = _many_ids("note", 25)

    staged = GeneStageInput(
        pending_ref_id="ref-1",
        mention="geneA",
        evidence_record_ids=evidence_ids,
        identity_resolution_notes=notes,
        confidence="high",
        rationale="Gene symbol explicitly reported.",
    )
    assert len(staged.evidence_record_ids) == 25
    assert len(staged.identity_resolution_notes) == 25

    patch_update = GenePatchUpdateInput(
        field_path="evidence_record_ids",
        evidence_record_ids=evidence_ids,
    )
    assert patch_update.evidence_record_ids == evidence_ids


def test_allele_builder_accepts_over_20_per_record_entries():
    evidence_ids = _many_ids("ev", 25)
    mentions = _many_ids("allele-mention", 25)

    staged = AlleleStageInput(
        pending_ref_id="ref-1",
        mention="geneA[1]",
        evidence_record_ids=evidence_ids,
        source_mentions=mentions,
        rationale="Allele reported in Methods.",
    )
    assert len(staged.evidence_record_ids) == 25
    assert len(staged.source_mentions) == 25

    patch_update = AllelePatchUpdateInput(
        field_path="evidence_record_ids",
        string_list_value=evidence_ids,
    )
    assert patch_update.string_list_value == evidence_ids


def test_phenotype_builder_accepts_over_20_per_record_entries():
    evidence_ids = _many_ids("ev", 25)
    mentions = _many_ids("pheno-mention", 25)
    conditions = [_phenotype_condition(i) for i in range(25)]
    relations = [
        PhenotypeConditionRelationInput(
            condition_relation_type="has_condition",
            conditions=conditions,
        )
        for _ in range(25)
    ]

    staged = PhenotypeStageInput(
        pending_ref_id="ref-1",
        phenotype_annotation_object="geneA[1]",
        rationale="Phenotype observed across 25 replicates.",
        evidence_record_ids=evidence_ids,
        source_mentions=mentions,
        term_mention="abnormal growth",
        term_taxon_id="NCBITaxon:10090",
        data_provider="GROUP_A",
        condition_relations=relations,
    )
    assert len(staged.evidence_record_ids) == 25
    assert len(staged.source_mentions) == 25
    assert len(staged.condition_relations) == 25
    assert len(staged.condition_relations[0].conditions) == 25

    patch_ev = PhenotypePatchUpdateInput(
        field_path="evidence_record_ids",
        string_list_value=evidence_ids,
    )
    patch_cond = PhenotypePatchUpdateInput(
        field_path="condition_relations",
        condition_relations_value=relations,
    )
    assert len(patch_ev.string_list_value or []) == 25
    assert len(patch_cond.condition_relations_value or []) == 25


def test_disease_builder_accepts_over_20_per_record_entries():
    evidence_ids = _many_ids("ev", 25)
    mentions = _many_ids("disease-mention", 25)
    qualifiers = _many_ids("qualifier", 25)
    evidence_codes = [
        EvidenceCodeInput(mention=f"evidence {i}", curie=f"ECO:0000{i:03d}")
        for i in range(25)
    ]
    with_genes = [
        WithGeneInput(mention=f"gene{i}", gene_id=f"GENE:{i}")
        for i in range(25)
    ]
    conditions = [_disease_condition(i) for i in range(25)]
    relations = [
        DiseaseConditionRelationInput(
            condition_relation_type="has_condition",
            conditions=conditions,
        )
        for _ in range(25)
    ]

    staged = DiseaseStageInput(
        pending_ref_id="ref-1",
        mention="inherited cardiomyopathy",
        role="model",
        confidence="high",
        data_provider="GROUP_A",
        rationale="Paper models inherited cardiomyopathy.",
        evidence_record_ids=evidence_ids,
        source_mentions=mentions,
        evidence_code_curies=evidence_codes,
        disease_qualifier_names=qualifiers,
        with_gene_identifiers=with_genes,
        condition_relations=relations,
    )
    assert len(staged.evidence_record_ids) == 25
    assert len(staged.source_mentions) == 25
    assert len(staged.evidence_code_curies) == 25
    assert len(staged.disease_qualifier_names) == 25
    assert len(staged.with_gene_identifiers) == 25
    assert len(staged.condition_relations) == 25
    assert len(staged.condition_relations[0].conditions) == 25

    patch_codes = DiseasePatchUpdateInput(
        field_path="evidence_code_curies",
        evidence_codes_value=evidence_codes,
    )
    patch_with = DiseasePatchUpdateInput(
        field_path="with_gene_identifiers",
        with_genes_value=with_genes,
    )
    patch_rel = DiseasePatchUpdateInput(
        field_path="condition_relations",
        condition_relations_value=relations,
    )
    patch_str = DiseasePatchUpdateInput(
        field_path="disease_qualifier_names",
        string_list_value=qualifiers,
    )
    assert len(patch_codes.evidence_codes_value or []) == 25
    assert len(patch_with.with_genes_value or []) == 25
    assert len(patch_rel.condition_relations_value or []) == 25
    assert len(patch_str.string_list_value or []) == 25


def _patch_builders():
    return [
        (
            "expression",
            lambda count: GeneExpressionPatchInput(
                candidate_id="cand-1",
                pending_ref_id="ref-1",
                updates=[
                    GeneExpressionPatchUpdateInput(
                        field_path="rationale",
                        string_value=f"note {i}",
                        bool_value=None,
                        mention=None,
                        proposed_curie=None,
                        evidence_record_ids=None,
                    )
                    for i in range(count)
                ],
            ),
        ),
        (
            "gene",
            lambda count: GenePatchInput(
                candidate_id="cand-1",
                pending_ref_id="ref-1",
                updates=[
                    GenePatchUpdateInput(
                        field_path="rationale",
                        string_value=f"note {i}",
                    )
                    for i in range(count)
                ],
            ),
        ),
        (
            "allele",
            lambda count: AllelePatchInput(
                candidate_id="cand-1",
                pending_ref_id="ref-1",
                updates=[
                    AllelePatchUpdateInput(
                        field_path="rationale",
                        string_value=f"note {i}",
                    )
                    for i in range(count)
                ],
            ),
        ),
        (
            "phenotype",
            lambda count: PhenotypePatchInput(
                candidate_id="cand-1",
                pending_ref_id="ref-1",
                updates=[
                    PhenotypePatchUpdateInput(
                        field_path="rationale",
                        string_value=f"note {i}",
                    )
                    for i in range(count)
                ],
            ),
        ),
        (
            "disease",
            lambda count: DiseasePatchInput(
                candidate_id="cand-1",
                pending_ref_id="ref-1",
                updates=[
                    DiseasePatchUpdateInput(
                        field_path="rationale",
                        string_value=f"note {i}",
                    )
                    for i in range(count)
                ],
            ),
        ),
        (
            "generic",
            lambda count: GenericPatchInput(
                candidate_id="cand-1",
                updates=[
                    GenericPatchUpdateInput(
                        field_path="rationale",
                        value=f"note {i}",
                    )
                    for i in range(count)
                ],
            ),
        ),
        (
            "go",
            lambda count: GOPatchInput(
                candidate_id="cand-1",
                updates=[
                    GOPatchUpdateInput(
                        field_path="rationale",
                        value=f"note {i}",
                    )
                    for i in range(count)
                ],
            ),
        ),
    ]


@pytest.mark.parametrize("builder_name,make_patch", _patch_builders())
def test_all_five_patch_inputs_default_to_50_and_honor_env_override(
    monkeypatch,
    builder_name,
    make_patch,
):
    monkeypatch.delenv("BUILDER_PATCH_MAX_UPDATES", raising=False)
    assert get_builder_patch_max_updates() == 50
    assert get_backend_builder_patch_max_updates() == 50

    assert len(make_patch(50).updates) == 50
    with pytest.raises(ValidationError, match="BUILDER_PATCH_MAX_UPDATES"):
        make_patch(51)

    monkeypatch.setenv("BUILDER_PATCH_MAX_UPDATES", "3")
    assert get_builder_patch_max_updates() == 3
    assert get_backend_builder_patch_max_updates() == 3
    assert len(make_patch(3).updates) == 3
    with pytest.raises(ValidationError, match="at most 3 entries"):
        make_patch(4)

    monkeypatch.setenv("BUILDER_PATCH_MAX_UPDATES", "60")
    assert len(make_patch(60).updates) == 60
    with pytest.raises(ValidationError, match="at most 60 entries"):
        make_patch(61)


@pytest.mark.parametrize("bad_value", ["0", "-5", "abc", ""])
def test_builder_patch_max_updates_rejects_invalid_env_values(monkeypatch, bad_value):
    monkeypatch.setenv("BUILDER_PATCH_MAX_UPDATES", bad_value)
    with pytest.raises(ValueError, match="BUILDER_PATCH_MAX_UPDATES"):
        get_builder_patch_max_updates()
    with pytest.raises(ValueError, match="BUILDER_PATCH_MAX_UPDATES"):
        get_backend_builder_patch_max_updates()


def test_all_seven_patch_tool_schemas_advertise_builder_patch_max_updates(monkeypatch):
    from agr_ai_curation_alliance.tools import (
        agr_curation,
        allele_builder_tools,
        disease_builder_tools,
        gene_builder_tools,
        generic_builder_tools,
        go_builder_tools,
        phenotype_builder_tools,
    )

    tools = [
        agr_curation.patch_gene_expression_observation,
        gene_builder_tools.patch_gene_mention_evidence,
        allele_builder_tools.patch_allele_observation,
        phenotype_builder_tools.patch_phenotype_observation,
        disease_builder_tools.patch_disease_observation,
        generic_builder_tools.patch_generic_object,
        go_builder_tools.patch_go_recommendation,
    ]
    expected = get_builder_patch_max_updates()
    for tool in tools:
        updates_schema = tool.params_json_schema["properties"]["updates"]
        assert updates_schema["minItems"] == 1, tool.name
        assert updates_schema["maxItems"] == expected, tool.name

    # Verify schema picks up BUILDER_PATCH_MAX_UPDATES on module load (e.g. 60)
    monkeypatch.setenv("BUILDER_PATCH_MAX_UPDATES", "60")
    try:
        reloaded = importlib.reload(agr_curation)
        reloaded_updates = reloaded.patch_gene_expression_observation.params_json_schema[
            "properties"
        ]["updates"]
        assert reloaded_updates["maxItems"] == 60
    finally:
        monkeypatch.delenv("BUILDER_PATCH_MAX_UPDATES", raising=False)
        importlib.reload(agr_curation)


@pytest.mark.parametrize(
    "tool,update_model",
    [
        (patch_allele_observation, AllelePatchUpdateInput),
        (patch_disease_observation, DiseasePatchUpdateInput),
        (patch_gene_mention_evidence, GenePatchUpdateInput),
        (patch_generic_object, GenericPatchUpdateInput),
        (patch_go_recommendation, GOPatchUpdateInput),
        (patch_phenotype_observation, PhenotypePatchUpdateInput),
    ],
)
def test_patch_tool_publishes_update_model(tool, update_model):
    schema = tool.params_json_schema
    Draft202012Validator.check_schema(schema)
    items = schema["properties"]["updates"]["items"]
    assert items == {"$ref": f"#/$defs/{update_model.__name__}"}
    expected = update_model.model_json_schema()
    nested = expected.pop("$defs", {})
    assert schema["$defs"][update_model.__name__] == expected
    for name, field_schema in expected["properties"].items():
        assert {"type", "anyOf", "$ref"}.intersection(field_schema), name
    for name, definition in nested.items():
        assert schema["$defs"][name] == definition


@pytest.mark.parametrize(
    "domain,tool",
    [
        ("allele", patch_allele_observation),
        ("disease", patch_disease_observation),
        ("gene", patch_gene_mention_evidence),
        ("generic", patch_generic_object),
        ("go", patch_go_recommendation),
        ("phenotype", patch_phenotype_observation),
    ],
)
@pytest.mark.asyncio
async def test_run_bound_patch_reports_invalid_update(monkeypatch, domain, tool):
    from src.lib.openai_agents.extraction_builder_workspace import ExtractionBuilderWorkspace
    from src.lib.openai_agents.streaming_tools import _build_run_state_bound_tool
    from tests.sdk_tool_context_support import tool_context

    module = importlib.import_module(f"agr_ai_curation_alliance.tools.{domain}_builder_tools")
    events = []
    monkeypatch.setattr(module, "write_extraction_trace_event", lambda **event: events.append(event))
    bound = _build_run_state_bound_tool(
        getattr(module, f"_{tool.name}_impl"),
        tool,
        builder_workspace=ExtractionBuilderWorkspace(run_id="invalid-patch"),
        evidence_records=[],
        active_groups=(),
    )
    update = {"field_path": "rationale", "new_value": "correction"}
    arguments = {"candidate_id": "cand-1", "updates": [update]}
    if "pending_ref_id" in bound.params_json_schema["required"]:
        arguments["pending_ref_id"] = "ref-1"
    raw = json.dumps(arguments)
    result = await bound.on_invoke_tool(tool_context(bound.name, raw), raw)

    assert [event["event_type"] for event in events] == [
        f"{domain}_builder.patch_requested", f"{domain}_builder.validation_failed",
    ]
    assert events[0]["input_summary"]["updates"] == [update]
    assert result.failure_classification == "validation_failed"
    issues = result.data["validation_issues"]
    assert [(issue["field_path"], issue["reason"]) for issue in issues] == [
        ("updates.0.new_value", "extra_forbidden"),
    ]
    assert events[1]["validation"] == {"status": "failed", "issues": issues}


@pytest.mark.parametrize(
    "tool,update_model,update",
    [
        (patch_generic_object, GenericPatchUpdateInput, {
            "field_path": "attributes", "value": {"details": ["007", 2.5, False, None, {"count": 2}]},
        }),
        (patch_go_recommendation, GOPatchUpdateInput, {
            "field_path": "go_term", "value": {"mention": "kinase activity", "proposed_curie": None},
        }),
    ],
)
def test_patch_value_schema_describes_arbitrary_json(tool, update_model, update):
    schema = tool.params_json_schema
    value_ref = schema["$defs"][update_model.__name__]["properties"]["value"]["$ref"]
    branches = schema["$defs"][value_ref.removeprefix("#/$defs/")]["anyOf"]
    assert {branch["type"] for branch in branches} == {
        "string", "boolean", "integer", "number", "null", "array", "object",
    }
    Draft202012Validator(schema).validate({"candidate_id": "c1", "updates": [update]})
    assert update_model.model_validate(update).value == update["value"]
