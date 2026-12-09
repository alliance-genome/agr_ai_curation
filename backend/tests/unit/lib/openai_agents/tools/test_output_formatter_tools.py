from tests.sdk_tool_context_support import tool_context
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from src.lib.flows.output_projection import (
    FlowOutputArtifactBundle,
    build_flow_output_artifact_bundle,
)
from src.lib.openai_agents.tools.output_formatter_tools import (
    build_output_formatter_tools,
)


def _completed_gene_step() -> dict:
    return {
        "step": 1,
        "extraction_result_id": "extract-gene-1",
        "agent_id": "gene_extractor",
        "agent_name": "Gene Extractor",
        "output_preview": "Extracted gene rows.",
        "candidate": SimpleNamespace(
            agent_key="gene_extractor",
            adapter_key="gene",
            candidate_count=3,
            conversation_summary="Extracted three genes.",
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
                            "score": 2,
                            "aliases": ["breast cancer 1", "brca-1"],
                            "approved": True,
                        },
                        "evidence_record_ids": ["ev-1", "ev-2"],
                    },
                    {
                        "object_type": "Gene",
                        "object_id": "gene-2",
                        "status": "needs_review",
                        "payload": {
                            "symbol": "TP53",
                            "primary_external_id": "TEST:GENE002",
                            "score": 5,
                            "aliases": [],
                            "approved": False,
                        },
                    },
                    {
                        "object_type": "Gene",
                        "object_id": "gene-3",
                        "status": "validated",
                        "payload": {
                            "symbol": "MAPK",
                            "primary_external_id": "TEST:GENE003",
                            "score": 3,
                            "aliases": ["erk"],
                            "approved": True,
                        },
                        "evidence_record_ids": ["ev-3"],
                    },
                ],
            },
        ),
    }


def _completed_generic_attribute_step() -> dict:
    return {
        "step": 1,
        "extraction_result_id": "extract-generic-1",
        "agent_id": "pdf_extraction",
        "agent_name": "General PDF Extraction Agent",
        "output_preview": "Extracted generic observations.",
        "candidate": SimpleNamespace(
            agent_key="pdf_extraction",
            adapter_key="generic",
            candidate_count=2,
            conversation_summary="Extracted two observations.",
            payload_json={
                "domain_pack_id": "generic",
                "envelope_id": "env-generic-1",
                "extracted_objects": [
                    {
                        "object_type": "generic_object",
                        "object_id": "generic-1",
                        "payload": {
                            "class_key": "generic:generic_object",
                            "label": "B cell lymphoma",
                            "semantic_class": "tumor_classification_occurrence",
                            "attributes": {
                                "Cell Type": "B cell",
                                "Tumor Classification Term": "lymphoma",
                                "Species": "Mouse",
                            },
                        },
                    },
                    {
                        "object_type": "generic_object",
                        "object_id": "generic-2",
                        "payload": {
                            "class_key": "generic:generic_object",
                            "label": "T cell lymphoma",
                            "semantic_class": "tumor_classification_occurrence",
                            "attributes": {
                                "Cell Type": "T cell",
                                "Tumor Classification Term": "T-cell lymphoma",
                                "Section": "Results",
                            },
                        },
                    },
                ],
            },
        ),
    }


def _completed_generic_attribute_step_for_result(
    extraction_result_id: str,
    *,
    label: str,
    tumor_term: str,
) -> dict:
    step = deepcopy(_completed_generic_attribute_step())
    step["extraction_result_id"] = extraction_result_id
    step["candidate"].payload_json["envelope_id"] = f"env-{extraction_result_id}"
    step["candidate"].payload_json["extracted_objects"] = [
        {
            "object_type": "generic_object",
            "object_id": f"{extraction_result_id}-object",
            "payload": {
                "class_key": "generic:generic_object",
                "label": label,
                "semantic_class": "tumor_classification_occurrence",
                "attributes": {
                    "Tumor Classification Term": tumor_term,
                    "Section": "Results",
                },
            },
        }
    ]
    return step


def _completed_generic_claim_text_only_step() -> dict:
    return {
        "step": 1,
        "extraction_result_id": "extract-generic-claim-1",
        "agent_id": "pdf_extraction",
        "agent_name": "General PDF Extraction Agent",
        "output_preview": "Extracted generic claims.",
        "candidate": SimpleNamespace(
            agent_key="pdf_extraction",
            adapter_key="generic",
            candidate_count=1,
            payload_json={
                "domain_pack_id": "generic",
                "envelope_id": "env-generic-claim-1",
                "extracted_objects": [
                    {
                        "object_type": "generic_claim",
                        "object_id": "claim-1",
                        "payload": {
                            "class_key": "generic:generic_claim",
                            "label": "Narrative claim",
                            "claim_text": "cell_type=B cell; tumor_type=lymphoma",
                        },
                    }
                ],
            },
        ),
    }


def _completed_mixed_semantic_generic_attribute_step() -> dict:
    step = _completed_generic_attribute_step()
    objects = step["candidate"].payload_json["extracted_objects"]
    objects[1]["payload"]["semantic_class"] = "experimental_condition"
    objects[1]["payload"]["attributes"] = {
        "Condition": "irradiated",
        "Section": "Methods",
    }
    return step


@pytest.fixture
def published_formatter_sources(monkeypatch):
    """Layout tests receive reviewed publications; dedicated tests cover refusal."""
    import sys
    build = build_flow_output_artifact_bundle
    def published(*args, **kwargs):
        bundle = build(*args, **kwargs)
        bundle.authorization_user_id = "curator"
        bundle.document_id = "00000000-0000-0000-0000-000000000001"
        for artifact in bundle.artifacts:
            artifact.review_session_id = "chat"
            artifact.selected_projection = {"fact_id": artifact.envelope_id}
        return bundle
    monkeypatch.setattr(sys.modules[__name__], "build_flow_output_artifact_bundle", published)
    monkeypatch.setattr("src.lib.validation_history.projection.read_published_projection",
                        lambda *args, **kwargs: (SimpleNamespace(metadata={}, extracted_objects=[]), {"ready": True}))


def _bundle() -> FlowOutputArtifactBundle:
    return build_flow_output_artifact_bundle(
        completed_steps=[_completed_gene_step()],
        flow_name="Formatter Tool Flow",
        flow_run_id="flow-run-1",
        document_id="doc-1",
        output_format="csv",
    )


def _tool_by_name(tools, name: str):
    return next(tool for tool in tools if getattr(tool, "name", "") == name)


async def _invoke(tool, payload: dict | None = None) -> dict:
    tool_ctx = tool_context(getattr(tool, "name", "tool"))
    raw = await tool.on_invoke_tool(tool_ctx, json.dumps(payload or {}))
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _tool_param_names(tool) -> set[str]:
    schema = getattr(tool, "params_json_schema", None)
    if schema is None:
        schema = getattr(tool, "parameters_json_schema", None)
    if not isinstance(schema, dict):
        return set()
    return set((schema.get("properties") or {}).keys())


@pytest.mark.asyncio
async def test_supervisor_chat_csv_from_saved_flow_and_chat_results(monkeypatch, nonhistorical_flow_papers):
    import csv
    import io

    from src.lib.openai_agents.agents import supervisor_agent
    from src.lib.openai_agents.tools.file_output_tools import _projection_content_for_file_type
    from src.lib.validation_history import projection as history
    from src.schemas.curation_workspace import CurationExtractionResultRecord
    from src.schemas.domain_envelope import DomainEnvelope

    document_id = "00000000-0000-0000-0000-000000000001"
    records = []
    publications = {}
    for kind, label in [("flow", "Flow observation"), ("chat", "Chat observation")]:
        result_id = f"{kind}-result"
        step = _completed_generic_attribute_step_for_result(result_id, label=label, tumor_term="lymphoma")
        payload = step["candidate"].payload_json
        reference = {"artifact_id": f"{kind}-artifact", "session_id": "session"}
        payload["metadata"] = {"validation_history": reference}
        publications[reference["artifact_id"]] = DomainEnvelope.model_validate(payload)
        records.append(CurationExtractionResultRecord(
            extraction_result_id=result_id, source_kind=kind, document_id=document_id,
            origin_session_id="session", user_id="curator", agent_key="pdf_extraction",
            adapter_key="generic", candidate_count=1, payload_json=payload,
            created_at="2026-01-01T00:00:00Z", flow_run_id="run" if kind == "flow" else None,
            metadata={"flow_review": reference, "flow_step_key": "extract-node"} if kind == "flow" else {},
        ))

    monkeypatch.setattr(supervisor_agent, "get_current_session_id", lambda: "session")
    monkeypatch.setattr(supervisor_agent, "_formatter_source_extraction_results", lambda **kwargs: records)
    monkeypatch.setattr(history, "latest_publication_reference", lambda scope, artifact_id: {"fact_id": artifact_id})
    monkeypatch.setattr(history, "read_current_projection_with_reasons", lambda scope, ref, **kwargs: (
        publications[ref["fact_id"]], {"ready": True}, {}, set(), set()))
    monkeypatch.setattr(history, "read_published_projection", lambda scope, ref, **kwargs: (
        publications[ref["fact_id"]], {"ready": True}))

    bundle, _, error = supervisor_agent._build_chat_formatter_bundle(user_id="curator", document_id=document_id)
    assert bundle is not None, error
    saved = []

    async def save(output_format, projection, filename_hint, formatter_agent_id):
        content = _projection_content_for_file_type(output_format=output_format, projection=projection)
        saved.append(list(csv.reader(io.StringIO(content))))
        return {"file_id": "observations"}

    tools = build_output_formatter_tools(
        bundle=bundle, output_format="csv", formatter_agent_id="csv_formatter", save_projected_output=save,
    )
    inspection = await _invoke(_tool_by_name(tools, "inspect_output_artifacts"), {"catalog_query": "artifact.node_id"})
    inventory = inspection["inventory"]
    assert inventory["source_refs"] == {
        "source_extraction_result_ids": ["chat-result", "flow-result"],
        "source_keys": ["extract-node", "extraction_result:chat-result"],
    }
    sources = inventory["generic_source_summary"]["sources"]
    assert [(source["source_ref"], source["row_count"]) for source in sources] == [
        ("chat-result", 1), ("flow-result", 1),
    ]
    for source in sources:
        assert source["all_attribute_keys"] == ["tumor_classification_term", "section"]
    assert {field["row_source"]: field["examples"] for field in inventory["field_catalog"]["entries"]} == {
        "artifact": ["extract-node"], "object": ["extract-node"],
    }

    plan = {
        "format": "csv", "row_source": "object", "source_extraction_result_ids": ["flow-result", "chat-result"],
        "columns": [{"key": key, "header": key, "field_ref": ref} for key, ref in (
            ("Result", "artifact.extraction_result_id"), ("Source", "artifact.source_key"),
            ("Node", "artifact.node_id"), ("Observation", "object.payload.label"),
        )],
    }
    receipt = await _invoke(
        _tool_by_name(tools, "finalize_and_save"),
        {"plan_json": json.dumps(plan), "requested_identifier_refs": ["artifact.extraction_result_id"]},
    )
    assert receipt["status"] == "ok", receipt
    assert saved == [[
        ["Result", "Source", "Node", "Observation"],
        ["flow-result", "extract-node", "extract-node", "Flow observation"],
        ["chat-result", "extraction_result:chat-result", "", "Chat observation"],
    ]]


@pytest.mark.asyncio
async def test_formatter_tool_suite_is_plan_only_and_structure_bound():
    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=lambda *_args: None,  # type: ignore[arg-type]
    )

    names = {getattr(tool, "name", "") for tool in tools}
    assert names == {
        "explain_formatter_capabilities",
        "inspect_output_artifacts",
        "inspect_output_rows",
        "inspect_field_values",
        "read_output_value",
        "build_default_projection_plan",
        "validate_output_projection",
        "preview_output_projection",
        "finalize_and_save",
        "formatter_cannot_complete",
    }
    assert not {"save_csv_file", "save_tsv_file", "save_json_file"} & names

    forbidden_params = {
        "content",
        "csv",
        "data",
        "data_json",
        "file_content",
        "json",
        "raw_rows",
        "records",
        "rows",
        "tsv",
    }
    for tool in tools:
        assert not (forbidden_params & _tool_param_names(tool))

    capabilities = await _invoke(_tool_by_name(tools, "explain_formatter_capabilities"))
    assert capabilities["status"] == "ok"
    assert "raw row arrays" in capabilities["invariant"]
    assert capabilities["format"] == "csv"
    assert "pair_join" in capabilities["allowed_transform_types"]
    assert "broadcasts across a list" in capabilities["transform_rules"]["pair_join"]
    # ALL-1283: outputs never choose between fields per row.
    assert "conditional" not in capabilities["allowed_transform_types"]
    assert "first_non_empty" not in capabilities["allowed_transform_types"]
    assert "conditional" not in capabilities["transform_rules"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transform",
    [
        {
            "type": "conditional",
            "field_ref": "object.status",
            "value": "validated",
            "when_true": {"type": "literal", "value": "Ready"},
            "when_false": {"type": "literal", "value": "Review"},
        },
        {"type": "first_non_empty", "field_refs": ["object.label", "object.payload.symbol"]},
    ],
)
async def test_formatter_tools_reject_per_row_field_choice_plans(transform):
    saved = []

    async def _fake_save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(projection)
        return {}

    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="tsv",
        formatter_agent_id="tsv_formatter",
        save_projected_output=_fake_save,
    )
    plan = {
        "format": "tsv",
        "row_source": "object",
        "columns": [{"key": "display", "transform": transform}],
    }

    validation = await _invoke(
        _tool_by_name(tools, "validate_output_projection"),
        {"plan_json": json.dumps(plan)},
    )
    result = await _invoke(
        _tool_by_name(tools, "finalize_and_save"),
        {"plan_json": json.dumps(plan), "filename_hint": "fallback"},
    )

    assert validation["status"] == "invalid"
    assert result["status"] == "invalid"
    assert saved == []


@pytest.mark.asyncio
async def test_inspection_reports_generic_attribute_inventory_and_claim_text_notice():
    attribute_tools = build_output_formatter_tools(
        bundle=build_flow_output_artifact_bundle(
            completed_steps=[_completed_generic_attribute_step()],
            flow_name="Generic Formatter Flow",
            output_format="csv",
        ),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=lambda *_args: None,  # type: ignore[arg-type]
    )

    inventory = await _invoke(
        _tool_by_name(attribute_tools, "inspect_output_artifacts"),
        {"example_limit": 1},
    )
    summary = inventory["inventory"]["generic_source_summary"]
    assert summary["generic_source_count"] == 1
    source = summary["sources"][0]
    assert source["source_ref"] == "extract-generic-1"
    assert source["semantic_classes"] == ["tumor_classification_occurrence"]
    assert source["all_attribute_keys"] == [
        "cell_type",
        "tumor_classification_term",
        "species",
        "section",
    ]
    assert source["shared_attribute_keys"] == [
        "cell_type",
        "tumor_classification_term",
    ]
    assert source["semantic_class_attribute_groups"] == [
        {
            "semantic_class": "tumor_classification_occurrence",
            "row_count": 2,
            "all_attribute_keys": [
                "cell_type",
                "tumor_classification_term",
                "species",
                "section",
            ],
            "shared_attribute_keys": [
                "cell_type",
                "tumor_classification_term",
            ],
            "keys_missing_from_some_objects": ["species", "section"],
        }
    ]
    assert source["notices"][0]["code"] == "generic_attribute_key_drift"

    mixed_tools = build_output_formatter_tools(
        bundle=build_flow_output_artifact_bundle(
            completed_steps=[_completed_mixed_semantic_generic_attribute_step()],
            flow_name="Mixed Semantic Generic Formatter Flow",
            output_format="csv",
        ),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=lambda *_args: None,  # type: ignore[arg-type]
    )
    mixed_inventory = await _invoke(
        _tool_by_name(mixed_tools, "inspect_output_artifacts"),
        {"example_limit": 1},
    )
    mixed_source = mixed_inventory["inventory"]["generic_source_summary"]["sources"][0]
    assert mixed_source["semantic_classes"] == [
        "tumor_classification_occurrence",
        "experimental_condition",
    ]
    assert mixed_source["semantic_class_attribute_groups"] == [
        {
            "semantic_class": "tumor_classification_occurrence",
            "row_count": 1,
            "all_attribute_keys": [
                "cell_type",
                "tumor_classification_term",
                "species",
            ],
            "shared_attribute_keys": [
                "cell_type",
                "tumor_classification_term",
                "species",
            ],
            "keys_missing_from_some_objects": [],
        },
        {
            "semantic_class": "experimental_condition",
            "row_count": 1,
            "all_attribute_keys": ["condition", "section"],
            "shared_attribute_keys": ["condition", "section"],
            "keys_missing_from_some_objects": [],
        },
    ]
    assert mixed_source["notices"] == []

    claim_tools = build_output_formatter_tools(
        bundle=build_flow_output_artifact_bundle(
            completed_steps=[_completed_generic_claim_text_only_step()],
            flow_name="Generic Claim Formatter Flow",
            output_format="csv",
        ),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=lambda *_args: None,  # type: ignore[arg-type]
    )
    claim_inventory = await _invoke(
        _tool_by_name(claim_tools, "inspect_output_artifacts"),
        {"example_limit": 1},
    )
    claim_source = claim_inventory["inventory"]["generic_source_summary"]["sources"][0]
    assert claim_source["all_attribute_keys"] == []
    assert claim_source["notices"][0]["code"] == "generic_claim_text_only_unstructured"


@pytest.mark.asyncio
async def test_default_plan_source_ref_prefers_selected_generic_attribute_columns():
    tools = build_output_formatter_tools(
        bundle=build_flow_output_artifact_bundle(
            completed_steps=[_completed_gene_step(), _completed_generic_attribute_step()],
            flow_name="Mixed Source Formatter Flow",
            output_format="csv",
        ),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=lambda *_args: None,  # type: ignore[arg-type]
    )

    default_plan = await _invoke(
        _tool_by_name(tools, "build_default_projection_plan"),
        {
            "row_source": "object",
            "source_ref": "extract-generic-1",
        },
    )

    assert default_plan["status"] == "ok"
    assert default_plan["plan"]["source_extraction_result_ids"] == ["extract-generic-1"]
    assert default_plan["plan"]["row_strategy"] == "wide_union"
    assert [
        column["field_ref"]
        for column in default_plan["plan"]["columns"][:4]
    ] == [
        "object.attribute.cell_type",
        "object.attribute.tumor_classification_term",
        "object.attribute.species",
        "object.attribute.section",
    ]


@pytest.mark.asyncio
async def test_default_plan_preserves_selected_older_result_source_ref():
    older_step = _completed_generic_attribute_step_for_result(
        "extract-older-1",
        label="Older endogenous tumor observation",
        tumor_term="endogenous tumor",
    )
    newer_step = _completed_generic_attribute_step_for_result(
        "extract-newer-1",
        label="Newer unrelated observation",
        tumor_term="control tissue",
    )
    tools = build_output_formatter_tools(
        bundle=build_flow_output_artifact_bundle(
            completed_steps=[newer_step, older_step],
            flow_name="Prior Result Formatter Flow",
            output_format="csv",
        ),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=lambda *_args: None,  # type: ignore[arg-type]
    )

    default_plan = await _invoke(
        _tool_by_name(tools, "build_default_projection_plan"),
        {
            "row_source": "object",
            "source_ref": "extraction-result:extract-older-1",
        },
    )
    preview = await _invoke(
        _tool_by_name(tools, "preview_output_projection"),
        {"plan_json": json.dumps(default_plan["plan"])},
    )

    assert default_plan["status"] == "ok"
    assert default_plan["plan"]["source_extraction_result_ids"] == ["extract-older-1"]
    assert preview["status"] == "ok"
    serialized_rows = json.dumps(preview["preview"]["preview_rows"])
    assert "Older endogenous tumor observation" in serialized_rows
    assert "Newer unrelated observation" not in serialized_rows


@pytest.mark.asyncio
async def test_bundle_default_source_binds_default_custom_and_blank_finalize_paths(published_formatter_sources):
    older_step = _completed_generic_attribute_step_for_result(
        "extract-older-1",
        label="Older session observation",
        tumor_term="older tumor",
    )
    newer_step = _completed_generic_attribute_step_for_result(
        "extract-newer-1",
        label="Latest session observation",
        tumor_term="latest tumor",
    )
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[older_step, newer_step],
        flow_name="Session Formatter Bundle",
        output_format="tsv",
    )
    bundle.default_source_extraction_result_id = "extract-newer-1"
    saved = []

    async def _fake_save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(projection)
        return {
            "file_id": "file-latest",
            "filename": f"{filename_hint}.{output_format}",
            "format": output_format,
            "size_bytes": 123,
            "download_url": "/download/file-latest",
        }

    tools = build_output_formatter_tools(
        bundle=bundle,
        output_format="tsv",
        formatter_agent_id="tsv_formatter",
        save_projected_output=_fake_save,
    )
    default_plan = await _invoke(
        _tool_by_name(tools, "build_default_projection_plan"),
        {"row_source": "object"},
    )

    assert default_plan["status"] == "ok"
    assert default_plan["plan"]["source_extraction_result_ids"] == [
        "extract-newer-1"
    ]

    unscoped_custom_plan = dict(default_plan["plan"])
    unscoped_custom_plan["source_extraction_result_ids"] = []
    validated = await _invoke(
        _tool_by_name(tools, "validate_output_projection"),
        {"plan_json": json.dumps(unscoped_custom_plan)},
    )
    assert validated["status"] == "ok"
    assert validated["plan"]["source_extraction_result_ids"] == [
        "extract-newer-1"
    ]

    finalized = await _invoke(
        _tool_by_name(tools, "finalize_and_save"),
        {"plan_json": "", "filename_hint": "latest-session-result", "requested_identifier_refs": []},
    )
    assert finalized["status"] == "ok"
    assert finalized["projection_summary"]["total_count"] == 1
    assert len(saved) == 1
    serialized_rows = json.dumps(saved[0].rows)
    assert "latest tumor" in serialized_rows
    assert "older tumor" not in serialized_rows


@pytest.mark.asyncio
async def test_inspection_tools_read_bounded_saved_bundle_rows_and_values():
    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=lambda *_args: None,  # type: ignore[arg-type]
    )

    inventory = await _invoke(
        _tool_by_name(tools, "inspect_output_artifacts"),
        {"example_limit": 2},
    )
    assert inventory["status"] == "ok"
    assert inventory["inventory"]["row_sources"]["object"]["row_count"] == 3
    assert inventory["inventory"]["source_refs"]["source_extraction_result_ids"] == [
        "extract-gene-1"
    ]

    row_page = await _invoke(
        _tool_by_name(tools, "inspect_output_rows"),
        {
            "row_source": "object",
            "field_refs_json": json.dumps(
                ["object.payload.symbol", "object.payload.score", "object.status"]
            ),
            "filters_json": json.dumps(
                [{"field_ref": "object.status", "op": "eq", "value": "validated"}]
            ),
            "sort_json": json.dumps(
                [{"field_ref": "object.payload.score", "direction": "desc"}]
            ),
            "limit": 1,
        },
    )
    assert row_page["status"] == "ok"
    assert row_page["total_count"] == 2
    assert row_page["rows"] == [
        {
            "object_payload_symbol": "MAPK",
            "object_payload_score": 3,
            "object_status": "validated",
        }
    ]
    assert row_page["next_cursor"] == "1"

    field_values = await _invoke(
        _tool_by_name(tools, "inspect_field_values"),
        {
            "row_source": "object",
            "field_ref": "object.status",
        },
    )
    assert field_values["status"] == "ok"
    assert field_values["distinct_count"] == 2
    assert {"value": "validated", "count": 2} in field_values["values"]


@pytest.mark.asyncio
async def test_default_plan_and_finalize_save_projected_rows_only(published_formatter_sources):
    saved = []

    async def _fake_save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(
            {
                "output_format": output_format,
                "projection": projection,
                "filename_hint": filename_hint,
                "formatter_agent_id": formatter_agent_id,
            }
        )
        return {
            "file_id": "file-1",
            "filename": f"{filename_hint}.{output_format}",
            "format": output_format,
            "size_bytes": 123,
            "download_url": "/download/file-1",
        }

    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=_fake_save,
    )

    default_plan = await _invoke(
        _tool_by_name(tools, "build_default_projection_plan"),
        {
            "row_source": "object",
            "row_strategy": "object_ledger",
            "source_ref": "extract-gene-1",
        },
    )
    assert default_plan["status"] == "ok"
    assert default_plan["plan"]["format"] == "csv"
    assert default_plan["plan"]["row_strategy"] == "object_ledger"
    assert default_plan["plan"]["source_extraction_result_ids"] == ["extract-gene-1"]

    result = await _invoke(
        _tool_by_name(tools, "finalize_and_save"),
        {
            "plan_json": "",
            "filename_hint": "gene-export",
            "requested_identifier_refs": [],
        },
    )
    assert result["status"] == "ok"
    assert result["file_id"] == "file-1"
    assert result["projection_summary"]["total_count"] == 3
    assert len(saved) == 1
    assert saved[0]["formatter_agent_id"] == "csv_formatter"
    assert saved[0]["filename_hint"] == "gene-export"
    assert saved[0]["projection"].rows


@pytest.mark.asyncio
async def test_finalize_and_save_saves_once_per_formatter_tool_suite(published_formatter_sources):
    saved = []

    async def _fake_save(output_format, projection, filename_hint, formatter_agent_id):
        file_id = f"file-{len(saved) + 1}"
        saved.append(
            {
                "output_format": output_format,
                "projection": projection,
                "filename_hint": filename_hint,
                "formatter_agent_id": formatter_agent_id,
                "file_id": file_id,
            }
        )
        return {
            "file_id": file_id,
            "filename": f"{filename_hint}.{output_format}",
            "format": output_format,
            "size_bytes": 123,
            "download_url": f"/download/{file_id}",
        }

    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=_fake_save,
    )
    finalize = _tool_by_name(tools, "finalize_and_save")

    first = await _invoke(
        finalize,
        {
            "plan_json": "",
            "filename_hint": "gene-export",
            "requested_identifier_refs": [],
        },
    )
    second = await _invoke(
        finalize,
        {
            "plan_json": "",
            "filename_hint": "gene-export-recreated",
            "requested_identifier_refs": [],
        },
    )

    assert first["status"] == "ok"
    assert first["file_id"] == "file-1"
    assert second["status"] == "invalid"
    assert second["code"] == "already_finalized"
    assert second["format"] == "csv"
    assert second["formatter_agent_id"] == "csv_formatter"
    assert second["saved_file"] is True
    assert second["finalized_file"]["file_id"] == "file-1"
    assert "already finalized and saved one file" in second["errors"][0]
    assert len(saved) == 1
    assert saved[0]["filename_hint"] == "gene-export"

    later_tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=_fake_save,
    )
    later = await _invoke(
        _tool_by_name(later_tools, "finalize_and_save"),
        {
            "plan_json": "",
            "filename_hint": "gene-export-recreated",
            "requested_identifier_refs": [],
        },
    )

    assert later["status"] == "ok"
    assert later["file_id"] == "file-2"
    assert len(saved) == 2
    assert saved[1]["filename_hint"] == "gene-export-recreated"


@pytest.mark.asyncio
async def test_validate_preview_and_finalize_support_full_csv_shaping_surface(published_formatter_sources):
    import csv
    import io

    from src.lib.openai_agents.tools.file_output_tools import _projection_content_for_file_type

    saved = []

    async def _fake_save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(projection)
        return {
            "file_id": "file-shaped",
            "filename": f"{filename_hint}.{output_format}",
            "format": output_format,
            "size_bytes": 456,
            "download_url": "/download/file-shaped",
        }

    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=_fake_save,
    )
    plan = {
        "format": "csv",
        "row_source": "object",
        "source_extraction_result_ids": ["extract-gene-1"],
        "columns": [
            {
                "key": "symbol",
                "header": "Gene Symbol",
                "field_ref": "object.payload.symbol",
            },
            {
                "key": "score",
                "header": "Score",
                "field_ref": "object.payload.score",
            },
            {
                "key": "species",
                "header": "Species",
                "transform": {"type": "literal", "value": "Drosophila melanogaster"},
            },
            {
                "key": "best_label",
                "field_ref": "object.payload.symbol",
            },
            {
                "key": "display",
                "transform": {
                    "type": "concat",
                    "values": [
                        {"field_ref": "object.payload.symbol"},
                        " (",
                        {"field_ref": "object.payload.primary_external_id"},
                        ")",
                    ],
                    "separator": "",
                },
            },
            {
                "key": "evidence_ids",
                "transform": {
                    "type": "join_list",
                    "field_ref": "object.evidence_record_ids",
                    "separator": "; ",
                },
            },
            {
                "key": "evidence_count",
                "transform": {
                    "type": "count",
                    "field_ref": "object.evidence_record_ids",
                },
            },
            {
                "key": "status_label",
                "transform": {
                    "type": "map_value",
                    "field_ref": "object.status",
                    "mapping": {
                        "validated": "Ready",
                        "needs_review": "Review",
                    },
                },
            },
            {
                "key": "approval",
                "transform": {
                    "type": "boolean_label",
                    "field_ref": "object.payload.approved",
                    "true_label": "Approved",
                    "false_label": "Not approved",
                },
            },
        ],
        "filters": [{"field_ref": "object.payload.score", "op": "gte", "value": 3}],
        "sort": [{"field_ref": "object.payload.symbol", "direction": "asc"}],
        "missing_value": "",
        "max_rows": 2,
    }

    validation = await _invoke(
        _tool_by_name(tools, "validate_output_projection"),
        {"plan_json": json.dumps(plan)},
    )
    assert validation["status"] == "ok"
    assert [column["key"] for column in validation["columns"]] == [
        "symbol",
        "score",
        "species",
        "best_label",
        "display",
        "evidence_ids",
        "evidence_count",
        "status_label",
        "approval",
    ]

    preview = await _invoke(
        _tool_by_name(tools, "preview_output_projection"),
        {"plan_json": json.dumps(plan), "limit": 2},
    )
    assert preview["status"] == "ok"
    assert [row["symbol"] for row in preview["preview"]["preview_rows"]] == [
        "MAPK",
        "TP53",
    ]

    finalize = _tool_by_name(tools, "finalize_and_save")
    count_only = {**plan, "columns": [col for col in plan["columns"] if col["key"] != "evidence_ids"]}
    rejected = await _invoke(finalize, {
        "plan_json": json.dumps(count_only), "requested_identifier_refs": ["object.evidence_record_ids"],
    })
    assert rejected["status"] == "invalid"
    assert "object.evidence_record_ids" in str(rejected["errors"])
    assert not saved

    result = await _invoke(
        finalize,
        {"plan_json": json.dumps(plan), "filename_hint": "gene-shaped",
         "requested_identifier_refs": ["object.evidence_record_ids"]},
    )
    assert result["status"] == "ok"
    assert len(saved) == 1
    assert saved[0].rows == [
        {
            "symbol": "MAPK",
            "score": 3,
            "species": "Drosophila melanogaster",
            "best_label": "MAPK",
            "display": "MAPK (TEST:GENE003)",
            "evidence_ids": "ev-3",
            "evidence_count": 1,
            "status_label": "Ready",
            "approval": "Approved",
        },
        {
            "symbol": "TP53",
            "score": 5,
            "species": "Drosophila melanogaster",
            "best_label": "TP53",
            "display": "TP53 (TEST:GENE002)",
            "evidence_ids": "",
            "evidence_count": 0,
            "status_label": "Review",
            "approval": "Not approved",
        },
    ]

    content = _projection_content_for_file_type(output_format="csv", projection=saved[0])
    records = csv.DictReader(io.StringIO(content))
    assert records.fieldnames == [column.get("header", column["key"]) for column in plan["columns"]]
    assert [row["evidence_ids"] for row in records] == ["ev-3", ""]


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [False, True], ids=["joined", "split"])
async def test_requested_list_identifiers_preserve_csv_layout(split, published_formatter_sources):
    import csv
    import io

    from src.lib.openai_agents.tools.file_output_tools import _projection_content_for_file_type

    files = []

    async def save(fmt, projection, filename_hint, agent):
        files.append(_projection_content_for_file_type(output_format=fmt, projection=projection))
        return {"file_id": "list-ids"}

    bundle = _bundle()
    finalize = _tool_by_name(build_output_formatter_tools(
        bundle=bundle, output_format="csv", formatter_agent_id="formatter", save_projected_output=save,
    ), "finalize_and_save")
    ref = "object.evidence_record_ids"
    column = {"key": "ids", "field_ref": ref, "split_list": {}} if split else {
        "key": "ids", "transform": {"type": "join_list", "field_ref": ref, "separator": " / "},
    }
    plan = {
        "format": "csv", "row_source": "object",
        "columns": [column, {"key": "label", "field_ref": "object.payload.symbol"}],
        "filters": [{"field_ref": "object.object_id", "op": "eq", "value": "gene-1"}],
    }

    async def finalize_with_override(column_key):
        plan["overrides"] = [{"row_ref": "object#1", "value": "replacement", "column_key": column_key}]
        return await _invoke(finalize, {"plan_json": json.dumps(plan), "requested_identifier_refs": [ref]})

    rejected = await finalize_with_override("ids_2" if split else "ids")
    assert rejected["status"] == "invalid"
    assert ref in str(rejected["errors"])
    assert not files

    result = await finalize_with_override("label")
    assert result["status"] == "ok", result
    content, = files
    assert list(csv.reader(io.StringIO(content))) == (
        [["ids 1", "ids 2", "label"], ["ev-1", "ev-2", "replacement"]] if split
        else [["ids", "label"], ["ev-1 / ev-2", "replacement"]]
    )


@pytest.mark.asyncio
async def test_json_formatter_supports_grouped_and_bundle_shapes(published_formatter_sources):
    saved = []

    async def _fake_save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(projection)
        return {
            "file_id": "file-json",
            "filename": f"{filename_hint}.{output_format}",
            "format": output_format,
            "size_bytes": 789,
            "download_url": "/download/file-json",
        }

    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="json",
        formatter_agent_id="json_formatter",
        save_projected_output=_fake_save,
    )
    grouped_plan = {
        "format": "json",
        "row_source": "object",
        "columns": [
            {"key": "symbol", "field_ref": "object.payload.symbol"},
            {"key": "status", "field_ref": "object.status"},
        ],
        "group_by": ["object.status", "object.object_id"],
        "json_shape": "grouped",
    }

    grouped = await _invoke(
        _tool_by_name(tools, "finalize_and_save"),
        {"plan_json": json.dumps(grouped_plan), "filename_hint": "gene-grouped",
         "requested_identifier_refs": ["object.object_id"]},
    )
    assert grouped["status"] == "ok"
    assert saved[0].json_data is not None
    assert {group["group"]["object.object_id"] for group in saved[0].json_data} == {"gene-1", "gene-2", "gene-3"}
    assert {group["group"]["object.status"] for group in saved[0].json_data} == {"validated", "needs_review"}

    bundle_plan = {
        "format": "json",
        "row_source": "object",
        "columns": [{"key": "symbol", "field_ref": "object.payload.symbol"}],
        "json_shape": "bundle",
    }
    bundle_result = await _invoke(
        _tool_by_name(tools, "preview_output_projection"),
        {"plan_json": json.dumps(bundle_plan), "limit": 2},
    )
    assert bundle_result["status"] == "ok"


@pytest.mark.asyncio
async def test_invalid_raw_content_plans_and_impossible_requests_do_not_save():
    saved = []

    async def _fake_save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(projection)
        return {
            "file_id": "unexpected",
            "filename": f"{filename_hint}.{output_format}",
            "format": output_format,
            "size_bytes": 1,
            "download_url": "/download/unexpected",
        }

    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=_fake_save,
    )

    raw_rows_plan = {
        "format": "csv",
        "row_source": "object",
        "columns": [{"key": "symbol", "field_ref": "object.payload.symbol"}],
        "rows": [{"symbol": "model-authored"}],
    }
    invalid = await _invoke(
        _tool_by_name(tools, "validate_output_projection"),
        {"plan_json": json.dumps(raw_rows_plan)},
    )
    assert invalid["status"] == "invalid"
    assert "model-authored content key 'rows'" in invalid["errors"][0]

    grouped_csv_plan = {
        "format": "csv",
        "row_source": "object",
        "columns": [{"key": "symbol", "field_ref": "object.payload.symbol"}],
        "group_by": ["object.status"],
    }
    grouped_csv = await _invoke(
        _tool_by_name(tools, "validate_output_projection"),
        {"plan_json": json.dumps(grouped_csv_plan)},
    )
    assert grouped_csv["status"] == "invalid"
    assert "group_by is not supported for CSV projections" in grouped_csv["errors"][0]

    missing_field = await _invoke(
        _tool_by_name(tools, "inspect_field_values"),
        {
            "row_source": "object",
            "field_ref": "object.payload.not_real",
        },
    )
    assert missing_field["status"] == "invalid"

    cannot_complete = await _invoke(
        _tool_by_name(tools, "formatter_cannot_complete"),
        {
            "reason": "The saved bundle has no validated disease rows.",
            "missing_data": "validated disease rows",
            "suggested_next_step": "Run a disease extraction first.",
        },
    )
    assert cannot_complete == {
        "format": "csv",
        "formatter_agent_id": "csv_formatter",
        "missing_data": "validated disease rows",
        "reason": "The saved bundle has no validated disease rows.",
        "saved_file": False,
        "status": "cannot_complete",
        "suggested_next_step": "Run a disease extraction first.",
    }
    assert saved == []


@pytest.mark.asyncio
async def test_literal_only_plans_are_rejected_even_with_saved_rows():
    saved = []

    async def _fake_save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(projection)
        return {
            "file_id": "unexpected",
            "filename": f"{filename_hint}.{output_format}",
            "format": output_format,
            "size_bytes": 1,
            "download_url": "/download/unexpected",
        }

    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=_fake_save,
    )
    literal_only_plan = {
        "format": "csv",
        "row_source": "object",
        "columns": [
            {
                "key": "species",
                "transform": {
                    "type": "literal",
                    "value": "Drosophila melanogaster",
                },
            },
            {
                "key": "note",
                "transform": {
                    "type": "literal",
                    "value": "constant note",
                },
            },
        ],
    }

    validation = await _invoke(
        _tool_by_name(tools, "validate_output_projection"),
        {"plan_json": json.dumps(literal_only_plan)},
    )
    assert validation["status"] == "invalid"
    assert "literal-only files are not allowed" in validation["errors"][0]

    result = await _invoke(
        _tool_by_name(tools, "finalize_and_save"),
        {
            "plan_json": json.dumps(literal_only_plan),
            "filename_hint": "literal-only",
        },
    )
    assert result["status"] == "invalid"
    assert "literal-only files are not allowed" in result["errors"][0]
    assert saved == []


@pytest.mark.asyncio
async def test_transform_literals_cannot_smuggle_structured_replacement_content():
    saved = []

    async def _fake_save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(projection)
        return {
            "file_id": "unexpected",
            "filename": f"{filename_hint}.{output_format}",
            "format": output_format,
            "size_bytes": 1,
            "download_url": "/download/unexpected",
        }

    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=_fake_save,
    )
    structured_literal_plan = {
        "format": "csv",
        "row_source": "object",
        "columns": [
            {"key": "symbol", "field_ref": "object.payload.symbol"},
            {
                "key": "replacement",
                "transform": {
                    "type": "literal",
                    "value": {"rows": [{"symbol": "model-authored"}]},
                },
            },
        ],
    }
    encoded_json_literal_plan = {
        "format": "csv",
        "row_source": "object",
        "columns": [
            {"key": "symbol", "field_ref": "object.payload.symbol"},
            {
                "key": "replacement",
                "transform": {
                    "type": "concat",
                    "values": [
                        {"field_ref": "object.payload.symbol"},
                        "[{\"symbol\":\"model-authored\"}]",
                    ],
                },
            },
        ],
    }

    structured = await _invoke(
        _tool_by_name(tools, "validate_output_projection"),
        {"plan_json": json.dumps(structured_literal_plan)},
    )
    assert structured["status"] == "invalid"
    assert "structured replacement data" in structured["errors"][0]

    encoded = await _invoke(
        _tool_by_name(tools, "finalize_and_save"),
        {
            "plan_json": json.dumps(encoded_json_literal_plan),
            "filename_hint": "encoded",
        },
    )
    assert encoded["status"] == "invalid"
    assert "encoded JSON objects or arrays" in encoded["errors"][0]

    assert saved == []


@pytest.mark.asyncio
async def test_output_labels_separators_and_missing_values_cannot_smuggle_file_content():
    saved = []

    async def _fake_save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(projection)
        return {
            "file_id": "unexpected",
            "filename": f"{filename_hint}.{output_format}",
            "format": output_format,
            "size_bytes": 1,
            "download_url": "/download/unexpected",
        }

    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=_fake_save,
    )
    newline_header_plan = {
        "format": "csv",
        "row_source": "object",
        "columns": [
            {
                "key": "symbol",
                "header": "Symbol\nforged_header,forged_value",
                "field_ref": "object.payload.symbol",
            }
        ],
    }
    encoded_separator_plan = {
        "format": "csv",
        "row_source": "object",
        "columns": [
            {
                "key": "symbol",
                "field_ref": "object.payload.symbol",
            },
            {
                "key": "display",
                "transform": {
                    "type": "concat",
                    "values": [
                        {"field_ref": "object.payload.symbol"},
                        {"field_ref": "object.payload.primary_external_id"},
                    ],
                    "separator": "[{\"symbol\":\"model-authored\"}]",
                },
            },
        ],
    }
    missing_value_plan = {
        "format": "csv",
        "row_source": "object",
        "columns": [
            {
                "key": "symbol",
                "field_ref": "object.payload.symbol",
            },
        ],
        "missing_value": "{\"rows\":[{\"symbol\":\"model-authored\"}]}",
    }

    newline_header = await _invoke(
        _tool_by_name(tools, "validate_output_projection"),
        {"plan_json": json.dumps(newline_header_plan)},
    )
    assert newline_header["status"] == "invalid"
    assert "newline-delimited file content" in newline_header["errors"][0]

    encoded_separator = await _invoke(
        _tool_by_name(tools, "validate_output_projection"),
        {"plan_json": json.dumps(encoded_separator_plan)},
    )
    assert encoded_separator["status"] == "invalid"
    assert "encoded JSON objects or arrays" in encoded_separator["errors"][0]

    missing_value = await _invoke(
        _tool_by_name(tools, "finalize_and_save"),
        {
            "plan_json": json.dumps(missing_value_plan),
            "filename_hint": "missing-value",
        },
    )
    assert missing_value["status"] == "invalid"
    assert "encoded JSON objects or arrays" in missing_value["errors"][0]
    assert saved == []


@pytest.mark.asyncio
async def test_finalize_rejects_literal_only_files_without_saved_rows():
    saved = []

    async def _fake_save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(projection)
        return {
            "file_id": "unexpected",
            "filename": f"{filename_hint}.{output_format}",
            "format": output_format,
            "size_bytes": 1,
            "download_url": "/download/unexpected",
        }

    empty_bundle = FlowOutputArtifactBundle(flow_name="Empty Export")
    tools = build_output_formatter_tools(
        bundle=empty_bundle,
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=_fake_save,
    )
    literal_plan = {
        "format": "csv",
        "row_source": "artifact",
        "columns": [
            {
                "key": "note",
                "transform": {
                    "type": "literal",
                    "value": "model-authored standalone row",
                },
            }
        ],
    }

    result = await _invoke(
        _tool_by_name(tools, "finalize_and_save"),
        {
            "plan_json": json.dumps(literal_plan),
            "filename_hint": "standalone",
        },
    )
    assert result["status"] == "invalid"
    assert "literal-only files" in result["errors"][0]
    assert saved == []


@pytest.mark.asyncio
async def test_chat_capabilities_route_explanations_to_stored_rationale_and_sections_to_group_by():
    async def _deliver(*_args, **_kwargs):
        return {}

    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format="chat",
        formatter_agent_id="chat_output_formatter",
        deliver_chat_output=_deliver,
    )

    capabilities = await _invoke(_tool_by_name(tools, "explain_formatter_capabilities"))
    chat_rules = capabilities["format_rules"]
    assert "never table rows or explanations" in chat_rules
    assert "group_by splits rows into headed groups" in chat_rules
    assert "different columns use report_json" in chat_rules
    assert "validate_output_projection(report_json=...)" in chat_rules


@pytest.mark.asyncio
@pytest.mark.parametrize("output_format", ["chat", "csv", "tsv", "json"])
async def test_capabilities_find_rationale_in_catalog_and_keep_one_field_per_column(output_format):
    async def _deliver(*_args, **_kwargs):
        return {}

    tools = build_output_formatter_tools(
        bundle=_bundle(),
        output_format=output_format,
        formatter_agent_id=f"{output_format}_formatter",
        save_projected_output=lambda *_args: None,  # type: ignore[arg-type]
        deliver_chat_output=_deliver,
    )

    capabilities = await _invoke(_tool_by_name(tools, "explain_formatter_capabilities"))
    rationale = capabilities["rationale"]
    # Packaged and custom-profile sources expose rationale under different refs,
    # and older results may carry the declared field with every value empty.
    assert "catalog_query 'rationale'" in rationale
    assert "object.pack.<ObjectType>.rationale" in rationale
    assert "object.payload.rationale" in rationale
    assert "even when some or all values are empty" in rationale
    assert "only when a requested source declares no rationale field" in rationale
    assert "Never write explanations yourself" in rationale
    column_sources = capabilities["column_sources"]
    assert "Map each requested column to one source field" in column_sources
    assert "cannot choose between fields per row" in column_sources
    assert "no conditional or fallback columns ('if X is missing use Y')" in column_sources
    assert "resolved field and its paper-wording field as side-by-side" in column_sources
    assert "Never use concat or pair_join to merge a resolved field" in column_sources
    assert "unresolved marker on the requested field" in column_sources


def test_chat_group_by_renders_separate_sections_with_the_stored_rationale():
    from src.lib.flows.output_projection import FlowOutputProjectionPlan, apply_projection_plan

    step = _completed_gene_step()
    objects = step["candidate"].payload_json["extracted_objects"]
    objects[0]["payload"]["rationale"] = "Loss of BRCA1 abolished the repair phenotype."
    objects[1]["payload"]["rationale"] = "Only TP53 knockdown changed the reporter."
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[step],
        flow_name="Formatter Tool Flow",
        flow_run_id="flow-run-1",
        document_id="doc-1",
        output_format="chat",
    )
    plan = FlowOutputProjectionPlan.model_validate(
        {
            "format": "chat",
            "row_source": "object",
            "columns": [
                {"key": "symbol", "header": "Gene", "field_ref": "object.payload.symbol"},
                {"key": "why", "header": "Rationale", "field_ref": "object.payload.rationale"},
            ],
            "group_by": ["object.status"],
            "missing_value": "Not recorded",
        }
    )

    result = apply_projection_plan(bundle, plan)

    assert result.chat_output is not None
    sections = result.chat_output.split("## ")[1:]
    assert len(sections) == 2
    rendered = result.chat_output
    assert "| BRCA1 | Loss of BRCA1 abolished the repair phenotype. |" in rendered
    assert "| TP53 | Only TP53 knockdown changed the reporter. |" in rendered
    assert "| MAPK | Not recorded |" in rendered


@pytest.mark.asyncio
async def test_finalizer_refuses_unreviewed_canonical_source_without_saving():
    async def forbidden_save(*args, **kwargs):
        pytest.fail("Pending review must never write a finalized file")
    tools = build_output_formatter_tools(bundle=_bundle(), output_format="csv",
        formatter_agent_id="csv_formatter", save_projected_output=forbidden_save)
    result = await _invoke(_tool_by_name(tools, "finalize_and_save"),
                           {"plan_json": "", "filename_hint": "pending", "requested_identifier_refs": []})
    assert result["status"] == "invalid"
    assert "explicit review" in json.dumps(result)


@pytest.mark.asyncio
async def test_all_retired_source_saves_an_explicit_empty_file(monkeypatch):
    from src.lib.flows.output_projection import FlowOutputArtifact, FlowOutputArtifactBundle
    counts = {"active": 0, "retired": 2, "pending": 0}
    bundle = FlowOutputArtifactBundle(flow_name="retired", authorization_user_id="owner", default_row_source="object",
        artifacts=[FlowOutputArtifact(node_id="source", source_key="source", is_canonical_curation_data=True,
            review_session_id="session", selected_projection={"fact_id": "publication"}, record_counts=counts,
            rows_by_source={"object": []})])
    monkeypatch.setattr("src.lib.validation_history.projection.read_published_projection",
                        lambda *args, **kwargs: (SimpleNamespace(metadata={"record_counts": counts}, extracted_objects=[]), {"ready": True}))
    saved = []
    async def save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(projection)
        return {"file_id": "empty", "filename": "empty.csv", "format": "csv", "size_bytes": 5,
                "download_url": "/download/empty"}
    tools = build_output_formatter_tools(bundle=bundle, output_format="csv", formatter_agent_id="csv_formatter",
                                         save_projected_output=save)
    result = await _invoke(_tool_by_name(tools, "finalize_and_save"), {"plan_json": json.dumps({
        "format": "csv", "row_source": "object", "source_keys": ["source"],
        "columns": [{"key": "name", "header": "Name", "field_ref": "object.name"}]}), "filename_hint": "empty", "requested_identifier_refs": []})
    assert result["status"] == "ok"
    assert result["projection_summary"]["empty_reason"] == "all_records_retired"
    assert len(saved) == 1 and saved[0].rows == []
    assert saved[0].columns[0].header == "Name"


@pytest.mark.asyncio
async def test_all_retired_evidence_preview_and_finalize_agree(monkeypatch):
    from src.lib.flows.output_projection import FlowOutputArtifact, FlowOutputArtifactBundle
    counts = {"active": 0, "retired": 2, "pending": 0}
    bundle = FlowOutputArtifactBundle(
        flow_name="retired",
        authorization_user_id="owner",
        default_row_source="object",
        artifacts=[
            FlowOutputArtifact(
                node_id="source",
                source_key="source",
                is_canonical_curation_data=True,
                review_session_id="session",
                selected_projection={"fact_id": "publication"},
                record_counts=counts,
                rows_by_source={
                    "object": [],
                    "evidence": [
                        {
                            "artifact.source_key": "source",
                            "evidence.evidence_record_id": "ev-1",
                            "evidence.quote": "Retained quote",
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
    saved = []

    async def save(output_format, projection, filename_hint, formatter_agent_id):
        saved.append(projection)
        return {
            "file_id": "empty-evidence",
            "filename": "empty-evidence.csv",
            "format": "csv",
            "size_bytes": 6,
            "download_url": "/download/empty-evidence",
        }

    tools = build_output_formatter_tools(
        bundle=bundle,
        output_format="csv",
        formatter_agent_id="csv_formatter",
        save_projected_output=save,
    )
    plan_json = json.dumps(
        {
            "format": "csv",
            "row_source": "evidence",
            "columns": [{"key": "quote", "header": "Quote", "field_ref": "evidence.quote"}],
        }
    )

    preview = await _invoke(_tool_by_name(tools, "preview_output_projection"), {"plan_json": plan_json})
    assert preview["status"] == "ok"
    assert preview["preview"]["status"] == "ok"
    assert preview["preview"]["preview_rows"] == []
    assert preview["preview"]["total_count"] == 0
    assert [column["header"] for column in preview["preview"]["columns"]] == ["Quote"]
    assert any("retired" in warning.lower() for warning in preview["preview"]["warnings"])

    result = await _invoke(
        _tool_by_name(tools, "finalize_and_save"),
        {"plan_json": plan_json, "filename_hint": "empty-evidence", "requested_identifier_refs": []},
    )
    assert result["status"] == "ok"
    assert result["projection_summary"]["empty_reason"] == "all_records_retired"
    assert len(saved) == 1
    assert saved[0].rows == []
    assert saved[0].total_count == 0
    assert saved[0].columns[0].header == "Quote"
    assert saved[0].empty_reason == "all_records_retired"


@pytest.mark.asyncio
@pytest.mark.parametrize("output_format", ["csv", "tsv", "json"])
async def test_evidence_requirement_defaults_repairs_and_rendered_files(output_format, published_formatter_sources):
    from src.lib.openai_agents.tools.file_output_tools import _projection_content_for_file_type
    step = _completed_gene_step()
    step["candidate"].payload_json["metadata"] = {"evidence_records": [
        {"evidence_record_id": "ev-1", "verified_quote": "First gene evidence", "page": 2},
        {"evidence_record_id": "ev-2", "verified_quote": "Second supporting passage", "page": 3},
        {"evidence_record_id": "ev-3", "verified_quote": "MAPK evidence", "page": 4},
    ]}
    bundle = build_flow_output_artifact_bundle(completed_steps=[step], flow_name="Evidence",
        flow_run_id="flow-1", document_id="doc-1", output_format=output_format)
    saved = []

    async def save(fmt, projection, filename_hint, formatter_agent_id):
        saved.append(_projection_content_for_file_type(output_format=fmt, projection=projection))
        return {"status": "ok", "file_id": "evidence-test-file"}

    tools = build_output_formatter_tools(bundle=bundle, output_format=output_format,
        formatter_agent_id="formatter", save_projected_output=save, require_evidence=True)
    default = await _invoke(_tool_by_name(tools, "build_default_projection_plan"))
    assert default["status"] == "ok"
    plan = default["plan"]
    assert any(c.get("field_ref") == "object.supporting_evidence" for c in plan["columns"])
    incomplete = deepcopy(plan)
    incomplete["columns"] = [c for c in incomplete["columns"] if c.get("field_ref") != "object.supporting_evidence"]
    for name in ("validate_output_projection", "preview_output_projection", "finalize_and_save"):
        result = await _invoke(_tool_by_name(tools, name), {"plan_json": json.dumps(incomplete)})
        assert result["status"] == "invalid"
        assert "object.supporting_evidence" in json.dumps(result)
    assert not saved
    result = await _invoke(_tool_by_name(tools, "finalize_and_save"), {"requested_identifier_refs": []})
    assert result["status"] == "ok", result
    assert len(saved) == 1
    import csv
    import io
    evidence_column = next(c for c in plan["columns"] if c.get("field_ref") == "object.supporting_evidence")
    content = saved[0]
    if output_format == "json":
        rows = json.loads(content)
        records = [row[evidence_column["key"]] for row in rows]
    else:
        rows = list(csv.DictReader(io.StringIO(content), delimiter="\t" if output_format == "tsv" else ","))
        cells = [row[evidence_column.get("header") or evidence_column["key"]] for row in rows]
        # Delimited files use the shared readable value display; JSON retains
        # structured evidence. Check association on each row in both formats.
        expected_quotes = [("First gene evidence", "Second supporting passage"), (), ("MAPK evidence",)]
        all_quotes = {quote for quotes in expected_quotes for quote in quotes}
        assert len(cells) == 3
        for cell, quotes in zip(cells, expected_quotes):
            assert {quote for quote in all_quotes if quote in cell} == set(quotes)
        assert cells[1] == ""
        assert 'p. 2: "First gene evidence"' in cells[0]
        assert 'p. 3: "Second supporting passage"' in cells[0]
        assert 'p. 4: "MAPK evidence"' in cells[2]
        assert "evidence_record_id" not in cells[0]
        return
    assert len(rows) == 3
    assert [[(record["verified_quote"], record["page"]) for record in row] for row in records] == [
        [("First gene evidence", 2), ("Second supporting passage", 3)],
        [],
        [("MAPK evidence", 4)],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("locked,required", [(True, True), (False, False), (False, None)])
async def test_evidence_policy_preserves_fixed_layout_and_disabled_requirement(locked, required):
    plan = {"format": "csv", "row_source": "object",
            "columns": [{"key": "label", "field_ref": "object.label"}]}
    bundle = _bundle()
    if locked:
        artifact = bundle.artifacts[0]
        plan.update(selection_mode="selected_fields", row_strategy="wide_union",
                    selected_sources=[{"node_id": artifact.node_id, "schema_fingerprint": artifact.export_schema_fingerprint}])
        plan["columns"][0].update(source_node_id=artifact.node_id,
                                  field_ref=artifact.declared_fields[0].ref)
    async def unused_save(*args):
        pytest.fail("Validation must not save a file")

    tools = build_output_formatter_tools(bundle=bundle, output_format="csv",
        formatter_agent_id="formatter", save_projected_output=unused_save,
        require_evidence=required, configured_plan=plan if locked else None)
    result = await _invoke(_tool_by_name(tools, "validate_output_projection"), {"plan_json": json.dumps(plan)})
    assert result["status"] == "ok"
    assert len(result["plan"]["columns"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier_available", [True, False], ids=["available", "unavailable"])
async def test_requested_identifier_in_reviewed_json_export(identifier_available, tmp_path, published_formatter_sources):
    from hashlib import sha256
    from pathlib import Path

    from src.lib.flows.output_projection import FlowOutputProjectionPlan, apply_projection_plan
    from src.lib.openai_agents.tools.file_output_tools import _projection_content_for_file_type

    fixture = Path(__file__).parents[4] / "fixtures/flows/requested_gene_id_projection.json"
    trace = json.loads(fixture.read_text())
    id_ref = trace["omitted_requested_field"]
    id_field, = (field for field in trace["available_fields_excerpt"] if field["ref"] == id_ref)
    retained_id, = id_field["examples"]
    identifier = retained_id if identifier_available else None
    original_row, = trace["actual_output"]
    evidence_id, = original_row["evidence_record_ids"]
    evidence = {
        "evidence_record_id": evidence_id,
        "verified_quote": original_row["quote"],
        "page": original_row["page"],
        "subsection": original_row["subsection"],
    }
    step = _completed_gene_step()
    step["candidate"].candidate_count = 1
    step["candidate"].payload_json.update(
        extracted_objects=[{
            "object_type": "gene_mention_evidence",
            "object_id": "reviewed-crb",
            "payload": {
                "gene_symbol": original_row["gene"],
                "primary_external_id": identifier,
                "resolution_state": "resolved",
                "lookup_outcome": "matched",
                "species": original_row["organism"],
                **evidence,
            },
            "evidence_record_ids": [evidence_id],
        }],
        metadata={"evidence_records": [evidence]},
    )
    bundle = build_flow_output_artifact_bundle(completed_steps=[step], flow_name="Reviewed export", output_format="json")
    output_path = tmp_path / "batch_extraction_smoke_result.json"

    async def save(fmt, projection, filename_hint, formatter_agent_id):
        content = _projection_content_for_file_type(output_format=fmt, projection=projection)
        output_path.write_bytes(content.encode())
        return {"file_id": "reviewed-export"}

    plan = trace["chosen_plan"]
    tools = build_output_formatter_tools(
        bundle=bundle,
        output_format="json",
        formatter_agent_id="formatter",
        save_projected_output=save,
        configured_plan={**plan, "selection_mode": "guided", "columns": [plan["columns"][0], plan["columns"][2]]},
    )
    catalog = await _invoke(_tool_by_name(tools, "inspect_output_artifacts"), {"catalog_query": id_ref})
    field, = catalog["inventory"]["field_catalog"]["entries"]
    assert (field["ref"], field["label"], field["non_empty_count"]) == (id_ref, "Gene ID", int(identifier_available))
    assert bundle.rows_for_source("object")[0][id_ref] == identifier

    plan_arg = {"plan_json": json.dumps(plan)}
    validation = await _invoke(_tool_by_name(tools, "validate_output_projection"), plan_arg)
    assert validation["status"] == "ok", validation
    historical = apply_projection_plan(bundle, FlowOutputProjectionPlan.model_validate(plan))
    original_file = _projection_content_for_file_type(output_format="json", projection=historical)
    assert sha256(original_file.encode()).hexdigest() == trace["output_sha256"]

    finalize = _tool_by_name(tools, "finalize_and_save")
    unchecked = await _invoke(finalize, plan_arg)
    assert unchecked["status"] == "invalid", unchecked
    assert "requested_identifier_refs" in str(unchecked["errors"])
    requested = [id_ref, "object.evidence_record_ids"]
    omitted = await _invoke(finalize, {**plan_arg, "requested_identifier_refs": requested})
    assert omitted["status"] == "invalid"
    assert id_ref in str(omitted["errors"])
    assert not output_path.exists()

    plan["columns"].append({"key": "gene_id", "field_ref": id_ref})
    override = {"row_ref": "object#1", "column_key": "gene_id", "value": "TEST:replacement"}
    invalid_plans = [{**plan, "overrides": [override]}]
    if identifier is None:
        invalid_plans.append({**plan, "missing_value": "TEST:replacement"})
    else:
        invalid_plans.append({**plan, "columns": [
            *plan["columns"][:-1], {**plan["columns"][-1], "source_node_id": "another-node"},
        ]})
    for invalid in invalid_plans:
        rejected = await _invoke(finalize, {"plan_json": json.dumps(invalid), "requested_identifier_refs": requested})
        assert rejected["status"] == "invalid", rejected
        assert id_ref in str(rejected["errors"])
        assert not output_path.exists()

    result = await _invoke(finalize, {"plan_json": json.dumps(plan), "requested_identifier_refs": requested})
    assert result["status"] == "ok", result
    assert json.loads(output_path.read_bytes()) == [{**original_row, "gene_id": identifier or ""}]
