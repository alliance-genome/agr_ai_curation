import inspect
import json
from datetime import datetime, timezone

import pytest
from types import SimpleNamespace
from typing import get_args

from pydantic import ValidationError

import src.lib.flows.output_projection as output_projection_module

from src.lib.config import schema_discovery
from src.lib.flows.output_projection import (
    FlowOutputColumnSpec,
    FlowOutputFilterSpec,
    FlowOutputProjectionPlan,
    FlowOutputSortSpec,
    FlowOutputTransformSpec,
    apply_projection_plan,
    build_extraction_result_artifact_bundle,
    build_flow_output_artifact_bundle,
    default_projection_plan,
    inspect_output_artifacts,
    preview_output_projection,
)
from src.schemas.curation_workspace import (
    CurationExtractionResultRecord,
    CurationExtractionSourceKind,
)


def _completed_domain_step():
    return {
        "step": 1,
        "extraction_result_id": "extract-gene-1",
        "agent_id": "gene_extractor",
        "agent_name": "Gene Extractor",
        "output_preview": "Extracted gene rows.",
        "candidate": SimpleNamespace(
            agent_key="gene_extractor",
            adapter_key="gene",
            candidate_count=2,
            conversation_summary="Extracted two genes.",
            payload_json={
                "domain_pack_id": "gene",
                "envelope_id": "env-gene-1",
                "extracted_objects": [
                    {
                        "object_type": "Gene",
                        "object_id": "gene-1",
                        "status": "validated",
                        "payload": {
                            "symbol": "BRCA1",
                            "primary_external_id": "TEST:GENE001",
                        },
                        "evidence": [
                            {
                                "evidence_record_id": "ev-1",
                                "verified_quote": "BRCA1 was found.",
                                "source": "Results",
                            }
                        ],
                        "validation_findings": [
                            {
                                "finding_id": "vf-1",
                                "status": "resolved",
                                "severity": "info",
                                "message": "Identifier validated.",
                            }
                        ],
                    },
                    {
                        "object_type": "Gene",
                        "object_id": "gene-2",
                        "status": "needs_review",
                        "payload": {
                            "symbol": "TP53",
                            "primary_external_id": "TEST:GENE002",
                        },
                    },
                ],
            },
        ),
    }


def _typed_validator_result_payload(
    *,
    package_id="agr.alliance",
    agent_id="typed_validator",
    **schema_fields,
):
    return {
        "status": "resolved",
        "request_id": "request-output-1",
        "validator_binding_id": "binding-output-1",
        "validator_agent": {
            "package_id": package_id,
            "agent_id": agent_id,
        },
        "target": {
            "domain_pack_id": "agr.alliance",
            "object_type": "ValidatedRecord",
            "object_id": "target-1",
            "object_role": "validated_reference",
            "field_path": "payload.identifier",
            "expected_fields": ["identifier"],
            "input_values": {"identifier": "target-1"},
        },
        "resolved_values": {"identifier": "target-1"},
        "resolved_objects": [],
        "missing_expected_fields": [],
        "candidates": [],
        "lookup_attempts": [
            {
                "provider": "fixture_api",
                "method": "GET",
                "query": {"identifier": "target-1"},
                "result_count": 1,
                "outcome": "success",
            }
        ],
        "curator_message": "Resolved from provider data.",
        "explanation": "Provider lookup returned one typed result.",
        **schema_fields,
    }


def _completed_generic_pdf_step():
    return {
        "step": 1,
        "extraction_result_id": "extract-generic-1",
        "agent_id": "pdf_extraction",
        "agent_name": "General PDF Extraction Agent",
        "output_preview": "Extracted generic reagent candidates.",
        "candidate": SimpleNamespace(
            agent_key="pdf_extraction",
            adapter_key="generic",
            candidate_count=2,
            conversation_summary="Extracted two generic reagents.",
            payload_json={
                "envelope_id": "env-generic-1",
                "domain_pack_id": "generic",
                "domain_pack_version": "0.1.0",
                "status": "extracted",
                "extracted_objects": [
                    {
                        "object_type": "generic_reagent_candidate",
                        "pending_ref_id": "generic-obj-1",
                        "payload": {
                            "class_key": "generic:generic_reagent_candidate",
                            "label": "Ck:GFP",
                            "source": "This study",
                            "source_identifier": "New in paper",
                            "count": 4,
                        },
                        "evidence_record_ids": ["ev-1"],
                    },
                    {
                        "object_type": "generic_reagent_candidate",
                        "pending_ref_id": "generic-obj-2",
                        "payload": {
                            "class_key": "generic:generic_reagent_candidate",
                            "label": "Actn RNAi",
                            "source": "Source not found",
                            "source_identifier": "Not found",
                            "count": 2,
                        },
                        "evidence_record_ids": ["ev-2"],
                    },
                ],
                "history": [],
                "validation_findings": [],
                "metadata": {
                    "summary": "Two genetic reagent candidates were retained.",
                    "evidence_records": [
                        {
                            "evidence_record_id": "ev-1",
                            "verified_quote": "Ck:GFP was reported.",
                        },
                        {
                            "evidence_record_id": "ev-2",
                            "verified_quote": "Actn RNAi was reported.",
                        },
                    ]
                },
            },
        ),
    }


_DEBBIE_TUMOR_COLUMNS = [
    "Organ/Cell Type of origin",
    "Tumor classification term",
    "Species",
    "Tumor type",
    "Section",
    "Extracted phrase",
]


_DEBBIE_ATTRIBUTE_FIELD_REFS = [
    "object.attribute.organ_cell_type_of_origin",
    "object.attribute.tumor_classification_term",
    "object.attribute.species",
    "object.attribute.tumor_type",
    "object.attribute.section",
    "object.attribute.extracted_phrase",
]


_DEBBIE_TUMOR_ROWS = [
    {
        "Organ/Cell Type of origin": "B cell",
        "Tumor classification term": "lymphoma",
        "Species": "Mus musculus",
        "Tumor type": "Endogenous tumor",
        "Section": "Results",
        "Extracted phrase": "lymphoma incidence; B-cell lymphomas",
    },
    {
        "Organ/Cell Type of origin": "B cell",
        "Tumor classification term": "diffuse large B-cell lymphoma",
        "Species": "Mus musculus",
        "Tumor type": "Endogenous tumor",
        "Section": "Results",
        "Extracted phrase": "1 DLBCL",
    },
    {
        "Organ/Cell Type of origin": "B cell",
        "Tumor classification term": "splenic marginal zone lymphoma",
        "Species": "Mus musculus",
        "Tumor type": "Endogenous tumor",
        "Section": "Results",
        "Extracted phrase": "1 SMZL",
    },
    {
        "Organ/Cell Type of origin": "B cell",
        "Tumor classification term": "follicular lymphoma",
        "Species": "Mus musculus",
        "Tumor type": "Endogenous tumor",
        "Section": "Results",
        "Extracted phrase": "1 FL",
    },
    {
        "Organ/Cell Type of origin": "B cell",
        "Tumor classification term": "chronic lymphocytic leukemia",
        "Species": "Mus musculus",
        "Tumor type": "Endogenous tumor",
        "Section": "Results",
        "Extracted phrase": "1 CLL/SLL-like",
    },
    {
        "Organ/Cell Type of origin": "B cell",
        "Tumor classification term": "plasmacytoma",
        "Species": "Mus musculus",
        "Tumor type": "Endogenous tumor",
        "Section": "Results",
        "Extracted phrase": "2 plasmacytomas",
    },
    {
        "Organ/Cell Type of origin": "lymphocyte",
        "Tumor classification term": "lymphoma",
        "Species": "Mus musculus",
        "Tumor type": "Endogenous tumor",
        "Section": "Results",
        "Extracted phrase": "13 lymphomas",
    },
    {
        "Organ/Cell Type of origin": "T cell",
        "Tumor classification term": "T-cell lymphoma",
        "Species": "Mus musculus",
        "Tumor type": "Endogenous tumor",
        "Section": "Results",
        "Extracted phrase": "5 T-cell lymphomas",
    },
    {
        "Organ/Cell Type of origin": "histiocyte",
        "Tumor classification term": "histiocytic sarcoma",
        "Species": "Mus musculus",
        "Tumor type": "Endogenous tumor",
        "Section": "Results",
        "Extracted phrase": "2 histiocytic sarcomas",
    },
]


def _debbie_attribute_payload(values: dict[str, str]) -> dict[str, str]:
    return {
        "Organ/Cell Type of origin": values["Organ/Cell Type of origin"],
        "Tumor classification term": values["Tumor classification term"],
        "Species": values["Species"],
        "Tumor type": values["Tumor type"],
        "Section": values["Section"],
        "Extracted phrase": values["Extracted phrase"],
    }


def _debbie_tumor_extraction_result() -> CurationExtractionResultRecord:
    return CurationExtractionResultRecord(
        extraction_result_id="4170023b-8ba3-44e2-ad7c-dacaa3a3a221",
        document_id="debbie-tumor-paper",
        adapter_key="generic",
        agent_key="pdf_extraction",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id="d2d3cf18-04f0-44e3-a965-09381b0f2bca",
        trace_id="360762fa9fa0f7383115e86bb9bc88d6",
        flow_run_id=None,
        user_id="debbie",
        candidate_count=len(_DEBBIE_TUMOR_ROWS),
        conversation_summary="Extracted tumor observations.",
        payload_json={
            "summary": "Nine tumor observations were extracted.",
            "curatable_objects": [
                {
                    "object_type": "generic_object",
                    "pending_ref_id": f"generic-object-{index}",
                    "payload": {
                        "label": row["Tumor classification term"],
                        "class_key": "generic:generic_object",
                        "semantic_class": "tumor_classification_occurrence",
                        "confidence": "high",
                        "attributes": _debbie_attribute_payload(row),
                        "classification_notes": [
                            "The object represents one evidence-backed tumor observation.",
                        ],
                    },
                    "evidence_record_ids": [f"evidence-{index}"],
                }
                for index, row in enumerate(_DEBBIE_TUMOR_ROWS, start=1)
            ],
            "metadata": {
                "evidence_records": [
                    {
                        "evidence_record_id": f"evidence-{index}",
                        "verified_quote": row["Extracted phrase"],
                        "section": row["Section"],
                    }
                    for index, row in enumerate(_DEBBIE_TUMOR_ROWS, start=1)
                ],
            },
            "run_summary": {"candidate_count": len(_DEBBIE_TUMOR_ROWS)},
        },
        created_at=datetime(2026, 6, 16, 22, 7, tzinfo=timezone.utc),
        metadata={},
    )


def _completed_domain_source_step(
    *,
    step: int,
    agent_id: str,
    adapter_key: str,
    object_type: str,
    object_id: str,
    payload: dict,
    extraction_result_id: str | None = None,
    metadata: dict | None = None,
):
    source_id = extraction_result_id or f"{adapter_key}-step-{step}"
    result = {
        "step": step,
        "agent_id": agent_id,
        "agent_name": agent_id.replace("_", " ").title(),
        "output_preview": f"Extracted {object_type}.",
        "candidate": SimpleNamespace(
            agent_key=agent_id,
            adapter_key=adapter_key,
            candidate_count=1,
            metadata=metadata or {},
            payload_json={
                "domain_pack_id": adapter_key,
                "envelope_id": f"env-{source_id}",
                "extracted_objects": [
                    {
                        "object_type": object_type,
                        "object_id": object_id,
                        "status": "candidate",
                        "payload": payload,
                    }
                ],
            },
        ),
    }
    if extraction_result_id is not None:
        result["extraction_result_id"] = extraction_result_id
    return result


# A validated gene-expression anatomy value (ALL-1283 contract).
PVD = {"curie": "WBbt:0006831", "name": "PVD", "mention": "PVD", "resolution_state": "resolved",
       "lookup_outcome": "matched", "validator_explanation": None}


@pytest.mark.parametrize("selection_mode", ["guided", "selected_fields"])
def test_packaged_nested_fields_use_envelope_pack_without_execution_receipt(monkeypatch, selection_mode):
    import csv
    import io
    from src.lib.flows.output_projection import finalize_output_projection
    from src.lib.openai_agents.tools.file_output_tools import _projection_content_for_file_type
    from src.lib.config import agent_loader

    # A saved result must remain exportable without a current agent definition.
    monkeypatch.setattr(agent_loader, "list_agents", lambda: [])
    step = _completed_domain_step()
    step["agent_id"] = "gene_expression"
    step["node_id"] = "expression"
    step["candidate"].payload_json = {
        "domain_pack_id": "agr.alliance.gene_expression",
        "envelope_id": "expression-fixture",
        "extracted_objects": [
            {
                "object_type": "GeneExpressionAnnotation",
                "object_id": object_id,
                "payload": {
                    "expression_annotation_subject": {
                        "gene_symbol": symbol, "primary_external_id": None, "mention": symbol,
                        "resolution_state": "resolved", "lookup_outcome": "matched",
                        "validator_explanation": None,
                    },
                    "expression_pattern": {
                        "where_expressed": {
                            "anatomical_structure": PVD,
                        },
                    },
                },
            }
            for object_id, symbol in [
                ("dma-1-primary", "dma-1"),
                ("dma-1-tertiary", "dma-1"),
                ("tiam-1-fourth", "tiam-1"),
            ]
        ],
    }
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step], flow_name="Expression", output_format="csv",
    )
    artifact = bundle.artifacts[0]
    assert artifact.execution_receipt is None
    gene_ref = "object.pack.GeneExpressionAnnotation.expression_annotation_subject.gene_symbol"
    assert gene_ref in {field.ref for field in artifact.declared_fields}
    assert [row[gene_ref] for row in artifact.rows_by_source["object"]] == ["dma-1", "dma-1", "tiam-1"]
    anatomy_ref = "object.pack.GeneExpressionAnnotation.expression_pattern.where_expressed.anatomical_structure"
    assert artifact.rows_by_source["object"][0][anatomy_ref] == PVD
    plan = FlowOutputProjectionPlan.model_validate({
        "format": "csv", "row_source": "object", "row_strategy": "wide_union",
        "selection_mode": selection_mode,
        "selected_sources": [{"node_id": "expression", "schema_fingerprint": artifact.export_schema_fingerprint}]
        if selection_mode == "selected_fields" else [],
        "columns": [
            {"key": "gene", "header": "Gene", "field_ref": gene_ref, "source_node_id": "expression"},
            {"key": "anatomy", "header": "Anatomy", "field_ref": anatomy_ref, "source_node_id": "expression"},
            {"key": "stage", "header": "Stage", "field_ref": "object.pack.GeneExpressionAnnotation.when_expressed_stage_name", "source_node_id": "expression"},
        ],
    })
    # These layout tests provide an explicitly published source. Persistence and
    # authorization are exercised by the selected-value integration suite.
    bundle.authorization_user_id = "curator"
    for source in bundle.artifacts:
        source.review_session_id = "chat"
        source.selected_projection = {"fact_id": "reviewed-layout-fixture"}
    monkeypatch.setattr("src.lib.validation_history.projection.read_published_projection",
                        lambda *args, **kwargs: (SimpleNamespace(metadata={}, extracted_objects=[]), {"ready": True}))
    projection = finalize_output_projection(bundle, plan)
    csv_bytes = _projection_content_for_file_type(output_format="csv", projection=projection).encode("utf-8")
    rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8"))))
    assert len(rows) == 3
    assert [row["Gene"] for row in rows] == ["dma-1", "dma-1", "tiam-1"]
    assert all(row["Anatomy"] == "PVD (WBbt:0006831)" for row in rows)
    assert all(row["Stage"] == "" for row in rows)


def test_default_tsv_projection_uses_canonical_object_rows():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_completed_domain_step()],
        flow_name="Projection Flow",
        output_format="tsv",
    )

    plan = default_projection_plan(bundle, output_format="tsv")
    result = apply_projection_plan(bundle, plan)

    assert result.row_source == "object"
    assert plan.row_strategy == "wide_union"
    assert result.total_count == 2
    assert "artifact_preview" not in [column.key for column in result.columns]
    assert "object_payload_primary_external_id" in [column.key for column in result.columns]
    assert result.rows[0]["object_payload_symbol"] == "BRCA1"
    assert result.rows[0]["object_payload_primary_external_id"] == "TEST:GENE001"
    assert result.rows[1]["object_payload_symbol"] == "TP53"


def test_prose_answer_output_cannot_become_curation_tsv_rows():
    payload = {
        "answer": (
            "Extracted rows:\n\n"
            "synonym\tsource\tsource_identifier\tcount\n"
            "Ck:GFP\tThis study\tNew in paper\t4\n"
            "Actn RNAi\tSource not found\tNot found\t2\n"
        ),
    }
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[
            {
                "step": 1,
                "agent_id": "pdf_extraction",
                "agent_name": "General PDF Extraction Agent",
                "output": json.dumps(payload),
                "output_preview": "Extracted rows.",
                "candidate": None,
            }
        ],
        flow_name="PDF Projection Flow",
        output_format="tsv",
    )

    assert bundle.artifacts == []

    with pytest.raises(ValueError, match="Row source 'object' is not available"):
        apply_projection_plan(
            bundle,
            default_projection_plan(bundle, output_format="tsv"),
        )


def test_legacy_semantic_lists_cannot_become_curation_tsv_rows():
    step = {
        "step": 1,
        "agent_id": "pdf_extraction",
        "agent_name": "General PDF Extraction Agent",
        "candidate": SimpleNamespace(
            agent_key="pdf_extraction",
            adapter_key="generic",
            candidate_count=1,
            payload_json={
                "items": [{"label": "Ck:GFP", "status": "candidate"}],
                "raw_mentions": [{"label": "raw mention"}],
                "exclusions": [{"label": "excluded"}],
                "ambiguities": [{"label": "ambiguous"}],
                "run_summary": {"candidate_count": 1},
            },
        ),
    }
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Legacy Projection Flow",
        output_format="tsv",
    )

    assert bundle.artifacts[0].artifact_shape == "non_structured"
    assert bundle.rows_for_source("object") == []
    assert bundle.default_row_source == "object"
    with pytest.raises(ValueError, match="Row source 'object' is not available"):
        apply_projection_plan(
            bundle,
            default_projection_plan(bundle, output_format="tsv"),
        )


def test_artifact_summary_rows_are_rejected_for_curation_tsv_exports():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[
            {
                "step": 1,
                "agent_id": "pdf_extraction",
                "candidate": SimpleNamespace(
                    agent_key="pdf_extraction",
                    adapter_key="generic",
                    candidate_count=1,
                    payload_json={"answer": "Narrative only."},
                ),
            }
        ],
        flow_name="Artifact Projection Flow",
        output_format="tsv",
    )

    with pytest.raises(ValueError, match="Artifact-summary rows cannot be used"):
        apply_projection_plan(
            bundle,
            FlowOutputProjectionPlan(format="tsv", row_source="artifact"),
        )


def test_literal_only_projection_cannot_create_curation_tsv_without_objects():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[],
        flow_name="Projection Flow",
        output_format="tsv",
    )

    with pytest.raises(ValueError, match="literal-only TSV projections are not allowed"):
        apply_projection_plan(
            bundle,
            FlowOutputProjectionPlan(
                format="tsv",
                row_source="artifact",
                columns=[
                    FlowOutputColumnSpec(
                        key="status",
                        transform=FlowOutputTransformSpec(
                            type="literal",
                            value="completed",
                        ),
                    )
                ],
            ),
        )


def test_raw_step_output_curatable_objects_cannot_become_curation_tsv_rows():
    payload = {
        "summary": "Model-written lookalike payload.",
        "curatable_objects": [
            {
                "object_type": "generic_reagent_candidate",
                "pending_ref_id": "raw-output-1",
                "payload": {
                    "class_key": "generic:generic_reagent_candidate",
                    "label": "Ck:GFP",
                },
            }
        ],
    }
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[
            {
                "step": 1,
                "agent_id": "pdf_extraction",
                "agent_name": "General PDF Extraction Agent",
                "output": json.dumps(payload),
                "output_preview": "Model-written JSON.",
                "candidate": None,
            }
        ],
        flow_name="Raw Output Projection Flow",
        output_format="tsv",
    )

    assert bundle.rows_for_source("object") == []
    with pytest.raises(ValueError, match="Row source 'object' is not available"):
        apply_projection_plan(
            bundle,
            default_projection_plan(bundle, output_format="tsv"),
        )


def test_trusted_candidate_curatable_objects_project_to_curation_tsv_rows():
    payload = {
        "summary": "Builder-finalized generic extraction.",
        "curatable_objects": [
            {
                "object_type": "generic_reagent_candidate",
                "pending_ref_id": "generic-object-1",
                "payload": {
                    "class_key": "generic:generic_reagent_candidate",
                    "label": "Ck:GFP",
                    "source": "This study",
                    "count": 4,
                },
                "evidence_record_ids": ["evidence-generic-1"],
            },
            {
                "object_type": "generic_reagent_candidate",
                "pending_ref_id": "generic-object-2",
                "payload": {
                    "class_key": "generic:generic_reagent_candidate",
                    "label": "Actn RNAi",
                    "source": "Source not found",
                    "count": 2,
                },
                "evidence_record_ids": ["evidence-generic-2"],
            },
        ],
    }
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[
            {
                "step": 1,
                "agent_id": "pdf_extraction",
                "agent_name": "General PDF Extraction Agent",
                "output_preview": "Builder finalized generic reagents.",
                "candidate": SimpleNamespace(
                    agent_key="pdf_extraction",
                    adapter_key="generic",
                    candidate_count=2,
                    payload_json=payload,
                ),
            }
        ],
        flow_name="Trusted Candidate Projection Flow",
        output_format="tsv",
    )

    assert bundle.artifacts[0].artifact_shape == "domain_envelope_extraction"
    assert bundle.artifacts[0].object_count == 2
    assert [row["object.label"] for row in bundle.rows_for_source("object")] == [
        "Ck:GFP",
        "Actn RNAi",
    ]

    result = apply_projection_plan(
        bundle,
        default_projection_plan(bundle, output_format="tsv"),
    )

    assert result.row_source == "object"
    assert result.total_count == 2
    assert [row["object_payload_label"] for row in result.rows] == ["Ck:GFP", "Actn RNAi"]


def test_output_projection_extractor_envelope_path_is_candidate_gated():
    payload_shape_source = inspect.getsource(output_projection_module._payload_shape)
    object_items_source = inspect.getsource(output_projection_module._payload_object_items)
    candidate_items_source = inspect.getsource(
        output_projection_module._candidate_payload_object_items
    )
    build_artifact_source = inspect.getsource(output_projection_module._build_artifact_from_step)
    old_shape_name = "domain_" + "extraction_result"

    assert old_shape_name not in payload_shape_source
    assert "curatable_objects" not in payload_shape_source
    assert "curatable_objects" not in object_items_source
    assert "curatable_objects" in candidate_items_source
    assert "payload_from_candidate" in build_artifact_source


def test_mixed_domain_and_extractor_payload_cannot_become_object_rows():
    payload = {
        "envelope_id": "env-mixed-1",
        "domain_pack_id": "generic",
        "extracted_objects": [
            {
                "object_type": "generic_reagent_candidate",
                "pending_ref_id": "object-row-1",
                "payload": {"label": "Ck:GFP"},
            }
        ],
        "curatable_objects": [
            {
                "object_type": "generic_reagent_candidate",
                "pending_ref_id": "stale-row-1",
                "payload": {"label": "stale"},
            }
        ],
    }
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[
            {
                "step": 1,
                "agent_id": "pdf_extraction",
                "agent_name": "General PDF Extraction Agent",
                "candidate": SimpleNamespace(
                    agent_key="pdf_extraction",
                    adapter_key="generic",
                    candidate_count=1,
                    payload_json=payload,
                ),
            }
        ],
        flow_name="Mixed Shape Projection Flow",
        output_format="tsv",
    )

    assert bundle.artifacts[0].artifact_shape == "non_structured"
    assert bundle.rows_for_source("object") == []
    with pytest.raises(ValueError, match="Row source 'object' is not available"):
        apply_projection_plan(
            bundle,
            default_projection_plan(bundle, output_format="tsv"),
        )


def test_nested_raw_step_output_objects_cannot_become_curation_tsv_rows():
    payload = {
        "result": {
            "domain_pack_id": "gene",
            "envelope_id": "env-raw-gene",
            "extracted_objects": [
                {
                    "object_type": "Gene",
                    "object_id": "gene-raw-1",
                    "payload": {"symbol": "BRCA1"},
                }
            ],
        }
    }
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[
            {
                "step": 1,
                "agent_id": "gene_extractor",
                "output": json.dumps(payload),
                "candidate": None,
            }
        ],
        flow_name="Nested Raw Output Flow",
        output_format="tsv",
    )

    assert bundle.rows_for_source("object")
    with pytest.raises(ValueError, match="model-written step output cannot be used"):
        apply_projection_plan(
            bundle,
            default_projection_plan(bundle, output_format="tsv"),
        )


def test_canonical_domain_envelope_default_tsv_exports_one_row_per_object():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_completed_generic_pdf_step()],
        flow_name="PDF Projection Flow",
        output_format="tsv",
    )

    plan = default_projection_plan(bundle, output_format="tsv")
    result = apply_projection_plan(bundle, plan)

    assert bundle.artifacts[0].artifact_shape == "domain_envelope"
    assert result.row_source == "object"
    assert plan.row_strategy == "wide_union"
    assert result.total_count == 2
    column_keys = [column.key for column in result.columns]
    assert "object_payload_source" in column_keys
    assert "object_payload_source_identifier" in column_keys
    assert "object_payload_count" in column_keys
    assert [row["object_payload_label"] for row in result.rows] == ["Ck:GFP", "Actn RNAi"]
    assert result.rows[0]["object_payload_source"] == "This study"
    assert result.rows[0]["object_payload_source_identifier"] == "New in paper"
    assert result.rows[0]["object_payload_count"] == 4
    assert bundle.rows_for_source("evidence")[0]["evidence.evidence_record_id"] == "ev-1"


def test_extraction_result_bundle_projects_debbie_generic_object_attributes():
    extraction_result = _debbie_tumor_extraction_result()
    payload_json = extraction_result.payload_json
    assert isinstance(payload_json, dict)
    assert all(
        "row" not in curatable_object["payload"]
        and "claim_text" not in curatable_object["payload"]
        and curatable_object["object_type"] == "generic_object"
        for curatable_object in payload_json["curatable_objects"]
    )

    bundle = build_extraction_result_artifact_bundle(
        extraction_results=[extraction_result],
        bundle_name="Debbie Tumor Terms",
        output_format="csv",
    )
    plan = default_projection_plan(bundle, output_format="csv")
    result = apply_projection_plan(bundle, plan)

    assert bundle.artifacts[0].artifact_shape == "domain_envelope"
    assert bundle.artifacts[0].extraction_result_id == (
        "4170023b-8ba3-44e2-ad7c-dacaa3a3a221"
    )
    assert result.total_count == 9
    assert [column.field_ref for column in result.columns[:6]] == _DEBBIE_ATTRIBUTE_FIELD_REFS
    assert [column.key for column in result.columns[:6]] == [
        field_ref.removeprefix("object.attribute.")
        for field_ref in _DEBBIE_ATTRIBUTE_FIELD_REFS
    ]
    assert result.rows[0]["organ_cell_type_of_origin"] == "B cell"
    assert result.rows[0]["tumor_classification_term"] == "lymphoma"
    assert result.rows[0]["extracted_phrase"] == "lymphoma incidence; B-cell lymphomas"
    assert result.rows[-1]["tumor_classification_term"] == "histiocytic sarcoma"
    assert all("object_payload_claim_text" not in row for row in result.rows)


def test_generic_claim_text_is_not_reinterpreted_as_export_columns():
    steps = [
        _completed_domain_source_step(
            step=index,
            agent_id="pdf_extraction",
            adapter_key="generic",
            object_type="generic_claim",
            object_id=f"generic-claim-{index}",
            payload={
                "class_key": "generic:generic_claim",
                "label": f"Narrative claim {index}",
                "claim_text": (
                    f"cell_type=B cell; tumor_type=lymphoma; "
                    f"species=Mouse; replicate={index}"
                ),
            },
        )
        for index in range(1, 3)
    ]
    bundle = build_flow_output_artifact_bundle(
        completed_steps=steps,
        flow_name="Narrative Claim Flow",
        output_format="csv",
    )

    object_rows = bundle.rows_for_source("object")
    assert all("object.payload.claim_text" in row for row in object_rows)
    assert all(
        not any(field_ref.startswith("object.attribute.") for field_ref in row)
        for row in object_rows
    )
    plan = default_projection_plan(bundle, output_format="csv")
    result = apply_projection_plan(bundle, plan)
    exported_keys = {column.key for column in result.columns}
    assert "cell_type" not in exported_keys
    assert "tumor_type" not in exported_keys
    assert "species" not in exported_keys


def test_explicit_structured_row_payload_is_not_projected_as_export_columns():
    step = _completed_domain_source_step(
        step=1,
        agent_id="pdf_extraction",
        adapter_key="generic",
        object_type="generic_object",
        object_id="generic-object-1",
        payload={
            "class_key": "generic:generic_object",
            "label": "Structured row object",
            "structured_row": {
                "Organ/Cell Type of origin": "B cell",
                "Tumor classification term": "lymphoma",
            },
        },
    )
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Structured Claim Flow",
        output_format="csv",
    )
    object_rows = bundle.rows_for_source("object")

    assert object_rows
    assert not any(field_ref.startswith("object.row.") for field_ref in object_rows[0])
    result = apply_projection_plan(
        bundle,
        default_projection_plan(bundle, output_format="csv"),
    )
    assert "Organ/Cell Type of origin" not in {column.header for column in result.columns}
    assert "Tumor classification term" not in {column.header for column in result.columns}


def test_generic_attributes_structured_row_blob_is_not_projected_as_row_fields():
    step = _completed_domain_source_step(
        step=1,
        agent_id="pdf_extraction",
        adapter_key="generic",
        object_type="generic_object",
        object_id="generic-object-1",
        payload={
            "class_key": "generic:generic_object",
            "label": "Structured row blob object",
            "attributes": {
                "structured_row": {
                    "Organ/Cell Type of origin": "B cell",
                    "Tumor classification term": "lymphoma",
                },
            },
        },
    )
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Structured Attribute Blob Flow",
        output_format="csv",
    )

    object_rows = bundle.rows_for_source("object")

    assert object_rows
    assert not any(
        field_ref.startswith(("object.row.", "object.attribute."))
        for field_ref in object_rows[0]
    )


def test_persisted_extraction_ids_define_tsv_source_identity_before_source_keys():
    gene_step = _completed_domain_source_step(
        step=1,
        agent_id="gene_extractor",
        adapter_key="gene",
        extraction_result_id="extract-gene-1",
        object_type="Gene",
        object_id="gene-1",
        payload={"symbol": "BRCA1", "primary_external_id": "TEST:GENE001"},
        metadata={"source_key": "shared-flow-step"},
    )
    allele_step = _completed_domain_source_step(
        step=2,
        agent_id="allele_extractor",
        adapter_key="allele",
        extraction_result_id="extract-allele-1",
        object_type="Allele",
        object_id="allele-1",
        payload={"allele_symbol": "brca1[tm1]", "primary_external_id": "TEST:ALLELE001"},
        metadata={"source_key": "shared-flow-step"},
    )
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[gene_step, allele_step],
        flow_name="Duplicate Source Key Flow",
        output_format="tsv",
    )
    plan = default_projection_plan(bundle, output_format="tsv")

    assert plan.row_strategy == "object"
    with pytest.raises(ValueError, match="Multiple canonical extraction sources"):
        apply_projection_plan(bundle, plan)


def test_multi_source_tsv_requires_explicit_selection_or_combined_plan():
    gene_step = _completed_domain_source_step(
        step=1,
        agent_id="gene_extractor",
        adapter_key="gene",
        extraction_result_id="extract-gene-1",
        object_type="Gene",
        object_id="gene-1",
        payload={"symbol": "BRCA1", "primary_external_id": "TEST:GENE001"},
    )
    allele_step = _completed_domain_source_step(
        step=2,
        agent_id="allele_extractor",
        adapter_key="allele",
        extraction_result_id="extract-allele-1",
        object_type="Allele",
        object_id="allele-1",
        payload={"allele_symbol": "brca1[tm1]", "primary_external_id": "TEST:ALLELE001"},
    )
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[gene_step, allele_step],
        flow_name="Combined Projection Flow",
        output_format="tsv",
    )

    with pytest.raises(ValueError, match="Multiple canonical extraction sources"):
        apply_projection_plan(
            bundle,
            default_projection_plan(bundle, output_format="tsv"),
        )

    single_source = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="tsv",
            row_source="object",
            source_extraction_result_ids=["extract-gene-1"],
            columns=[
                FlowOutputColumnSpec(key="symbol", field_ref="object.payload.symbol"),
            ],
        ),
    )
    assert single_source.rows == [{"symbol": "BRCA1"}]

    ledger = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="tsv",
            row_source="object",
            row_strategy="object_ledger",
            source_extraction_result_ids=["extract-gene-1", "extract-allele-1"],
        ),
    )
    assert ledger.total_count == 2
    assert [row["artifact_extraction_result_id"] for row in ledger.rows] == [
        "extract-gene-1",
        "extract-allele-1",
    ]

    wide_union = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="tsv",
            row_source="object",
            row_strategy="wide_union",
            source_extraction_result_ids=["extract-gene-1", "extract-allele-1"],
        ),
    )
    wide_columns = [column.key for column in wide_union.columns]
    assert "object_payload_symbol" in wide_columns
    assert "object_payload_allele_symbol" in wide_columns


def test_pre_persistence_source_keys_bind_multi_source_tsv_exports():
    gene_step = _completed_domain_source_step(
        step=1,
        agent_id="gene_extractor",
        adapter_key="gene",
        object_type="Gene",
        object_id="gene-1",
        payload={"symbol": "BRCA1", "primary_external_id": "TEST:GENE001"},
        metadata={"flow_id": "flow-1", "step": 1, "tool_name": "ask_gene"},
    )
    allele_step = _completed_domain_source_step(
        step=2,
        agent_id="allele_extractor",
        adapter_key="allele",
        object_type="Allele",
        object_id="allele-1",
        payload={"allele_symbol": "brca1[tm1]", "primary_external_id": "TEST:ALLELE001"},
        metadata={"flow_id": "flow-1", "step": 2, "tool_name": "ask_allele"},
    )
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[gene_step, allele_step],
        flow_name="Pre Persistence Flow",
        output_format="tsv",
    )

    assert {row["artifact.source_key"] for row in bundle.rows_for_source("object")} == {
        "flow-1:1:ask_gene:gene_extractor",
        "flow-1:2:ask_allele:allele_extractor",
    }
    result = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="tsv",
            row_source="object",
            source_keys=["flow-1:1:ask_gene:gene_extractor"],
            columns=[
                FlowOutputColumnSpec(key="symbol", field_ref="object.payload.symbol"),
            ],
        ),
    )

    assert result.rows == [{"symbol": "BRCA1"}]


def test_selected_source_columns_must_exist_in_selected_rows():
    gene_step = _completed_domain_source_step(
        step=1,
        agent_id="gene_extractor",
        adapter_key="gene",
        extraction_result_id="extract-gene-1",
        object_type="Gene",
        object_id="gene-1",
        payload={"symbol": "BRCA1", "primary_external_id": "TEST:GENE001"},
    )
    allele_step = _completed_domain_source_step(
        step=2,
        agent_id="allele_extractor",
        adapter_key="allele",
        extraction_result_id="extract-allele-1",
        object_type="Allele",
        object_id="allele-1",
        payload={"allele_symbol": "brca1[tm1]", "primary_external_id": "TEST:ALLELE001"},
    )
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[gene_step, allele_step],
        flow_name="Selected Source Flow",
        output_format="tsv",
    )

    with pytest.raises(ValueError, match="unknown field_ref 'object.payload.allele_symbol'"):
        apply_projection_plan(
            bundle,
            FlowOutputProjectionPlan(
                format="tsv",
                row_source="object",
                source_extraction_result_ids=["extract-gene-1"],
                columns=[
                    FlowOutputColumnSpec(
                        key="allele_symbol",
                        field_ref="object.payload.allele_symbol",
                    ),
                ],
            ),
        )


def test_plain_text_step_output_without_candidate_is_not_an_artifact():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[
            {
                "step": 1,
                "agent_id": "pdf_extraction",
                "output": "plain text only",
                "candidate": None,
            }
        ],
        flow_name="No Artifact Flow",
        output_format="tsv",
    )

    assert bundle.artifacts == []


def test_object_projection_supports_rename_omit_reorder_filter_sort_and_concat():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_completed_domain_step()],
        flow_name="Projection Flow",
        output_format="csv",
    )
    plan = FlowOutputProjectionPlan(
        format="csv",
        row_source="object",
        filters=[
            FlowOutputFilterSpec(
                field_ref="object.status",
                op="eq",
                value="validated",
            )
        ],
        sort=[
            FlowOutputSortSpec(
                field_ref="object.payload.symbol",
                direction="desc",
            )
        ],
        columns=[
            FlowOutputColumnSpec(
                key="gene_symbol",
                header="Gene Symbol",
                field_ref="object.payload.symbol",
            ),
            FlowOutputColumnSpec(
                key="gene_label",
                header="Gene Label",
                field_ref="object.label",
            ),
            FlowOutputColumnSpec(
                key="evidence_record_ids",
                header="Evidence IDs",
                field_ref="object.evidence_record_ids",
            ),
            FlowOutputColumnSpec(
                key="gene_ref",
                header="Gene Ref",
                transform=FlowOutputTransformSpec(
                    type="concat",
                    values=[
                        {"field_ref": "object.payload.primary_external_id"},
                        {"field_ref": "object.payload.symbol"},
                    ],
                    separator=" ",
                ),
            ),
        ],
    )

    result = apply_projection_plan(bundle, plan)

    assert result.rows == [
        {
            "gene_symbol": "BRCA1",
            # "Gene" declares no label in the gene pack: the label is empty,
            # never a fallback to the symbol (Chris, Sep 22).
            "gene_label": "",
            "evidence_record_ids": "ev-1",
            "gene_ref": "TEST:GENE001 BRCA1",
        }
    ]
    assert [column.header for column in result.columns] == [
        "Gene Symbol",
        "Gene Label",
        "Evidence IDs",
        "Gene Ref",
    ]


def test_projection_safe_derived_transforms_cover_supported_surface():
    step = _completed_domain_step()
    step["candidate"].payload_json["extracted_objects"][0]["payload"].update(
        {
            "alias": "",
            "is_primary": True,
        }
    )
    step["candidate"].payload_json["extracted_objects"][0]["evidence_record_ids"] = ["ev-1", "ev-2"]
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Projection Flow",
    )

    result = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="json",
            row_source="object",
            filters=[
                FlowOutputFilterSpec(
                    field_ref="object.object_id",
                    op="eq",
                    value="gene-1",
                )
            ],
            columns=[
                FlowOutputColumnSpec(
                    key="source",
                    transform=FlowOutputTransformSpec(type="literal", value="flow"),
                ),
                FlowOutputColumnSpec(
                    key="display_name",
                    field_ref="object.payload.symbol",
                ),
                FlowOutputColumnSpec(
                    key="evidence_ids",
                    transform=FlowOutputTransformSpec(
                        type="join_list",
                        field_ref="object.evidence_record_ids",
                        separator=";",
                    ),
                ),
                FlowOutputColumnSpec(
                    key="evidence_count",
                    transform=FlowOutputTransformSpec(
                        type="count",
                        field_ref="object.evidence_record_ids",
                    ),
                ),
                FlowOutputColumnSpec(
                    key="status_label",
                    transform=FlowOutputTransformSpec(
                        type="map_value",
                        field_ref="object.status",
                        mapping={"validated": "Ready"},
                        default="Review",
                    ),
                ),
                FlowOutputColumnSpec(
                    key="primary",
                    transform=FlowOutputTransformSpec(
                        type="boolean_label",
                        field_ref="object.payload.is_primary",
                        true_label="Primary",
                        false_label="Secondary",
                        unknown_label="Unknown",
                    ),
                ),
            ],
        ),
    )

    assert result.json_data == [
        {
            "source": "flow",
            "display_name": "BRCA1",
            "evidence_ids": "ev-1;ev-2",
            "evidence_count": 2,
            "status_label": "Ready",
            "primary": "Primary",
        }
    ]


def test_pair_join_broadcasts_source_across_multi_valued_identifiers():
    step = _completed_generic_pdf_step()
    objects = step["candidate"].payload_json["extracted_objects"]
    for item in objects:
        payload = item["payload"]
        payload["attributes"] = {
            "source": payload["source"],
            "source_identifier": payload["source_identifier"],
        }
    first_attributes = objects[0]["payload"]["attributes"]
    first_attributes["source"] = "BDSC"
    first_attributes["source_identifier"] = [
        "RRID:BDSC_31612",
        "RRID:BDSC_35446",
    ]
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Two-column reagent extractor",
        output_format="tsv",
    )
    plan = FlowOutputProjectionPlan(
        format="tsv",
        row_source="object",
        source_extraction_result_ids=["extract-generic-1"],
        columns=[
            FlowOutputColumnSpec(
                key="source",
                transform=FlowOutputTransformSpec(
                    type="pair_join",
                    field_refs=[
                        "object.attribute.source",
                        "object.attribute.source_identifier",
                    ],
                    pair_separator=":",
                    separator="|",
                ),
            ),
        ],
    )

    result = apply_projection_plan(bundle, plan)

    assert result.rows[0]["source"] == (
        "BDSC:RRID:BDSC_31612|BDSC:RRID:BDSC_35446"
    )
    assert result.rows[1]["source"] == "Source not found:Not found"


def test_pair_join_zips_lists_and_rejects_incompatible_lengths():
    step = _completed_generic_pdf_step()
    objects = step["candidate"].payload_json["extracted_objects"]
    for item in objects:
        payload = item["payload"]
        payload["attributes"] = {
            "source": payload["source"],
            "source_identifier": payload["source_identifier"],
        }
    first_attributes = objects[0]["payload"]["attributes"]
    first_attributes["source"] = ["BDSC", "VDRC"]
    first_attributes["source_identifier"] = ["BDSC:1", "VDRC:2"]
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Two-column reagent extractor",
        output_format="tsv",
    )
    transform = FlowOutputTransformSpec(
        type="pair_join",
        field_refs=[
            "object.attribute.source",
            "object.attribute.source_identifier",
        ],
        pair_separator=":",
        separator="|",
    )
    plan = FlowOutputProjectionPlan(
        format="tsv",
        row_source="object",
        source_extraction_result_ids=["extract-generic-1"],
        columns=[FlowOutputColumnSpec(key="source", transform=transform)],
    )

    result = apply_projection_plan(bundle, plan)
    assert result.rows[0]["source"] == "BDSC:BDSC:1|VDRC:VDRC:2"

    first_attributes["source"] = ["BDSC", "VDRC"]
    first_attributes["source_identifier"] = ["BDSC:1", "VDRC:2", "DOI:3"]
    incompatible_bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Two-column reagent extractor",
        output_format="tsv",
    )
    errors, _, _ = output_projection_module.validate_projection_plan(
        incompatible_bundle,
        plan,
    )

    assert errors == [
        "Column 'source' pair_join cannot align list values with incompatible lengths "
        "2 and 3; use equal-length lists or a scalar value."
    ]


@pytest.mark.parametrize(
    ("sources", "source_identifiers", "lengths"),
    [
        (["BDSC"], ["BDSC:1", "BDSC:2"], "1 and 2"),
        (["BDSC", "VDRC"], ["BDSC:1"], "2 and 1"),
    ],
)
def test_pair_join_does_not_broadcast_one_element_lists(
    sources,
    source_identifiers,
    lengths,
):
    step = _completed_generic_pdf_step()
    objects = step["candidate"].payload_json["extracted_objects"]
    for item in objects:
        payload = item["payload"]
        payload["attributes"] = {
            "source": payload["source"],
            "source_identifier": payload["source_identifier"],
        }
    first_attributes = objects[0]["payload"]["attributes"]
    first_attributes["source"] = sources
    first_attributes["source_identifier"] = source_identifiers
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Two-column reagent extractor",
        output_format="tsv",
    )
    plan = FlowOutputProjectionPlan(
        format="tsv",
        row_source="object",
        source_extraction_result_ids=["extract-generic-1"],
        columns=[
            FlowOutputColumnSpec(
                key="source",
                transform=FlowOutputTransformSpec(
                    type="pair_join",
                    field_refs=[
                        "object.attribute.source",
                        "object.attribute.source_identifier",
                    ],
                    pair_separator=":",
                    separator="|",
                ),
            )
        ],
    )

    errors, _, _ = output_projection_module.validate_projection_plan(bundle, plan)

    assert errors == [
        "Column 'source' pair_join cannot align list values with incompatible lengths "
        f"{lengths}; use equal-length lists or a scalar value."
    ]


@pytest.mark.parametrize("transform_type", ["first_non_empty", "conditional"])
def test_projection_has_no_per_row_field_choice_transforms(transform_type):
    """ALL-1283: a column maps to one field; outputs never choose between fields per row."""

    assert transform_type not in get_args(
        FlowOutputTransformSpec.model_fields["type"].annotation
    )
    with pytest.raises(ValidationError):
        FlowOutputTransformSpec(
            type=transform_type,
            field_refs=["object.payload.alias", "object.payload.symbol"],
        )
    assert not {"when_true", "when_false", "condition_op"} & set(
        FlowOutputTransformSpec.model_fields
    )


def test_projection_membership_emptiness_contains_filters_and_sort_are_applied():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_completed_domain_step()],
        flow_name="Projection Flow",
    )

    sorted_result = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="csv",
            row_source="object",
            filters=[
                FlowOutputFilterSpec(
                    field_ref="object.status",
                    op="in",
                    values=["validated", "needs_review"],
                ),
                FlowOutputFilterSpec(
                    field_ref="object.payload.primary_external_id",
                    op="is_not_empty",
                ),
                FlowOutputFilterSpec(
                    field_ref="object.pending_ref_id",
                    op="is_empty",
                ),
            ],
            sort=[
                FlowOutputSortSpec(
                    field_ref="object.payload.symbol",
                    direction="desc",
                )
            ],
            columns=[
                FlowOutputColumnSpec(
                    key="symbol",
                    field_ref="object.payload.symbol",
                )
            ],
        ),
    )
    contains_result = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="csv",
            row_source="object",
            filters=[
                FlowOutputFilterSpec(
                    field_ref="object.payload.symbol",
                    op="contains",
                    value="53",
                )
            ],
            columns=[
                FlowOutputColumnSpec(
                    key="symbol",
                    field_ref="object.payload.symbol",
                )
            ],
        ),
    )

    assert sorted_result.rows == [{"symbol": "TP53"}, {"symbol": "BRCA1"}]
    assert contains_result.rows == [{"symbol": "TP53"}]


def test_evidence_and_validation_row_sources_are_explicitly_projected():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_completed_domain_step()],
        flow_name="Projection Flow",
    )

    evidence = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="csv",
            row_source="evidence",
            columns=[
                FlowOutputColumnSpec(
                    key="object_id",
                    field_ref="object.object_id",
                ),
                FlowOutputColumnSpec(
                    key="quote",
                    field_ref="evidence.verified_quote",
                ),
            ],
        ),
    )
    validation = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="json",
            row_source="validation_finding",
            columns=[
                FlowOutputColumnSpec(
                    key="object_id",
                    field_ref="object.object_id",
                ),
                FlowOutputColumnSpec(
                    key="status",
                    field_ref="validation.status",
                ),
                FlowOutputColumnSpec(
                    key="message",
                    field_ref="validation.message",
                ),
            ],
        ),
    )

    assert evidence.rows == [{"object_id": "gene-1", "quote": "BRCA1 was found."}]
    assert validation.json_data == [
        {
            "object_id": "gene-1",
            "status": "resolved",
            "message": "Identifier validated.",
        }
    ]


def test_json_grouped_projection_groups_by_exact_field_ref():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_completed_domain_step()],
        flow_name="Projection Flow",
        output_format="json",
    )
    plan = FlowOutputProjectionPlan(
        format="json",
        row_source="object",
        json_shape="grouped",
        group_by=["artifact.adapter_key"],
        columns=[
            FlowOutputColumnSpec(
                key="symbol",
                field_ref="object.payload.symbol",
            )
        ],
    )

    result = apply_projection_plan(bundle, plan)

    assert result.json_data == [
        {
            "group": {"artifact.adapter_key": "gene"},
            "rows": [{"symbol": "BRCA1"}, {"symbol": "TP53"}],
        }
    ]


def test_projection_preview_rejects_unknown_field_refs():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_completed_domain_step()],
        flow_name="Projection Flow",
    )
    preview = preview_output_projection(
        bundle,
        FlowOutputProjectionPlan(
            format="csv",
            row_source="object",
            columns=[
                FlowOutputColumnSpec(
                    key="bad",
                    field_ref="object.payload.nope",
                )
            ],
        ),
    )

    assert preview.status == "invalid"
    assert "object.payload.nope" in preview.errors[0]


def test_empty_or_unsupported_row_source_fails_usefully():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[
            {
                "step": 1,
                "agent_id": "plain",
                "candidate": SimpleNamespace(
                    agent_key="plain",
                    payload_json={"message": "not a domain envelope"},
                ),
            }
        ],
        flow_name="Projection Flow",
    )

    with pytest.raises(ValueError, match="Row source 'object' is not available"):
        apply_projection_plan(
            bundle,
            FlowOutputProjectionPlan(format="csv", row_source="object"),
        )


def test_literal_only_projection_can_create_plumbing_row_without_artifacts():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[],
        flow_name="Projection Flow",
    )

    result = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="json",
            row_source="artifact",
            json_shape="rows",
            columns=[
                FlowOutputColumnSpec(
                    key="check",
                    transform=FlowOutputTransformSpec(
                        type="literal",
                        value="batch_file_output",
                    ),
                ),
                FlowOutputColumnSpec(
                    key="status",
                    transform=FlowOutputTransformSpec(
                        type="literal",
                        value="completed",
                    ),
                ),
            ],
        ),
    )

    assert result.rows == [{"check": "batch_file_output", "status": "completed"}]
    assert result.json_data == [{"check": "batch_file_output", "status": "completed"}]
    assert result.total_count == 1
    assert any("literal-only row" in warning for warning in result.warnings)


def test_ordered_numeric_filters_do_not_fall_back_to_lexicographic_comparison():
    step = _completed_domain_step()
    step["candidate"].payload_json["extracted_objects"][0]["payload"]["score"] = "10"
    step["candidate"].payload_json["extracted_objects"][1]["payload"]["score"] = "2"
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Projection Flow",
    )

    result = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="csv",
            row_source="object",
            filters=[
                FlowOutputFilterSpec(
                    field_ref="object.payload.score",
                    op="gt",
                    value="2",
                )
            ],
            columns=[
                FlowOutputColumnSpec(
                    key="symbol",
                    field_ref="object.payload.symbol",
                )
            ],
        ),
    )

    assert result.rows == [{"symbol": "BRCA1"}]


def test_ordered_filter_on_non_numeric_text_fails_clearly():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_completed_domain_step()],
        flow_name="Projection Flow",
    )

    with pytest.raises(ValueError, match="requires numeric values"):
        apply_projection_plan(
            bundle,
            FlowOutputProjectionPlan(
                format="csv",
                row_source="object",
                filters=[
                    FlowOutputFilterSpec(
                        field_ref="object.payload.symbol",
                        op="lt",
                        value="ZZZ",
                    )
                ],
                columns=[
                    FlowOutputColumnSpec(
                        key="symbol",
                        field_ref="object.payload.symbol",
                    )
                ],
            ),
        )


def test_group_by_is_rejected_for_flat_file_formats():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_completed_domain_step()],
        flow_name="Projection Flow",
    )

    with pytest.raises(ValueError, match="group_by is not supported for CSV.*choose JSON/chat output"):
        apply_projection_plan(
            bundle,
            FlowOutputProjectionPlan(
                format="csv",
                row_source="object",
                group_by=["artifact.adapter_key"],
            ),
        )


def test_step_level_evidence_and_validation_metadata_are_projectable_without_payload_records():
    step = _completed_domain_step()
    for obj in step["candidate"].payload_json["extracted_objects"]:
        obj.pop("evidence", None)
        obj.pop("validation_findings", None)
    step["evidence_records"] = [
        {
            "evidence_record_id": "step-ev-1",
            "verified_quote": "Runtime captured quote.",
            "source": "runtime",
        }
    ]
    step["validation_group_results"] = {
        "groups": [
            {
                "group_id": "identity",
                "validator_binding_id": "gene_identity",
                "status": "resolved",
                "curator_message": "Runtime validator resolved the gene.",
            }
        ]
    }
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Projection Flow",
    )

    evidence = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="json",
            row_source="evidence",
            columns=[
                FlowOutputColumnSpec(
                    key="object_id",
                    field_ref="object.object_id",
                ),
                FlowOutputColumnSpec(
                    key="quote",
                    field_ref="evidence.verified_quote",
                ),
            ],
            missing_value="",
        ),
    )
    validation = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="json",
            row_source="validation_finding",
            columns=[
                FlowOutputColumnSpec(
                    key="status",
                    field_ref="validation.status",
                ),
                FlowOutputColumnSpec(
                    key="message",
                    field_ref="validation.message",
                ),
                FlowOutputColumnSpec(
                    key="validator",
                    field_ref="validation.validator",
                ),
            ],
        ),
    )

    assert evidence.rows == [{"object_id": "", "quote": "Runtime captured quote."}]
    assert validation.rows == [
        {
            "status": "resolved",
            "message": "Runtime validator resolved the gene.",
            "validator": "gene_identity",
        }
    ]


def test_step_level_metadata_uses_explicit_object_refs_without_guessing():
    step = _completed_domain_step()
    for obj in step["candidate"].payload_json["extracted_objects"]:
        obj.pop("evidence", None)
        obj.pop("validation_findings", None)
    step["evidence_records"] = [
        {
            "evidence_record_id": "step-ev-associated",
            "object_ref": "gene-2",
            "verified_quote": "Explicitly associated quote.",
        },
        {
            "evidence_record_id": "step-ev-unassociated",
            "verified_quote": "Unassociated quote.",
        },
    ]
    step["validation_findings"] = [
        {
            "finding_id": "step-vf-associated",
            "object_id": "gene-1",
            "status": "resolved",
        },
        {
            "finding_id": "step-vf-unassociated",
            "status": "needs_review",
        },
    ]
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Projection Flow",
    )

    evidence = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="json",
            row_source="evidence",
            sort=[FlowOutputSortSpec(field_ref="evidence.evidence_record_id")],
            columns=[
                FlowOutputColumnSpec(key="id", field_ref="evidence.evidence_record_id"),
                FlowOutputColumnSpec(key="object_id", field_ref="object.object_id"),
            ],
        ),
    )
    validation = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="json",
            row_source="validation_finding",
            sort=[FlowOutputSortSpec(field_ref="validation.finding_id")],
            columns=[
                FlowOutputColumnSpec(key="id", field_ref="validation.finding_id"),
                FlowOutputColumnSpec(key="object_id", field_ref="object.object_id"),
            ],
        ),
    )

    assert evidence.rows == [
        {"id": "step-ev-associated", "object_id": "gene-2"},
        {"id": "step-ev-unassociated", "object_id": ""},
    ]
    assert validation.rows == [
        {"id": "step-vf-associated", "object_id": "gene-1"},
        {"id": "step-vf-unassociated", "object_id": ""},
    ]
    assert "empty object refs" in " ".join(bundle.warnings)


def test_step_level_evidence_count_is_available_without_changing_default_columns():
    step = _completed_domain_step()
    step["evidence_count"] = 7
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Projection Flow",
        output_format="tsv",
    )

    result = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="csv",
            row_source="artifact",
            columns=[
                FlowOutputColumnSpec(
                    key="evidence_count",
                    field_ref="artifact.evidence_count",
                )
            ],
        ),
    )
    default_result = apply_projection_plan(
        bundle,
        default_projection_plan(bundle, output_format="tsv"),
    )

    assert result.rows == [{"evidence_count": 7}]
    assert "evidence_count" not in default_result.rows[0]


def test_step_level_evidence_deduplicates_embedded_records_by_id():
    step = _completed_domain_step()
    step["evidence_records"] = [
        {
            "evidence_record_id": "ev-1",
            "verified_quote": "Duplicate runtime copy.",
            "source": "runtime",
        },
        {
            "evidence_record_id": "ev-2",
            "verified_quote": "Runtime-only quote.",
            "source": "runtime",
        },
    ]
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Projection Flow",
    )

    result = apply_projection_plan(
        bundle,
        FlowOutputProjectionPlan(
            format="json",
            row_source="evidence",
            columns=[
                FlowOutputColumnSpec(
                    key="evidence_id",
                    field_ref="evidence.evidence_record_id",
                ),
                FlowOutputColumnSpec(
                    key="quote",
                    field_ref="evidence.verified_quote",
                ),
            ],
        ),
    )

    assert result.rows == [
        {"evidence_id": "ev-1", "quote": "BRCA1 was found."},
        {"evidence_id": "ev-2", "quote": "Runtime-only quote."},
    ]


def test_planner_inventory_and_preview_bound_long_values():
    long_text = "A" * 1000
    step = _completed_domain_step()
    step["candidate"].payload_json["extracted_objects"][0]["payload"]["long_note"] = long_text
    step["candidate"].payload_json["extracted_objects"][0]["evidence_record_ids"] = list(range(20))
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Projection Flow",
    )

    inventory = inspect_output_artifacts(bundle)
    encoded_inventory = str(inventory)
    assert long_text not in encoded_inventory
    assert "truncated" in encoded_inventory

    preview = preview_output_projection(
        bundle,
        FlowOutputProjectionPlan(
            format="csv",
            row_source="object",
            columns=[
                FlowOutputColumnSpec(
                    key="long_note",
                    field_ref="object.payload.long_note",
                ),
                FlowOutputColumnSpec(
                    key="large_list",
                    field_ref="object.evidence_record_ids",
                ),
            ],
        ),
        limit=1,
    )

    assert preview.status == "ok"
    assert preview.total_count == 2
    assert len(preview.preview_rows) == 1
    encoded_preview = str(preview.preview_rows)
    assert long_text not in encoded_preview
    assert "truncated" in encoded_preview
    assert len(encoded_preview) < 2500


def test_projection_preview_depth_uses_env_config(monkeypatch):
    row = {
        "nested": {
            "level1": {
                "level2": {
                    "level3": {
                        "level4": {
                            "leaf": "deep value",
                        },
                    },
                },
            },
        },
    }

    monkeypatch.delenv("FLOW_OUTPUT_PROJECTION_PREVIEW_MAX_DEPTH", raising=False)
    default_row = output_projection_module._bounded_projection_row(row)

    assert default_row["nested"]["level1"]["level2"]["level3"] == {
        "level4": "[truncated:depth]",
    }

    monkeypatch.setenv("FLOW_OUTPUT_PROJECTION_PREVIEW_MAX_DEPTH", "2")
    env_row = output_projection_module._bounded_projection_row(row)

    assert env_row["nested"]["level1"] == {
        "level2": "[truncated:depth]",
    }


def test_overlarge_max_rows_is_rejected():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_completed_domain_step()],
        flow_name="Projection Flow",
    )

    with pytest.raises(ValueError, match="max_rows"):
        apply_projection_plan(
            bundle,
            FlowOutputProjectionPlan(
                format="csv",
                row_source="object",
                max_rows=10_001,
            ),
        )


def test_legacy_items_payload_is_not_mapped_into_object_or_evidence_rows():
    step = {
        "step": 1,
        "agent_id": "gene",
        "agent_name": "Gene Specialist",
        "candidate": SimpleNamespace(
            agent_key="gene",
            adapter_key="gene",
            candidate_count=1,
            payload_json={
                "items": [
                    {
                        "label": "APOE",
                        "status": "candidate",
                        "entity_type": "gene",
                        "evidence": [
                            {
                                "evidence_record_id": "legacy-ev-1",
                                "verified_quote": "APOE evidence.",
                            }
                        ],
                    }
                ],
                "run_summary": {"candidate_count": 1},
            },
        ),
    }
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Legacy Projection Flow",
    )

    assert bundle.artifacts[0].artifact_shape == "non_structured"
    assert bundle.rows_for_source("object") == []
    assert bundle.rows_for_source("evidence") == []
    assert any("No canonical curation object rows" in warning for warning in bundle.warnings)


@pytest.mark.parametrize(
    (
        "schema_name",
        "validator_agent_id",
        "schema_fields",
        "output_format",
        "expected_id",
    ),
    [
        (
            "AlleleResultEnvelope",
            "allele_validation",
            {
                "allele_candidates": [
                    {
                        "allele_id": "MGI:3689906",
                        "symbol": "Pax6<Sey>",
                        "species": "Mus musculus",
                    }
                ]
            },
            "csv",
            "MGI:3689906",
        ),
        (
            "GeneResultEnvelope",
            "gene_validation",
            {
                "gene_candidates": [
                    {
                        "gene_id": "HGNC:11998",
                        "symbol": "TP53",
                    }
                ]
            },
            "csv",
            "HGNC:11998",
        ),
        (
            "ChemicalValidationResult",
            "chemical_validation",
            {
                "candidates": [
                    {
                        "value": "CHEM:0001",
                        "label": "candidate chemical",
                    }
                ]
            },
            "csv",
            "CHEM:0001",
        ),
        (
            "ControlledVocabularyValidationResult",
            "controlled_vocabulary_validation",
            {
                "controlled_vocabulary_candidates": [
                    {
                        "internal_id": 42,
                        "vocabulary": "demo vocabulary",
                        "term_name": "demo term",
                        "obsolete": False,
                    }
                ]
            },
            "csv",
            "42",
        ),
        (
            "DataProviderValidationResult",
            "data_provider_validation",
            {
                "data_provider_candidates": [
                    {
                        "abbreviation": "FB",
                        "taxon_id": "NCBITaxon:7227",
                    }
                ]
            },
            "csv",
            "FB",
        ),
        (
            "ExperimentalConditionValidationResult",
            "experimental_condition_validation",
            {
                "normalized_components": [
                    {
                        "component_type": "condition_class",
                    }
                ]
            },
            "csv",
            "condition_class",
        ),
        (
            "GOTermResultEnvelope",
            "gene_ontology_lookup",
            {
                "results": [
                    {
                        "go_id": "GO:0003677",
                        "name": "DNA binding",
                        "aspect": "molecular_function",
                    }
                ],
                "query_summary": "Resolved one GO term.",
                "not_found": [],
            },
            "json",
            "GO:0003677",
        ),
        (
            "GOAnnotationsResult",
            "go_annotations_lookup",
            {
                "gene_id": "WB:WBGene00000898",
                "gene_symbol": "daf-16",
                "annotations": [
                    {
                        "gene_product_id": "WB:WBGene00000898",
                        "go_id": "GO:0008286",
                        "go_name": "insulin receptor signaling pathway",
                        "aspect": "BP",
                        "evidence_code": "IMP",
                        "eco_id": "ECO:0000315",
                        "evidence_label": "mutant phenotype evidence",
                        "references": ["PMID:12345678"],
                        "relation": {
                            "id": "RO:0002331",
                            "label": "involved in",
                        },
                        "with_from": [],
                        "qualifiers": ["not"],
                        "negated": True,
                        "providers": ["WB"],
                        "product_type": "gene",
                        "provenance": {
                            "source": "Gene Ontology Consortium API",
                            "source_url": "https://api.geneontology.org/api/bioentity/gene/WB:WBGene00000898/function",
                            "source_record_id": "record-1",
                        },
                    }
                ],
                "source": "Gene Ontology Consortium API",
                "source_url": "https://api.geneontology.org/api/bioentity/gene/WB:WBGene00000898/function",
            },
            "csv",
            "GO:0008286",
        ),
        (
            "AgmValidationResult",
            "agm_validation",
            {
                "agm_candidates": [
                    {
                        "agm_id": "AGM:0001",
                        "label": "model one",
                    }
                ]
            },
            "csv",
            "AGM:0001",
        ),
        (
            "OntologyTermValidationResult",
            "ontology_term_validation",
            {
                "ontology_term_candidates": [
                    {
                        "curie": "TERM:0001",
                        "label": "neutral term",
                    }
                ]
            },
            "json",
            "TERM:0001",
        ),
    ],
)
def test_real_typed_validator_results_build_nonempty_file_bundles(
    schema_name,
    validator_agent_id,
    schema_fields,
    output_format,
    expected_id,
):
    schema = schema_discovery.discover_agent_schemas(force_reload=True)[schema_name]
    payload = schema.model_validate(
        _typed_validator_result_payload(
            agent_id=validator_agent_id,
            **schema_fields,
        )
    ).model_dump(mode="json")
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[
            {
                "step": 1,
                "agent_id": "typed_validator",
                "agent_name": schema_name,
                "output": json.dumps(payload),
            }
        ],
        flow_name="Typed validator output",
        output_format=output_format,
    )

    assert len(bundle.artifacts) == 1
    assert bundle.artifacts[0].artifact_shape == "structured_result"
    assert bundle.default_row_source == "object"
    assert bundle.rows_for_source("object")
    assert bundle.rows_for_source("object")[0]["object.object_id"] == expected_id

    plan = default_projection_plan(bundle, output_format=output_format)
    result = apply_projection_plan(bundle, plan)

    assert result.rows


def test_typed_go_annotations_inherit_gene_identity_into_each_object_row():
    payload = _typed_validator_result_payload(
        agent_id="go_annotations_lookup",
        gene_id="WB:WBGene00000898",
        gene_symbol="daf-16",
        annotations=[{"go_id": "GO:0008286", "go_name": "signaling"}],
    )
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[{"step": 1, "agent_id": "go_annotations", "output": payload}],
        flow_name="GO annotations",
        output_format="csv",
    )

    row = bundle.rows_for_source("object")[0]
    # Every declared label field reads; one never stands in for another (ALL-1283).
    assert row["object.label"] == "signaling; daf-16"
    assert row["object.payload.gene_id"] == "WB:WBGene00000898"
    assert row["object.payload.gene_symbol"] == "daf-16"


def test_validator_like_payload_with_legacy_items_remains_non_structured():
    payload = _typed_validator_result_payload(
        agent_id="allele_validation",
        items=[{"id": "legacy-row"}],
    )
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[{"step": 1, "agent_id": "custom", "output": payload}],
        flow_name="Rejected legacy rows",
        output_format="csv",
    )

    assert bundle.artifacts == []
    assert bundle.rows_for_source("object") == []




def test_typed_validator_row_without_declared_identity_fails_loudly():
    payload = _typed_validator_result_payload(
        agent_id="go_annotations_lookup",
        gene_id="WB:WBGene00000898",
        gene_symbol="daf-16",
        annotations=[{"go_id": "", "go_name": "invalid identity"}],
    )

    with pytest.raises(
        ValueError,
        match="does not provide any declared identity field: go_id",
    ):
        build_flow_output_artifact_bundle(
            completed_steps=[
                {"step": 1, "agent_id": "go_annotations", "output": payload}
            ],
            flow_name="Missing validator identity",
            output_format="csv",
        )


def test_typed_validator_result_with_unknown_package_agent_fails_loudly():
    payload = _typed_validator_result_payload(
        package_id="org.missing",
        agent_id="missing_validation",
    )

    with pytest.raises(
        ValueError,
        match="Unknown package-scoped validator agent "
        "'org.missing:missing_validation'",
    ):
        build_flow_output_artifact_bundle(
            completed_steps=[
                {"step": 1, "agent_id": "custom", "output": payload}
            ],
            flow_name="Unknown validator",
            output_format="csv",
        )


def test_nested_step_finding_reference_preserves_identity_and_review_status():
    step = _completed_domain_step()
    payload = step["candidate"].payload_json
    finding = {
        "finding_id": "open-stage", "status": "open", "code": "selector_missing_field",
        "field_ref": {"field_path": "stage", "object_ref": {
            "object_type": "Gene", "object_id": "gene-2",
        }},
    }
    payload["validation_findings"] = [finding]
    for obj in payload["extracted_objects"]:
        obj["status"] = "validated"
    step["validation_findings"] = [finding]
    bundle = build_flow_output_artifact_bundle(completed_steps=[step], flow_name="Review")
    target = next(row for row in bundle.rows_for_source("object") if row["object.object_id"] == "gene-2")
    assert target["object.status"] == "needs_review"
    assert target["object.validation_status"] == "needs_review"
    assert not any("unique output object" in warning for warning in bundle.warnings)
    assert all(obj["status"] == "validated" for obj in payload["extracted_objects"])


def test_reference_matching_is_typed_and_does_not_guess_ambiguous_rows():
    from src.lib.flows.output_projection import _matching_object_row_for_record

    rows = [
        {"object.object_type": "Gene", "object.pending_ref_id": "same"},
        {"object.object_type": "Allele", "object.pending_ref_id": "same"},
    ]
    finding = {"field_ref": {"object_ref": {
        "object_type": "Allele", "pending_ref_id": "same",
    }}}
    assert _matching_object_row_for_record(finding, rows) is rows[1]
    assert _matching_object_row_for_record({"pending_ref_id": "same"}, rows) is None
    assert _matching_object_row_for_record(finding, [rows[1], dict(rows[1])]) is None
    assert _matching_object_row_for_record({"status": "skipped"}, rows) is None


def test_raw_result_list_remains_non_structured():
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[
            {
                "step": 1,
                "agent_id": "custom",
                "output": json.dumps([{"go_id": "GO:0003677"}]),
            }
        ],
        flow_name="Rejected raw list",
        output_format="csv",
    )

    assert bundle.artifacts == []
    assert bundle.rows_for_source("object") == []


def test_canonical_validation_review_retains_candidates_and_field_identity():
    step = _completed_domain_step()
    payload = step['candidate'].payload_json
    candidates = [{'value': 'TEST:ALLELE1', 'label': 'candidate one'},
                  {'value': 'TEST:ALLELE2', 'label': 'candidate two'}]
    attempts = [{'method': 'search_alleles_bulk', 'lookup_status': 'ambiguous', 'candidate_count': 26}]
    target = {'object_id': 'gene-2', 'field_path': 'attributes.identity', 'object_type': 'Gene'}
    payload['validation_findings'] = [{
        'finding_id': 'canonical-ambiguous', 'status': 'open',
        'message': 'Two possible matches require review.',
        'field_ref': {'field_path': 'attributes.identity', 'object_ref': {'object_type': 'Gene', 'object_id': 'gene-2'}},
        'details': {'candidate_matches': candidates, 'lookup_attempts': attempts,
                    'execution_receipt': {'must_not_export': 'internal receipt'},
                    'validation_result': {'request_id': 'request-2', 'target': target,
                        'validator_binding_id': 'allele_identity', 'candidate_count': 2,
                        'resolved_values': {}, 'missing_expected_fields': ['curie']}}
    }]
    bundle = build_flow_output_artifact_bundle(completed_steps=[step], flow_name='Review')
    rows = bundle.artifacts[0].rows_by_source['validation_finding']
    row = next(r for r in rows if r['validation.finding_id'] == 'canonical-ambiguous')
    assert row['validation.candidate_matches'] == candidates
    assert row['validation.lookup_attempts'] == attempts
    assert row['validation.target'] == target
    assert row['validation.field_path'] == 'attributes.identity'
    assert row['object.object_id'] == 'gene-2'
    assert row['validation.validator'] == 'allele_identity'
    assert row['validation.resolved_values'] == {}
    assert row['validation.missing_expected_fields'] == ['curie']
    assert 'must_not_export' not in json.dumps(row)
    exported = apply_projection_plan(bundle, FlowOutputProjectionPlan(
        format='json', row_source='validation_finding',
        columns=[FlowOutputColumnSpec(key='candidates', field_ref='validation.candidate_matches')],
    ))
    assert any(r['candidates'] == candidates for r in exported.rows)


def test_payload_refs_on_a_resolvable_root_read_the_legacy_rule():
    """Gate: an object.payload column on an unverified legacy gene shows no unverified id."""

    def gene_step(payload, metadata):
        step = _completed_domain_step()
        candidate = step["candidate"]
        candidate.payload_json = {
            "domain_pack_id": "gene",
            "envelope_id": "env-gene-legacy",
            "extracted_objects": [{
                "object_type": "gene_mention_evidence", "object_id": "gene-legacy-1", "status": "validated",
                "payload": payload, "metadata": metadata,
            }],
        }
        return step

    legacy = {"mention": "Appl", "primary_external_id": "FB:FBgn0000108", "gene_symbol": "Appl",
              "taxon": "NCBITaxon:7227"}
    plan = FlowOutputProjectionPlan(
        format="csv", row_source="object",
        columns=[
            FlowOutputColumnSpec(key="id", header="ID", field_ref="object.payload.primary_external_id"),
            FlowOutputColumnSpec(key="wording", header="Wording", field_ref="object.payload.mention"),
        ],
    )

    def rows(metadata):
        bundle = build_flow_output_artifact_bundle(
            completed_steps=[gene_step(dict(legacy), metadata)], flow_name="Legacy Flow", output_format="csv",
        )
        return apply_projection_plan(bundle, plan).rows

    # The paper wording reads as the legacy rule reads it, as an object.pack column would.
    assert rows({}) == [{"id": "", "wording": "Appl (legacy, unverified)"}]
    covered = {"validator_resolved_value_materialization": [
        {"materialized_field_paths": ["primary_external_id", "gene_symbol", "taxon"]}]}
    assert rows(covered) == [{"id": "FB:FBgn0000108", "wording": "Appl"}]

def test_statement_evidence_join_preserves_multiple_quotes_and_missing_ambiguous_links():
    items = [
        {"object_type": "Expression", "pending_ref_id": "a", "evidence_record_ids": ["e1", "e2", "missing"]},
        {"object_type": "Expression", "pending_ref_id": "b", "evidence_record_ids": ["e2", "conflict"]},
        {"object_type": "Expression", "pending_ref_id": "c", "evidence_record_ids": []},
    ]
    first = {"evidence_record_id": "e1", "verified_quote": "β is absent here.", "page": 3, "chunk_id": "chunk1"}
    second = {"evidence_record_id": "e2", "verified_quote": "β is present there.", "page": 7, "section": "Results"}
    payload = {"metadata": {"evidence_records": [first, second, first.copy(),
               {"evidence_record_id": "conflict", "verified_quote": "A"},
               {"evidence_record_id": "conflict", "verified_quote": "B"}]}}
    rows = [{}, {}, {}]
    output_projection_module._attach_source_linked_evidence(rows, items, payload)
    assert rows[0]["object.supporting_evidence"] == [first, second]
    assert rows[1]["object.supporting_evidence"] == [second]
    assert rows[2]["object.supporting_evidence"] == []
    assert rows[0]["object.evidence_link_issues"] == [{"evidence_record_id": "missing", "status": "missing"}]
    assert rows[1]["object.evidence_link_issues"] == [{"evidence_record_id": "conflict", "status": "ambiguous"}]
    # No cross-artifact lookup or label-based association.
    other = [{}]
    output_projection_module._attach_source_linked_evidence(other, items[:1], {})
    assert other[0]["object.supporting_evidence"] == []


@pytest.mark.parametrize("selection_mode", ["guided", "selected_fields"])
def test_expression_statements_with_source_evidence_reach_final_chat(selection_mode, monkeypatch):
    from src.lib.flows.output_projection import finalize_output_projection, render_chat_projection

    step = _completed_domain_source_step(
        step=1, agent_id="gene_expression", adapter_key="agr.alliance.gene_expression",
        object_type="GeneExpressionAnnotation", object_id="statement-1",
        payload={"rationale": "β expression was absent in the tested tissue."},
    )
    step["node_id"] = "expression"
    payload = step["candidate"].payload_json
    payload["extracted_objects"][0]["evidence_record_ids"] = ["e1", "e2"]
    payload["extracted_objects"].append({
        "object_type": "GeneExpressionAnnotation", "object_id": "statement-2", "status": "candidate",
        "payload": {"rationale": "β expression was present in another tissue."}, "evidence_record_ids": ["e3", "not-saved"],
    })
    payload["metadata"] = {"evidence_records": [
        {"evidence_record_id": "e1", "verified_quote": "No signal was detected.", "page": 3},
        {"evidence_record_id": "e2", "verified_quote": "Negative tissue control.", "section": "Results"},
        {"evidence_record_id": "e3", "verified_quote": "Signal was detected elsewhere.", "page": 4},
    ]}
    bundle = build_flow_output_artifact_bundle(completed_steps=[step], flow_name="Expression", output_format="chat")
    artifact = bundle.artifacts[0]
    assert "object.supporting_evidence" in {field.ref for field in artifact.declared_fields}
    plan = FlowOutputProjectionPlan.model_validate({
        "format": "csv" if selection_mode == "selected_fields" else "chat", "row_source": "object", "row_strategy": "wide_union", "selection_mode": selection_mode,
        "selected_sources": [{"node_id": "expression", "schema_fingerprint": artifact.export_schema_fingerprint}]
        if selection_mode == "selected_fields" else [],
        "columns": [
            {"key": "statement", "header": "Expression statement", "field_ref": "object.pack.GeneExpressionAnnotation.rationale", "source_node_id": "expression"},
            {"key": "evidence", "header": "Supporting evidence", "field_ref": "object.supporting_evidence", "source_node_id": "expression"},
            {"key": "issues", "header": "Evidence link issues", "field_ref": "object.evidence_link_issues", "source_node_id": "expression"},
        ],
    })
    # These layout tests provide an explicitly published source. Persistence and
    # authorization are exercised by the selected-value integration suite.
    bundle.authorization_user_id = "curator"
    for source in bundle.artifacts:
        source.review_session_id = "chat"
        source.selected_projection = {"fact_id": "reviewed-layout-fixture"}
    monkeypatch.setattr("src.lib.validation_history.projection.read_published_projection",
                        lambda *args, **kwargs: (SimpleNamespace(metadata={}, extracted_objects=[]), {"ready": True}))
    projection = finalize_output_projection(bundle, plan)
    assert projection.total_count == 2
    assert "No signal" in json.dumps(projection.rows[0]["evidence"])
    assert "Signal was detected elsewhere" not in json.dumps(projection.rows[0]["evidence"])
    assert "not-saved" in json.dumps(projection.rows[1]["issues"])
    rendered = render_chat_projection(rows=projection.rows, columns=projection.columns, layout="table", total_count=projection.total_count, truncated=False)
    assert "No signal was detected." in rendered
    assert "Negative tissue control." in rendered
    assert "Signal was detected elsewhere." in rendered
    assert "not-saved" in rendered


def test_final_export_requires_review_only_for_selected_sources(monkeypatch):
    from src.lib.flows.output_projection import FlowOutputArtifact, FlowOutputArtifactBundle, finalize_output_projection
    from src.lib.validation_history.store import HistoryConflict
    bundle = FlowOutputArtifactBundle(flow_name="review", authorization_user_id="owner", artifacts=[
        FlowOutputArtifact(node_id="selected", source_key="selected", is_canonical_curation_data=True,
            review_session_id="session", selected_projection={"fact_id": "accepted"},
            rows_by_source={"object": [{"artifact.source_key": "selected", "object.name": "A"}]}),
        FlowOutputArtifact(node_id="pending", source_key="pending", is_canonical_curation_data=True),
    ])
    plan = FlowOutputProjectionPlan(format="csv", row_source="object", source_keys=["selected"],
        columns=[{"key": "name", "field_ref": "object.name"}])
    reads = []
    def read(scope, reference, **kwargs):
        reads.append((scope, reference, kwargs))
        return SimpleNamespace(metadata={}, extracted_objects=[]), {"ready": True}
    monkeypatch.setattr("src.lib.validation_history.projection.read_published_projection", read)
    projected = finalize_output_projection(bundle, plan)
    assert projected.rows == [{"name": "A"}]
    assert projected.selection_manifests == [{"fact_id": "accepted"}]
    # Exports accept a finished flow run's set-aside records (ALL-1561).
    assert len(reads) == 1 and reads[0][2] == {"finalized": True, "set_aside_ok": True}
    plan.source_keys = ["pending"]
    with pytest.raises(HistoryConflict, match="explicit review"):
        finalize_output_projection(bundle, plan)
    plan.source_keys = ["selected"]
    bundle.authorization_user_id = None
    with pytest.raises(HistoryConflict, match="authenticated"):
        finalize_output_projection(bundle, plan)


def test_stale_selected_artifact_exposes_pending_without_leaking_old_rows(monkeypatch):
    from src.lib.validation_history.store import SelectionNotReady
    step = _completed_domain_step()
    step["node_id"] = "pending-node"
    step["candidate"].payload_json["metadata"] = {
        "validation_history": {"artifact_id": "artifact", "session_id": "session"},
        "selected_projection": {"fact_id": "old"},
    }
    monkeypatch.setattr("src.lib.validation_history.projection.latest_publication_reference", lambda *args: {"fact_id": "old"})
    def pending(*args, **kwargs):
        raise SelectionNotReady("Published projection is no longer current")
    monkeypatch.setattr("src.lib.validation_history.projection.read_current_projection_with_reasons", pending)
    artifact = output_projection_module._build_artifact_from_step(step, user_id="owner")
    assert artifact.is_canonical_curation_data
    assert artifact.node_id == "pending-node"
    assert artifact.selected_projection is None
    assert not artifact.rows_by_source
    assert "await publication" in artifact.warnings[0]


def test_all_retired_is_explicit_complete_empty_only_from_verified_manifest(monkeypatch):
    from src.lib.flows.output_projection import FlowOutputArtifact, FlowOutputArtifactBundle, finalize_output_projection
    from src.lib.openai_agents.tools.output_formatter_tools import _is_intentional_empty_projection
    bundle = FlowOutputArtifactBundle(flow_name="review", authorization_user_id="owner", artifacts=[
        FlowOutputArtifact(node_id="selected", source_key="selected", is_canonical_curation_data=True,
            review_session_id="session", selected_projection={"fact_id": "accepted"}, rows_by_source={"object": []})])
    plan = FlowOutputProjectionPlan(format="csv", row_source="object", source_keys=["selected"],
        columns=[{"key": "name", "field_ref": "object.name"}])
    from types import SimpleNamespace
    metadata = {"record_counts": {"active": 0, "retired": 3, "pending": 0}}
    monkeypatch.setattr("src.lib.validation_history.projection.read_published_projection",
                        lambda *args, **kwargs: (SimpleNamespace(metadata=metadata, extracted_objects=[]), {"ready": True}))
    result = finalize_output_projection(bundle, plan)
    assert result.rows == [] and result.total_count == 0
    assert result.empty_reason == "all_records_retired"
    assert _is_intentional_empty_projection(result)
    monkeypatch.setattr("src.lib.validation_history.projection.read_published_projection",
        lambda *args, **kwargs: (SimpleNamespace(metadata=metadata, extracted_objects=[object()]), {"ready": True}))
    bundle.artifacts[0].rows_by_source["object"] = [{"artifact.source_key": "selected", "object.name": "Derived"}]
    assert finalize_output_projection(bundle, plan).rows == [{"name": "Derived"}]
    bundle.artifacts[0].rows_by_source["object"] = []
    bundle.artifacts[0].record_counts = {"active": 0, "retired": 3, "pending": 0}
    metadata["record_counts"] = {"active": 0, "retired": 0, "pending": 0}
    with pytest.raises(ValueError, match="no canonical object rows"):
        finalize_output_projection(bundle, plan)
    bundle.artifacts[0].rows_by_source["evidence"] = [
        {"artifact.source_key": "selected", "evidence.quote": "Retained quote"}
    ]
    evidence_plan = FlowOutputProjectionPlan(
        format="csv",
        row_source="evidence",
        columns=[{"key": "quote", "header": "Quote", "field_ref": "evidence.quote"}],
    )
    verified_non_retired = finalize_output_projection(bundle, evidence_plan)
    assert verified_non_retired.empty_reason is None
    assert verified_non_retired.rows == [{"quote": "Retained quote"}]


@pytest.mark.parametrize(
    ("row_source", "field_ref"),
    [
        ("object", "object.name"),
        ("evidence", "evidence.quote"),
        ("validation_finding", "validation.message"),
        ("artifact", "artifact.source_key"),
    ],
)
def test_all_retired_preview_and_finalization_agree_across_row_sources(
    monkeypatch, row_source, field_ref
):
    from src.lib.flows.output_projection import (
        FlowOutputArtifact,
        FlowOutputArtifactBundle,
        finalize_output_projection,
        validate_projection_plan,
    )

    counts = {"active": 0, "retired": 2, "pending": 0}
    bundle = FlowOutputArtifactBundle(
        flow_name="review",
        authorization_user_id="owner",
        default_row_source="object",
        warnings=["Upstream note"],
        artifacts=[
            FlowOutputArtifact(
                node_id="selected",
                source_key="selected",
                is_canonical_curation_data=True,
                review_session_id="session",
                selected_projection={"fact_id": "accepted"},
                record_counts=counts,
                rows_by_source={
                    "artifact": [{"artifact.source_key": "selected", "artifact.step": 1}],
                    "object": [],
                    "evidence": [
                        {
                            "artifact.source_key": "selected",
                            "evidence.evidence_record_id": "ev-1",
                            "evidence.quote": "Retained quote",
                        }
                    ],
                    "validation_finding": [
                        {
                            "artifact.source_key": "selected",
                            "validation.finding_id": "f-1",
                            "validation.message": "Retained finding",
                        }
                    ],
                },
            )
        ],
    )
    monkeypatch.setattr(
        "src.lib.validation_history.projection.read_published_projection",
        lambda *args, **kwargs: (
            SimpleNamespace(metadata={"record_counts": counts}, extracted_objects=[]),
            {"ready": True},
        ),
    )
    plan = FlowOutputProjectionPlan(
        format="csv",
        row_source=row_source,
        columns=[FlowOutputColumnSpec(key="col", header="Configured Header", field_ref=field_ref)],
    )

    errors, warnings, columns = validate_projection_plan(bundle, plan)
    assert errors == []
    assert warnings == ["Upstream note"]
    assert columns == plan.columns

    preview = preview_output_projection(bundle, plan)
    assert preview.status == "ok"
    assert preview.preview_rows == []
    assert preview.total_count == 0
    assert "Upstream note" in preview.warnings

    applied = apply_projection_plan(bundle, plan)
    finalized = finalize_output_projection(bundle, plan)
    for result in (applied, finalized):
        assert result.rows == []
        assert result.total_count == 0
        assert result.columns == plan.columns
        assert result.empty_reason == "all_records_retired"
        assert result.warnings[0] == "Upstream note"
    assert finalized.warnings == applied.warnings


@pytest.mark.parametrize(
    ("plan_kwargs", "expected_error"),
    [
        (
            {
                "format": "tsv",
                "row_source": "artifact",
                "columns": [FlowOutputColumnSpec(key="src", header="Source", field_ref="artifact.source_key")],
            },
            "Artifact-summary rows cannot be used for curation TSV exports",
        ),
        (
            {
                "format": "csv",
                "row_source": "evidence",
                "source_keys": ["selected"],
                "columns": [FlowOutputColumnSpec(key="quote", header="Quote", field_ref="evidence.quote")],
            },
            "source selection is only supported with row_source='object'",
        ),
        (
            {
                "format": "csv",
                "row_source": "evidence",
                "row_strategy": "wide_union",
                "columns": [FlowOutputColumnSpec(key="quote", header="Quote", field_ref="evidence.quote")],
            },
            "row_strategy is only supported with row_source='object'",
        ),
        (
            {
                "format": "csv",
                "row_source": "evidence",
                "max_rows": -1,
                "columns": [FlowOutputColumnSpec(key="quote", header="Quote", field_ref="evidence.quote")],
            },
            "max_rows must be between 1 and",
        ),
        (
            {
                "format": "csv",
                "row_source": "evidence",
                "group_by": ["evidence.quote"],
                "columns": [FlowOutputColumnSpec(key="quote", header="Quote", field_ref="evidence.quote")],
            },
            "group_by is not supported for CSV projections",
        ),
    ],
)
def test_all_retired_rejects_structural_row_source_plan_errors(
    monkeypatch, plan_kwargs, expected_error
):
    from src.lib.flows.output_projection import (
        FlowOutputArtifact,
        FlowOutputArtifactBundle,
        finalize_output_projection,
        validate_projection_plan,
    )

    counts = {"active": 0, "retired": 2, "pending": 0}
    bundle = FlowOutputArtifactBundle(
        flow_name="review",
        authorization_user_id="owner",
        default_row_source="object",
        artifacts=[
            FlowOutputArtifact(
                node_id="selected",
                source_key="selected",
                is_canonical_curation_data=True,
                review_session_id="session",
                selected_projection={"fact_id": "accepted"},
                record_counts=counts,
                rows_by_source={
                    "artifact": [{"artifact.source_key": "selected"}],
                    "object": [],
                    "evidence": [{"artifact.source_key": "selected", "evidence.quote": "Retained quote"}],
                },
            )
        ],
    )
    monkeypatch.setattr(
        "src.lib.validation_history.projection.read_published_projection",
        lambda *args, **kwargs: (
            SimpleNamespace(metadata={"record_counts": counts}, extracted_objects=[]),
            {"ready": True},
        ),
    )
    plan = FlowOutputProjectionPlan(**plan_kwargs)

    errors, _, _ = validate_projection_plan(bundle, plan)
    assert any(expected_error in error for error in errors)

    preview = preview_output_projection(bundle, plan)
    assert preview.status == "invalid"
    assert any(expected_error in error for error in preview.errors)

    with pytest.raises(ValueError, match=expected_error):
        apply_projection_plan(bundle, plan)
    with pytest.raises(ValueError, match=expected_error):
        finalize_output_projection(bundle, plan)


def test_all_retired_rejects_missing_requested_node_in_guided_mode(monkeypatch):
    from src.lib.flows.output_projection import (
        FlowOutputArtifact,
        FlowOutputArtifactBundle,
        finalize_output_projection,
        validate_projection_plan,
    )

    counts = {"active": 0, "retired": 2, "pending": 0}
    bundle = FlowOutputArtifactBundle(
        flow_name="review",
        authorization_user_id="owner",
        default_row_source="object",
        artifacts=[
            FlowOutputArtifact(
                node_id="selected",
                source_key="selected",
                is_canonical_curation_data=True,
                review_session_id="session",
                selected_projection={"fact_id": "accepted"},
                record_counts=counts,
                rows_by_source={
                    "object": [],
                    "evidence": [{"artifact.source_key": "selected", "evidence.quote": "Retained quote"}],
                },
            )
        ],
    )
    monkeypatch.setattr(
        "src.lib.validation_history.projection.read_published_projection",
        lambda *args, **kwargs: (
            SimpleNamespace(metadata={"record_counts": counts}, extracted_objects=[]),
            {"ready": True},
        ),
    )
    plan = FlowOutputProjectionPlan(
        format="csv",
        row_source="evidence",
        selected_sources=[{"node_id": "missing-node", "schema_fingerprint": "fp"}],
        columns=[FlowOutputColumnSpec(key="quote", header="Quote", field_ref="evidence.quote")],
    )

    errors, _, _ = validate_projection_plan(bundle, plan)
    assert any("Requested source is unavailable" in error for error in errors)
    preview = preview_output_projection(bundle, plan)
    assert preview.status == "invalid"
    assert any("Requested source is unavailable" in error for error in preview.errors)
    with pytest.raises(ValueError, match="Requested source is unavailable"):
        apply_projection_plan(bundle, plan)
    with pytest.raises(ValueError, match="Requested source is unavailable"):
        finalize_output_projection(bundle, plan)


def test_mixed_retired_and_active_bundle_is_not_all_retired(monkeypatch):
    from src.lib.flows.output_projection import (
        FlowOutputArtifact,
        FlowOutputArtifactBundle,
        finalize_output_projection,
    )

    retired_counts = {"active": 0, "retired": 2, "pending": 0}
    active_counts = {"active": 1, "retired": 0, "pending": 0}
    bundle = FlowOutputArtifactBundle(
        flow_name="mixed",
        authorization_user_id="owner",
        default_row_source="object",
        artifacts=[
            FlowOutputArtifact(
                node_id="retired-node",
                source_key="retired",
                is_canonical_curation_data=True,
                review_session_id="session",
                selected_projection={"fact_id": "pub-retired"},
                record_counts=retired_counts,
                rows_by_source={
                    "object": [],
                    "evidence": [
                        {
                            "artifact.source_key": "retired",
                            "evidence.evidence_record_id": "ev-retired",
                            "evidence.quote": "Retired quote",
                        }
                    ],
                },
            ),
            FlowOutputArtifact(
                node_id="active-node",
                source_key="active",
                is_canonical_curation_data=True,
                review_session_id="session",
                selected_projection={"fact_id": "pub-active"},
                record_counts=active_counts,
                rows_by_source={
                    "object": [{"artifact.source_key": "active", "object.name": "Active"}],
                    "evidence": [
                        {
                            "artifact.source_key": "active",
                            "evidence.evidence_record_id": "ev-active",
                            "evidence.quote": "Active quote",
                        }
                    ],
                },
            ),
        ],
    )

    def _read_published(_scope, reference, **_kwargs):
        if reference["fact_id"] == "pub-retired":
            return SimpleNamespace(metadata={"record_counts": retired_counts}, extracted_objects=[]), {"ready": True}
        return SimpleNamespace(metadata={"record_counts": active_counts}, extracted_objects=[object()]), {"ready": True}

    monkeypatch.setattr("src.lib.validation_history.projection.read_published_projection", _read_published)
    plan = FlowOutputProjectionPlan(
        format="csv",
        row_source="evidence",
        columns=[FlowOutputColumnSpec(key="quote", header="Quote", field_ref="evidence.quote")],
    )

    preview = preview_output_projection(bundle, plan)
    assert preview.status == "ok"
    assert preview.total_count == 2
    assert [row["quote"] for row in preview.preview_rows] == ["Retired quote", "Active quote"]

    applied = apply_projection_plan(bundle, plan)
    finalized = finalize_output_projection(bundle, plan)
    assert applied.empty_reason is None
    assert finalized.empty_reason is None
    assert applied.total_count == finalized.total_count == 2
    assert finalized.rows == applied.rows == [{"quote": "Retired quote"}, {"quote": "Active quote"}]


def test_new_flow_file_projects_old_evidence_before_renaming_columns(monkeypatch):
    step = _completed_domain_step()
    source = step["candidate"].payload_json["extracted_objects"][0]["evidence"][0]
    source["page"] = 1
    monkeypatch.setattr(output_projection_module, "owned_historical_text_papers", lambda *_: {"doc"})
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step], flow_name="Export", document_id="doc", user_id="owner",
    )
    result = apply_projection_plan(bundle, FlowOutputProjectionPlan(
        format="csv", row_source="evidence", columns=[
            FlowOutputColumnSpec(key="location", field_ref="evidence.page"),
            FlowOutputColumnSpec(key="number", field_ref="artifact.step"),
        ],
    ))
    assert result.rows == [{"location": "", "number": 1}]
    assert bundle.rows_for_source("object")[0]["object.supporting_evidence"][0]["page"] is None
    assert source["page"] == 1


def test_new_flow_file_projects_the_page_in_both_declared_gene_columns(monkeypatch):
    step = _completed_domain_step()
    result = step["candidate"].payload_json
    evidence = {"evidence_record_id": "E1", "page": 1, "verified_quote": "Original quote."}
    payload = {"mention": "Example", "evidence_record_id": "E1", "page": 1}
    result.update(extracted_objects=[{
        "object_type": "gene_mention_evidence", "object_id": "gene-1",
        "payload": payload, "evidence_record_ids": ["E1"],
    }], metadata={"evidence_records": [evidence]})
    monkeypatch.setattr(output_projection_module, "owned_historical_text_papers", lambda *_: {"doc"})
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step], flow_name="Export", document_id="doc", user_id="owner",
    )
    row, = bundle.rows_for_source("object")
    assert row["object.pack.gene_mention_evidence.page"] is None
    assert row["object.payload.page"] is None
    assert row["object.supporting_evidence"][0]["page"] is None
    assert payload["page"] == evidence["page"] == 1


def test_compound_flow_column_projects_each_evidence_record(monkeypatch):
    records = [
        {"evidence_record_id": f"E{i}", "verified_quote": f"Quote {i}.", "page": 1}
        for i in range(3)
    ]
    sources = [*records[:2], {**records[2], "file_id": "quoted-file"}]
    step = _completed_domain_source_step(
        step=1, agent_id="disease_extractor", adapter_key="agr.alliance.disease", object_type="DiseaseAnnotation",
        object_id="D1", payload={"evidence_records": records},
    )
    envelope = step["candidate"].payload_json
    envelope["metadata"] = {"evidence_records": sources}
    envelope["extracted_objects"][0]["evidence_record_ids"] = [rec["evidence_record_id"] for rec in records]
    envelope["extracted_objects"][0]["evidence"] = records
    monkeypatch.setattr(output_projection_module, "owned_historical_text_papers", lambda *_: {"doc"})

    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step], flow_name="Export", document_id="doc", user_id="owner",
    )
    row, = bundle.rows_for_source("object")
    assert row["object.pack.DiseaseAnnotation.evidence_records"] == [
        {**records[0], "page": None}, {**records[1], "page": None}, records[2],
    ]
    assert [rec["page"] for rec in row["object.supporting_evidence"]] == [None, None, 1]
    file_pages = [
        row["evidence.page"] for row in bundle.rows_for_source("evidence")
        if row["evidence.evidence_record_id"] == "E2"
    ]
    assert file_pages and all(page == 1 for page in file_pages)
    assert [rec["page"] for rec in records] == [1, 1, 1]


def test_step_level_evidence_linked_via_object_evidence_record_ids_emits_no_warning():
    step = _completed_domain_source_step(
        step=1,
        agent_id="gene_expression_topic_tag",
        adapter_key="agr.alliance.topic_entity_tag",
        object_type="topic_entity_tag",
        object_id="topic-entity-tag-1",
        payload={"topic": "ATP:0000041", "negated": False, "rationale": "Positive evidence."},
    )
    envelope = step["candidate"].payload_json
    evidence = [
        {"evidence_record_id": f"ev-{i}", "verified_quote": f"Quote {i}.", "page": i + 1}
        for i in range(1, 4)
    ]
    envelope["extracted_objects"][0]["evidence_record_ids"] = ["ev-1", "ev-2", "ev-3"]
    envelope["metadata"] = {"evidence_records": evidence}
    # Runtime attaches the same step-level evidence records without a redundant object_ref key.
    step["evidence_records"] = [dict(rec) for rec in evidence]

    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Topic Tag Flow",
        output_format="chat",
    )

    assert not any("empty object refs" in warning for warning in bundle.warnings)
    evidence_rows = bundle.rows_for_source("evidence")
    assert len(evidence_rows) == 3
    assert all(row["object.object_id"] == "topic-entity-tag-1" for row in evidence_rows)


def test_step_level_evidence_shared_across_multiple_objects_emits_no_false_warning():
    step = _completed_domain_step()
    for obj in step["candidate"].payload_json["extracted_objects"]:
        obj.pop("evidence", None)
        obj["evidence_record_ids"] = ["ev-shared"]
    step["evidence_records"] = [
        {"evidence_record_id": "ev-shared", "verified_quote": "Shared quote.", "page": 2},
    ]

    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Shared Evidence Flow",
    )

    assert not any("empty object refs" in warning for warning in bundle.warnings)
    evidence_rows = bundle.rows_for_source("evidence")
    assert len(evidence_rows) == 1
    assert evidence_rows[0]["evidence.evidence_record_id"] == "ev-shared"
    assert evidence_rows[0]["object.object_id"] == ""
