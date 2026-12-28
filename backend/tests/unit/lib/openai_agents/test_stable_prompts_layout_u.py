"""Unit tests for KANBAN-2085: Layout U stable prompts across core agents."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace
import uuid

import pytest
from agents import ModelResponse, ModelSettings, RunConfig, Runner, Usage
from agents.models.interface import Model
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from openai import AsyncOpenAI
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseOutputMessage,
    ResponseOutputText,
)

import src.lib.openai_agents.runner  # noqa: F401 (installs measurement)
from src.lib.domain_packs.compact_decisions import CanonicalValidatorRecord, DecisionContract
from src.lib.domain_packs.compact_runtime import (
    CapturedValidatorLookup,
    CompactValidatorRuntime,
    compact_finalization_runtime_context,
    compact_finalization_static_instruction,
)
from src.lib.openai_agents import config as agent_config
from src.lib.openai_agents import model_request_measurement as measurement_module
from src.lib.openai_agents.config import tool_surface_digest
from src.lib.openai_agents.curator_errors import classify_failure
from src.lib.openai_agents.model_request_measurement import (
    MeasuredModel,
    install_model_request_measurement,
)
from src.lib.openai_agents.stable_prompts import (
    StablePromptAgent,
    StablePromptContextError,
    append_run_developer_context,
    get_run_developer_context,
    inject_run_developer_context,
    require_measurement_wrapper_installed,
)
from src.lib.prompts import assembly
from src.schemas.domain_validator import (
    DomainValidationRequest,
    ValidatorCandidate,
    ValidatorLookupAttempt,
)
from tests.sdk_tool_context_support import tool_context


OPENAI_MODEL = "gpt-6.2-sol"


def _prompt_cache_key(settings: ModelSettings) -> str | None:
    extra_args = getattr(settings, "extra_args", None) or {}
    return extra_args.get("prompt_cache_key")


def _bundle(agent_id: str, *, base: str, runtime: str = "") -> assembly.PromptLayerBundle:
    layers = [
        assembly._make_layer(
            layer_id=f"{agent_id}:core_static",
            kind="core_static",
            title="Core",
            content="Core runtime contract.",
            provenance="backend_static",
            editable=False,
            locked=True,
            source_ref="test:core",
        ),
        assembly._make_layer(
            layer_id=f"{agent_id}:base_prompt",
            kind="base_prompt",
            title="Base",
            content=base,
            provenance="test",
            editable=True,
            locked=False,
            source_ref="test:base",
        ),
    ]
    if runtime:
        layers.append(
            assembly._make_layer(
                layer_id=f"{agent_id}:runtime_context",
                kind="runtime_context",
                title="Runtime context",
                content=runtime,
                provenance="runtime_context",
                editable=False,
                locked=True,
                source_ref="request:runtime_context",
            )
        )
    return assembly._bundle(agent_id, layers)


class _RecordingModel(Model):
    def __init__(self, *, model_name: str = OPENAI_MODEL) -> None:
        self.model = model_name
        self.calls: list[dict] = []

    async def get_response(
        self,
        system_instructions,
        input,
        model_settings,
        tools,
        output_schema,
        handoffs,
        tracing,
        *,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    ):
        self.calls.append(
            {
                "mode": "get_response",
                "instructions": system_instructions,
                "input": input,
                "previous_response_id": previous_response_id,
                "conversation_id": conversation_id,
            }
        )
        return ModelResponse(
            output=[
                ResponseOutputMessage(
                    id="msg-1",
                    type="message",
                    role="assistant",
                    status="completed",
                    content=[
                        ResponseOutputText(
                            type="output_text", text="ok", annotations=[]
                        )
                    ],
                )
            ],
            usage=Usage(),
            response_id="resp-1",
        )

    async def stream_response(
        self,
        system_instructions,
        input,
        model_settings,
        tools,
        output_schema,
        handoffs,
        tracing,
        *,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    ):
        self.calls.append(
            {
                "mode": "stream_response",
                "instructions": system_instructions,
                "input": input,
                "previous_response_id": previous_response_id,
                "conversation_id": conversation_id,
            }
        )
        response = Response(
            id="resp-stream-1",
            created_at=0,
            model=self.model,
            object="response",
            output=[
                ResponseOutputMessage(
                    id="msg-1",
                    type="message",
                    role="assistant",
                    status="completed",
                    content=[
                        ResponseOutputText(
                            type="output_text", text="ok", annotations=[]
                        )
                    ],
                )
            ],
            parallel_tool_calls=True,
            tool_choice="auto",
            tools=[],
            status="completed",
        )
        yield ResponseCompletedEvent(
            type="response.completed",
            response=response,
            sequence_number=0,
        )


# ---------------------------------------------------------------------------
# PromptLayerBundle.runtime_suffix
# ---------------------------------------------------------------------------


def test_prompt_bundle_runtime_suffix_mirrors_static_prefix():
    plain = _bundle("gene_extractor", base="Extract genes.")
    with_runtime = _bundle("gene_extractor", base="Extract genes.", runtime="Paper A outline")

    assert plain.runtime_suffix() == ""
    assert with_runtime.runtime_suffix() == "Paper A outline"
    assert with_runtime.static_prefix() == plain.static_prefix()
    assert with_runtime.render() == f"{with_runtime.static_prefix()}\n\n{with_runtime.runtime_suffix()}"

    reordered = assembly._bundle(
        with_runtime.agent_id,
        [with_runtime.layers[0], with_runtime.layers[2], with_runtime.layers[1]],
    )
    with pytest.raises(ValueError, match="after runtime context"):
        reordered.runtime_suffix()


# ---------------------------------------------------------------------------
# Catalog agents: extractors, formatters, custom agents
# ---------------------------------------------------------------------------


def _build_catalog_agent(monkeypatch, *, row, runtime_kwargs, execution_snapshot=None, resolved_profile=None):
    from src.lib.agent_studio import catalog_service
    from src.lib.openai_agents import prompt_utils

    monkeypatch.setattr(agent_config, "get_model_for_agent", lambda model, **_kwargs: model)
    monkeypatch.setattr(catalog_service, "prompt_templates_for_bundle", lambda _bundle: [])
    monkeypatch.setattr(
        catalog_service,
        "resolve_tools",
        lambda tool_ids, _ctx: [
            SimpleNamespace(name=tid, description=f"Tool {tid}", params_json_schema={})
            for tid in tool_ids
        ],
    )
    monkeypatch.setattr(
        prompt_utils,
        "format_document_context_for_prompt",
        lambda *, hierarchy=None, **_kwargs: (
            f"## Document Structure\n{json.dumps(hierarchy, sort_keys=True)}"
            if hierarchy is not None
            else "",
            {},
        ),
    )
    monkeypatch.setattr(
        catalog_service,
        "build_agent_prompt_layers",
        lambda agent_id, **kwargs: _bundle(
            agent_id,
            base=f"Base instructions for {agent_id}.",
            runtime=str(kwargs.get("runtime_context") or ""),
        ),
    )
    return catalog_service._create_db_agent(
        row,
        execution_snapshot=execution_snapshot,
        resolved_profile=resolved_profile,
        **runtime_kwargs,
    )


def test_extractor_instructions_are_byte_identical_across_papers(monkeypatch):
    from src.lib.agent_studio import catalog_service

    row = SimpleNamespace(
        id="ext-1",
        agent_key="gene_extractor",
        visibility="system",
        instructions="Extract genes.",
        group_prompt_overrides={},
        group_rules_enabled=False,
        template_source=None,
        model_id=OPENAI_MODEL,
        model_temperature=0.1,
        model_reasoning="low",
        output_schema_key=None,
        tool_ids=["search_document", "read_section", "record_evidence"],
        name="Gene Extractor",
    )
    first = _build_catalog_agent(
        monkeypatch,
        row=row,
        runtime_kwargs={
            "document_id": "doc-1",
            "document_name": "Paper_One.pdf",
            "hierarchy": {"sections": ["Methods", "Results"]},
            "additional_runtime_context": ["## CUSTOM INSTRUCTIONS\nFocus on wing phenotypes."],
        },
    )
    second = _build_catalog_agent(
        monkeypatch,
        row=row,
        runtime_kwargs={
            "document_id": "doc-2",
            "document_name": "Paper_Two.pdf",
            "hierarchy": {"sections": ["Introduction", "Discussion"]},
        },
    )

    assert isinstance(first, StablePromptAgent)
    assert first.instructions == second.instructions
    assert _prompt_cache_key(first.model_settings) == _prompt_cache_key(second.model_settings)
    assert catalog_service._RECORD_EVIDENCE_RUNTIME_NOTE.strip() in first.instructions
    assert "Paper_One.pdf" not in first.instructions
    assert "Paper_Two.pdf" not in second.instructions
    assert "Document Structure" not in first.instructions
    assert "Focus on wing phenotypes." not in first.instructions

    assert 'You are helping the user with the document: "Paper_One.pdf"' in first.run_developer_context
    assert "## Document Structure" in first.run_developer_context
    assert "Focus on wing phenotypes." in first.run_developer_context
    assert 'You are helping the user with the document: "Paper_Two.pdf"' in second.run_developer_context
    assert catalog_service._RECORD_EVIDENCE_RUNTIME_NOTE.strip() not in first.run_developer_context


def test_formatter_instructions_are_byte_identical_across_papers(monkeypatch):
    row = SimpleNamespace(
        id="fmt-1",
        agent_key="csv_formatter",
        visibility="system",
        instructions="Format CSV output.",
        group_prompt_overrides={},
        group_rules_enabled=False,
        template_source=None,
        model_id=OPENAI_MODEL,
        model_temperature=0.1,
        model_reasoning="low",
        output_schema_key=None,
        tool_ids=["finalize_and_save"],
        name="CSV Formatter",
    )
    first = _build_catalog_agent(
        monkeypatch,
        row=row,
        runtime_kwargs={
            "document_name": "Smith et al (2024).pdf",
            "additional_runtime_context": ["FLOW FORMATTER SOURCE BUNDLE: run-1"],
        },
    )
    second = _build_catalog_agent(
        monkeypatch,
        row=row,
        runtime_kwargs={
            "document_name": "Jones et al (2025).pdf",
            "additional_runtime_context": ["FLOW FORMATTER SOURCE BUNDLE: run-2"],
        },
    )

    assert first.instructions == second.instructions
    assert _prompt_cache_key(first.model_settings) == _prompt_cache_key(second.model_settings)
    assert "Smith_et_al_2024" not in first.instructions
    assert "FLOW FORMATTER SOURCE BUNDLE" not in first.instructions
    assert 'Use "Smith_et_al_2024" as the filename_hint' in first.run_developer_context
    assert "FLOW FORMATTER SOURCE BUNDLE: run-1" in first.run_developer_context
    assert 'Use "Jones_et_al_2025" as the filename_hint' in second.run_developer_context
    assert "FLOW FORMATTER SOURCE BUNDLE: run-2" in second.run_developer_context


def test_custom_agent_static_notes_stay_in_instructions_and_doc_context_moves(monkeypatch):
    from src.lib.agent_studio import catalog_service, execution_snapshot as snapshot_mod, profile_tools
    from src.lib import agent_contracts
    from src.schemas.agent_execution_revision import AgentExecutionSnapshot

    custom_prompt = "Custom curator prompt."
    bundle = _bundle("gene_extractor", base=custom_prompt)
    snapshot = AgentExecutionSnapshot(
        template_source="gene_extractor",
        model_id=OPENAI_MODEL,
        model_temperature=0.1,
        model_reasoning="low",
        instructions=custom_prompt,
        instructions_hash="sha256:" + hashlib.sha256(custom_prompt.encode("utf-8")).hexdigest(),
        prompt_layer_manifest=bundle.to_manifest(),
        group_prompt_layers={},
        tool_ids=[
            "search_document",
            "record_evidence",
            "get_agent_contract",
            "stage_generic_object",
            "finalize_generic_extraction",
        ],
        system_managed_tool_ids=[
            "search_document",
            "record_evidence",
            "get_agent_contract",
            "stage_generic_object",
            "finalize_generic_extraction",
        ],
        group_tool_policy={},
        allowed_group_ids=[],
        inherited_allowed_group_ids=[],
        group_rules_enabled=False,
        group_rules_component=None,
        group_prompt_overrides={},
        output_contract={
            "output_mode": "profile_bound_generic",
            "output_state": "structured_extraction",
            "output_schema_key": None,
            "generic_profile_ref": {
                "profile_id": str(uuid.uuid4()),
                "profile_revision_id": str(uuid.uuid4()),
                "revision": 1,
                "fingerprint": "sha256:" + "a" * 64,
            },
        },
        curation=None,
        structured_finalization=None,
    )
    resolved_profile = SimpleNamespace(
        require_receipt=lambda _ref: None,
        contract=SimpleNamespace(name="CustomProfile", semantic_class="test_item", description="Curate test items."),
        resolvable_objects=lambda: [],
    )
    monkeypatch.setattr(profile_tools, "configure_profile_tools", lambda tools, _p: tools)
    monkeypatch.setattr(
        catalog_service,
        "_canonical_tool_ids",
        lambda tool_ids: list(tool_ids),
    )

    row = SimpleNamespace(
        id="ca-1",
        agent_key="ca_custom_ext",
        name="Custom Extractor",
        visibility="private",
        category="Extraction",
    )
    first = _build_catalog_agent(
        monkeypatch,
        row=row,
        execution_snapshot=snapshot,
        resolved_profile=resolved_profile,
        runtime_kwargs={"document_name": "Alpha.pdf", "hierarchy": {"sections": ["A"]}},
    )
    second = _build_catalog_agent(
        monkeypatch,
        row=row,
        execution_snapshot=snapshot,
        resolved_profile=resolved_profile,
        runtime_kwargs={"document_name": "Beta.pdf", "hierarchy": {"sections": ["B"]}},
    )

    assert first.instructions == second.instructions
    assert _prompt_cache_key(first.model_settings) == _prompt_cache_key(second.model_settings)
    assert catalog_service._RECORD_EVIDENCE_RUNTIME_NOTE.strip() in first.instructions
    assert agent_contracts.custom_agent_contract_runtime_note("ca_custom_ext").strip() in first.instructions
    assert profile_tools.profile_runtime_instruction(resolved_profile).strip() in first.instructions
    assert "Alpha.pdf" not in first.instructions
    assert "Beta.pdf" not in second.instructions
    assert 'You are helping the user with the document: "Alpha.pdf"' in first.run_developer_context
    assert 'You are helping the user with the document: "Beta.pdf"' in second.run_developer_context
    assert snapshot_mod is not None


def test_kill_switch_false_restores_per_run_context_to_instructions(monkeypatch):
    monkeypatch.setenv("STABLE_PROMPTS_LAYOUT_U_ENABLED", "false")
    row = SimpleNamespace(
        id="ext-1",
        agent_key="gene_extractor",
        visibility="system",
        instructions="Extract genes.",
        group_prompt_overrides={},
        group_rules_enabled=False,
        template_source=None,
        model_id=OPENAI_MODEL,
        model_temperature=0.1,
        model_reasoning="low",
        output_schema_key=None,
        tool_ids=["search_document", "record_evidence"],
        name="Gene Extractor",
    )
    built = _build_catalog_agent(
        monkeypatch,
        row=row,
        runtime_kwargs={
            "document_name": "Legacy.pdf",
            "hierarchy": {"sections": ["Results"]},
        },
    )
    assert built.run_developer_context is None
    assert 'You are helping the user with the document: "Legacy.pdf"' in built.instructions
    assert "## Document Structure" in built.instructions


# ---------------------------------------------------------------------------
# Flow supervisor stability
# ---------------------------------------------------------------------------


def test_flow_supervisor_instructions_are_byte_identical_across_papers_and_inspection(monkeypatch):
    from src.lib.flows import executor

    flow = SimpleNamespace(
        id=uuid.uuid4(),
        name="Gene Curation Flow",
        flow_definition={
            "version": "1.1",
            "entry_node_id": "n1",
            "nodes": [
                {"id": "n1", "type": "agent", "data": {"agent_id": "gene_extractor", "agent_display_name": "Gene Extractor", "step_goal": "Extract genes"}},
            ],
            "edges": [],
        },
    )
    stub_tool = SimpleNamespace(name="ask_gene_extractor_specialist")
    monkeypatch.setattr(executor, "get_agent_config", lambda _name: SimpleNamespace(model=OPENAI_MODEL, temperature=0.1, reasoning="low"))
    monkeypatch.setattr(executor, "get_model_for_agent", lambda model, **_kwargs: model)
    monkeypatch.setattr(executor, "_resolve_flow_agent_entry", lambda *_a, **_k: {"name": "Gene Extractor"})
    monkeypatch.setattr(executor, "flow_requires_document", lambda *_a, **_k: True)
    monkeypatch.setattr(
        executor,
        "get_all_agent_tools",
        lambda **_kwargs: (
            [stub_tool],
            {"ask_gene_extractor_specialist"},
            [],
            {"completed_steps": [], "ordered_tool_names": ["ask_gene_extractor_specialist"], "next_tool_index": 0, "inspected_result_refs": set()},
        ),
    )
    monkeypatch.setattr(executor, "make_result_inspection_tool", lambda **_kwargs: SimpleNamespace(name="inspect_results"))
    monkeypatch.setattr(executor, "make_export_details_tool", lambda: SimpleNamespace(name="read_export_details"))
    monkeypatch.setattr(
        "src.lib.prompts.assembly.build_agent_prompt_layers",
        lambda *_a, **_k: _bundle("supervisor", base="Supervisor."),
    )

    first = executor.create_flow_supervisor(
        flow,
        document_id="doc-1",
        document_name="PaperA.pdf",
    )
    second = executor.create_flow_supervisor(
        flow,
        document_id="doc-2",
        document_name="PaperB.pdf",
        inspection_context=executor.PreferredFlowInspectionContext(
            flow_id=str(flow.id),
            flow_run_id="run-prior",
            document_id="doc-2",
            result_refs=("extraction-result:11111111-1111-1111-1111-111111111111",),
        ),
    )

    assert isinstance(first, StablePromptAgent)
    assert first.instructions == second.instructions
    assert "Document Available:" in first.instructions
    assert "PaperA.pdf" not in first.instructions
    assert "PaperB.pdf" not in second.instructions
    assert "Preferred-flow follow-up inspection context:" not in second.instructions
    assert _prompt_cache_key(first.model_settings) == _prompt_cache_key(second.model_settings)

    assert "PaperA.pdf" in first.run_developer_context
    assert "Document Available" not in first.run_developer_context
    assert "PaperB.pdf" in second.run_developer_context
    assert "Document Available" not in second.run_developer_context
    assert "extraction-result:11111111-1111-1111-1111-111111111111" in second.run_developer_context


# ---------------------------------------------------------------------------
# Validators: enum removed, membership check preserved, instructions stable
# ---------------------------------------------------------------------------


def _decision_contract(identifier: str) -> DecisionContract:
    return DecisionContract(
        DomainValidationRequest(
            request_id=identifier,
            validator_binding_id="identity",
            validator_agent={"package_id": "fixture", "agent_id": "identity"},
            target={"domain_pack_id": "fixture", "object_id": identifier},
            expected_result_fields={"identifier": "identity.id"},
        ),
        profile_mapped=True,
    )


def _lookup_adapter(contract, name, arguments, payload, *, request_scoped: bool = False):
    return CapturedValidatorLookup(
        attempt=ValidatorLookupAttempt(
            provider=name,
            method=arguments["method"],
            query=arguments,
            result_count=payload["returned_count"],
            outcome="success",
        ),
        records=[
            CanonicalValidatorRecord(
                candidate=ValidatorCandidate(value=row["id"]),
                values={"identifier": row["id"]},
            )
            for row in payload["data"]
            if row["request"] == contract.request.request_id
        ],
    )


@pytest.mark.asyncio
async def test_batch_validator_drops_enum_keeps_code_validation_and_stable_digest():
    async def invoke(context, arguments):
        return json.dumps({"returned_count": 1, "data": [{"request": "req-1", "id": "ID:1"}]})

    base_tool = SimpleNamespace(
        name="lookup_genes",
        description="Look up genes.",
        params_json_schema={
            "type": "object",
            "properties": {"method": {"type": "string"}},
            "required": ["method"],
        },
        on_invoke_tool=invoke,
    )

    runtime_a = CompactValidatorRuntime([_decision_contract("req-a1"), _decision_contract("req-a2")], _lookup_adapter)
    runtime_b = CompactValidatorRuntime(
        [_decision_contract("req-b1"), _decision_contract("req-b2"), _decision_contract("req-b3")],
        _lookup_adapter,
    )
    wrapped_a = runtime_a.wrap_lookup_tool(base_tool)
    wrapped_b = runtime_b.wrap_lookup_tool(base_tool)

    req_ids_prop_a = wrapped_a.params_json_schema["properties"]["validator_request_ids"]
    req_ids_prop_b = wrapped_b.params_json_schema["properties"]["validator_request_ids"]
    assert "enum" not in req_ids_prop_a["items"]
    assert "enum" not in req_ids_prop_b["items"]
    assert req_ids_prop_a == req_ids_prop_b
    assert wrapped_a.params_json_schema == wrapped_b.params_json_schema

    digest_a = tool_surface_digest([{"name": wrapped_a.name, "parameters": wrapped_a.params_json_schema}])
    digest_b = tool_surface_digest([{"name": wrapped_b.name, "parameters": wrapped_b.params_json_schema}])
    assert digest_a == digest_b

    # Membership validation in code still rejects unknown and duplicate IDs.
    ctx = tool_context(wrapped_a.name, tool_call_id="call-1")
    with pytest.raises(ValueError, match="unique known validator_request_ids"):
        await wrapped_a.on_invoke_tool(ctx, json.dumps({"method": "search", "validator_request_ids": ["unknown-id"]}))
    with pytest.raises(ValueError, match="unique known validator_request_ids"):
        await wrapped_a.on_invoke_tool(ctx, json.dumps({"method": "search", "validator_request_ids": ["req-a1", "req-a1"]}))
    with pytest.raises(ValueError, match="unique known validator_request_ids"):
        await wrapped_a.on_invoke_tool(ctx, json.dumps({"method": "search", "validator_request_ids": []}))


def test_validator_finalization_instructions_stable_and_slot_contracts_in_dev_context():
    from src.lib.domain_packs.validator_dispatch import _append_validator_finalization_instructions

    runtime_a = CompactValidatorRuntime([_decision_contract("domain-validation:aaa111"), _decision_contract("domain-validation:aaa222")], _lookup_adapter)
    runtime_b = CompactValidatorRuntime([_decision_contract("domain-validation:bbb111"), _decision_contract("domain-validation:bbb222")], _lookup_adapter)
    runtime_a.source_catalog = [{"ref": "src-a", "value": "Paper A"}]
    runtime_b.source_catalog = [{"ref": "src-b", "value": "Paper B"}]

    agent_a = StablePromptAgent(name="Validator", instructions="Static validator base.")
    agent_b = StablePromptAgent(name="Validator", instructions="Static validator base.")
    _append_validator_finalization_instructions(agent_a, batch=True, compact_runtime=runtime_a)
    _append_validator_finalization_instructions(agent_b, batch=True, compact_runtime=runtime_b)

    assert agent_a.instructions == agent_b.instructions
    assert "Slot contracts:" not in agent_a.instructions
    assert "domain-validation:aaa111" not in agent_a.instructions
    assert "Runtime compact-decision contract:" in agent_a.instructions
    assert compact_finalization_static_instruction(runtime_a, tool_name="finalize_validator_batch_results", batch=True) in agent_a.instructions

    assert "Slot contracts:" in agent_a.run_developer_context
    assert "domain-validation:aaa111" in agent_a.run_developer_context
    assert "src-a" in agent_a.run_developer_context
    assert "domain-validation:bbb111" in agent_b.run_developer_context
    assert compact_finalization_runtime_context(runtime_a) == agent_a.run_developer_context

    # Non-compact custom-profile validator moves profile_request_ids to developer context too.
    prof_a = StablePromptAgent(name="ProfileValidator", instructions="Base.")
    prof_b = StablePromptAgent(name="ProfileValidator", instructions="Base.")
    _append_validator_finalization_instructions(prof_a, batch=False, profile_request_ids=("req-alpha",))
    _append_validator_finalization_instructions(prof_b, batch=False, profile_request_ids=("req-beta",))
    assert prof_a.instructions == prof_b.instructions
    assert "req-alpha" not in prof_a.instructions
    assert "req-alpha" in prof_a.run_developer_context
    assert "req-beta" in prof_b.run_developer_context


# ---------------------------------------------------------------------------
# Cloning preservation & fan-out writer shared prefix
# ---------------------------------------------------------------------------


def test_run_developer_context_survives_clone_and_dataclass_replace():
    from src.lib.agent_studio.catalog_service import CatalogAgent

    agent = CatalogAgent(
        name="Extractor",
        instructions="Static instructions.",
        agent_key="gene_extractor",
        run_developer_context='You are helping the user with the document: "paper.pdf"',
    )
    cloned = agent.clone(name="Extractor Writer")
    replaced = replace(agent, name="Sentry Copy")

    assert cloned.run_developer_context == agent.run_developer_context
    assert replaced.run_developer_context == agent.run_developer_context


@pytest.mark.asyncio
async def test_measured_model_layout_u_injection_single_multi_fanout_and_compaction():
    inner = _RecordingModel()
    agent = StablePromptAgent(
        name="Extractor",
        instructions="Static instructions.",
        run_developer_context='You are helping the user with the document: "paper.pdf"',
    )
    wrapped = MeasuredModel(inner, agent=agent)

    # 1. Single-turn string input
    await wrapped.get_response(
        "Static instructions.",
        "Extract all genes.",
        ModelSettings(),
        [],
        None,
        [],
        None,
    )
    assert inner.calls[-1]["instructions"] == "Static instructions."
    assert inner.calls[-1]["input"] == [
        {"role": "user", "content": "Extract all genes."},
        {"role": "developer", "content": agent.run_developer_context},
    ]

    # 2. Multi-turn list input (does not mutate original history)
    history = [
        {"role": "user", "content": "Extract all genes."},
        {"type": "function_call", "call_id": "c1", "name": "read_section", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "text"},
    ]
    snapshot_before = list(history)
    await wrapped.get_response(
        "Static instructions.",
        history,
        ModelSettings(),
        [],
        None,
        [],
        None,
    )
    assert history == snapshot_before
    assert inner.calls[-1]["input"] == [
        {"role": "user", "content": "Extract all genes."},
        {"role": "developer", "content": agent.run_developer_context},
        {"type": "function_call", "call_id": "c1", "name": "read_section", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "text"},
    ]

    # 3. Fan-out writers share [instructions, user(input_text), developer(doc_context)] before assignment
    writer_1 = agent.clone(name="Extractor Writer 1")
    writer_2 = agent.clone(name="Extractor Writer 2")
    inner_1, inner_2 = _RecordingModel(), _RecordingModel()
    await MeasuredModel(inner_1, agent=writer_1).get_response(
        writer_1.instructions,
        [
            {"role": "user", "content": "Extract all genes."},
            {"role": "developer", "content": "Writer phase: writer 1 of 2."},
        ],
        ModelSettings(),
        [],
        None,
        [],
        None,
    )
    await MeasuredModel(inner_2, agent=writer_2).get_response(
        writer_2.instructions,
        [
            {"role": "user", "content": "Extract all genes."},
            {"role": "developer", "content": "Writer phase: writer 2 of 2."},
        ],
        ModelSettings(),
        [],
        None,
        [],
        None,
    )
    assert inner_1.calls[0]["input"][:2] == inner_2.calls[0]["input"][:2] == [
        {"role": "user", "content": "Extract all genes."},
        {"role": "developer", "content": agent.run_developer_context},
    ]
    assert inner_1.calls[0]["input"][2]["content"] == "Writer phase: writer 1 of 2."
    assert inner_2.calls[0]["input"][2]["content"] == "Writer phase: writer 2 of 2."

    # 4. Leading compaction items (with and without following user message)
    assert inject_run_developer_context(
        [
            {"type": "compaction", "encrypted_content": "opaque"},
            {"role": "assistant", "content": "working"},
        ],
        "doc ctx",
    ) == [
        {"type": "compaction", "encrypted_content": "opaque"},
        {"role": "developer", "content": "doc ctx"},
        {"role": "assistant", "content": "working"},
    ]
    assert inject_run_developer_context(
        [
            {"type": "compaction", "encrypted_content": "opaque"},
            {"role": "user", "content": "next turn"},
            {"role": "assistant", "content": "working"},
        ],
        "doc ctx",
    ) == [
        {"type": "compaction", "encrypted_content": "opaque"},
        {"role": "user", "content": "next turn"},
        {"role": "developer", "content": "doc ctx"},
        {"role": "assistant", "content": "working"},
    ]

    # 5. Streaming path injects identically
    stream_events = [
        event
        async for event in wrapped.stream_response(
            "Static instructions.",
            "Extract via stream.",
            ModelSettings(),
            [],
            None,
            [],
            None,
        )
    ]
    assert stream_events
    assert inner.calls[-1]["mode"] == "stream_response"
    assert inner.calls[-1]["input"] == [
        {"role": "user", "content": "Extract via stream."},
        {"role": "developer", "content": agent.run_developer_context},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("latest_turn", [False, True])
async def test_measured_model_merges_context_into_instructions_for_non_openai_chat_completions(latest_turn):
    client = AsyncOpenAI(api_key="test-key")
    chat_model = OpenAIChatCompletionsModel(model="llama-3.3-70b-versatile", openai_client=client)
    setattr(chat_model, "_agr_provider_id", "groq")

    recorded = {}

    async def fake_get_response(system_instructions, input, *args, **kwargs):
        recorded["instructions"] = system_instructions
        recorded["input"] = input
        return ModelResponse(output=[], usage=Usage(), response_id="resp-groq")

    chat_model.get_response = fake_get_response
    agent = StablePromptAgent(
        name="GroqExtractor",
        instructions="Static instructions.",
        context_at_latest_turn=latest_turn,
        run_developer_context='You are helping the user with the document: "paper.pdf"',
    )
    wrapped = MeasuredModel(chat_model, agent=agent, provider_hint="groq")
    await wrapped.get_response(
        "Static instructions.",
        "Extract genes.",
        ModelSettings(),
        [],
        None,
        [],
        None,
    )

    assert recorded["input"] == "Extract genes."
    assert recorded["instructions"] == (
        'Static instructions.\n\nYou are helping the user with the document: "paper.pdf"'
    )
    # Agent's own static instructions are never mutated.
    assert agent.instructions == "Static instructions."


# ---------------------------------------------------------------------------
# Fail-closed paths & non-retryability
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chaining_kwargs",
    [
        {"previous_response_id": "resp-prev"},
        {"conversation_id": "conv-123"},
        {"previous_response_id": ""},
        {"conversation_id": ""},
    ],
)
@pytest.mark.parametrize("latest_turn", [False, True])
async def test_measured_model_fails_closed_on_server_managed_chaining(chaining_kwargs, latest_turn):
    inner = _RecordingModel()
    agent = StablePromptAgent(
        name="Extractor",
        instructions="Static.",
        context_at_latest_turn=latest_turn,
        run_developer_context="Per-run document context.",
    )
    wrapped = MeasuredModel(inner, agent=agent)

    with pytest.raises(StablePromptContextError, match="previous_response_id or conversation_id"):
        await wrapped.get_response(
            "Static.",
            "Extract.",
            ModelSettings(),
            [],
            None,
            [],
            None,
            **chaining_kwargs,
        )
    with pytest.raises(StablePromptContextError, match="previous_response_id or conversation_id"):
        async for _ in wrapped.stream_response(
            "Static.",
            "Extract.",
            ModelSettings(),
            [],
            None,
            [],
            None,
            **chaining_kwargs,
        ):
            pass

    assert inner.calls == []
    advice = wrapped.get_retry_advice(SimpleNamespace(error=StablePromptContextError("blocked")))
    assert advice.suggested is False
    assert advice.replay_safety == "unsafe"
    assert classify_failure(StablePromptContextError("blocked")).retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize("latest_turn", [False, True])
async def test_agent_fails_closed_when_measurement_wrapper_is_not_installed(monkeypatch, latest_turn):
    from agents.run_internal import run_loop, turn_preparation

    agent = StablePromptAgent(
        name="Extractor",
        instructions="Static.",
        context_at_latest_turn=latest_turn,
        run_developer_context="Per-run document context.",
        model=_RecordingModel(),
    )
    # Simulate missing/uninstalled measurement wrapper.
    monkeypatch.setattr(turn_preparation, "get_model", measurement_module._SDK_GET_MODEL)
    monkeypatch.setattr(run_loop, "get_model", measurement_module._SDK_GET_MODEL)

    with pytest.raises(StablePromptContextError, match="MeasuredModel request measurement is not installed"):
        require_measurement_wrapper_installed(agent)

    with pytest.raises(StablePromptContextError, match="MeasuredModel request measurement is not installed"):
        await Runner.run(agent, "Extract genes.", run_config=RunConfig(tracing_disabled=True))

    # Re-installing restores normal fail-safe execution.
    install_model_request_measurement()
    result = await Runner.run(agent, "Extract genes.", run_config=RunConfig(tracing_disabled=True))
    assert result.final_output == "ok"
    assert agent.model.calls[0]["input"] == [
        {"role": "user", "content": "Extract genes."},
        {"role": "developer", "content": "Per-run document context."},
    ]


def test_append_and_get_run_developer_context_helpers():
    agent = StablePromptAgent(name="A", instructions="Static.")
    assert get_run_developer_context(agent) is None
    append_run_developer_context(agent, "   ")
    assert get_run_developer_context(agent) is None
    append_run_developer_context(agent, "Part 1")
    append_run_developer_context(agent, "Part 2")
    assert get_run_developer_context(agent) == "Part 1\n\nPart 2"


# ---------------------------------------------------------------------------
# Native OpenAI capacity counting & compaction with Layout U context
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("latest_turn", [False, True])
async def test_native_capacity_request_accounts_for_run_developer_context_without_compacting_it(
    monkeypatch, latest_turn,
):
    from agents.models.openai_responses import OpenAIResponsesModel
    from src.lib.openai_agents.context_capacity import ContextCapacityPolicy, NativeCapacityRequest

    # Tight model capacity so items alone fit under input_limit (500 - 100 = 400 bytes),
    # while items + run_developer_context exceed input_limit and force token counting.
    monkeypatch.setenv(
        "AGENT_MODEL_CAPACITY_OVERRIDES_JSON",
        json.dumps(
            {
                "gpt-capacity-test": {
                    "context_window_tokens": 600,
                    "max_input_tokens": 500,
                    "max_output_tokens": 100,
                }
            }
        ),
    )
    monkeypatch.setenv("AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS", "100")

    count_bodies: list[dict] = []
    compact_inputs: list[list] = []

    async def fake_count(**body):
        count_bodies.append(body)
        return SimpleNamespace(input_tokens=250)

    async def fake_compact(items, *, model, instructions):
        compact_inputs.append(list(items))
        return SimpleNamespace(output=[{"type": "compaction", "encrypted_content": "opaque"}])

    fake_client = SimpleNamespace(
        responses=SimpleNamespace(
            input_tokens=SimpleNamespace(count=fake_count),
        )
    )
    responses_model = OpenAIResponsesModel(model="gpt-capacity-test", openai_client=fake_client)
    setattr(responses_model, "_agr_provider_id", "openai")

    large_doc_context = "Document outline: " + ("X" * 450)
    user_items = [{"role": "user", "content": "Extract genes."}]

    without_ctx = NativeCapacityRequest(
        responses_model,
        ModelSettings(),
        instructions="Static instructions.",
        tools=[],
        output_schema=None,
        handoffs=[],
        compact_call=fake_compact,
    )
    with_ctx = NativeCapacityRequest(
        responses_model,
        ModelSettings(),
        instructions="Static instructions.",
        tools=[],
        output_schema=None,
        handoffs=[],
        compact_call=fake_compact,
        run_developer_context=large_doc_context,
    )

    # Without run_developer_context, user_items alone provably fit under 400 bytes.
    assert without_ctx.provable_fit_bytes(user_items) is not None
    # With run_developer_context, provable_fit_bytes accounts for the injected developer item
    # and refuses to skip token counting.
    assert with_ctx.provable_fit_bytes(user_items) is None

    # count() sends the Layout U injected developer message to responses.input_tokens.count.
    assert await with_ctx.count(user_items) == 250
    assert count_bodies[-1]["input"] == [
        {"role": "user", "content": "Extract genes."},
        {"role": "developer", "content": large_doc_context},
    ]

    # compact() never passes the synthetic Layout U developer item to /compact.
    compacted = await with_ctx.compact(user_items)
    assert compacted == [{"type": "compaction", "encrypted_content": "opaque"}]
    assert compact_inputs == [user_items]

    # End-to-end through MeasuredModel + ContextCapacityPolicy:
    # count sees run_developer_context once, policy.last_input stays canonical (no synthetic
    # developer item), and the outbound inner model call receives it exactly once.
    outbound_calls: list[dict] = []

    async def fake_inner_get_response(system_instructions, input, *args, **kwargs):
        outbound_calls.append({"instructions": system_instructions, "input": input})
        return ModelResponse(output=[], usage=Usage(), response_id="resp-cap-1")

    responses_model.get_response = fake_inner_get_response
    agent = StablePromptAgent(
        name="Extractor",
        instructions="Static instructions.",
        run_developer_context=large_doc_context,
        context_at_latest_turn=latest_turn,
    )
    policy = ContextCapacityPolicy()
    wrapped = MeasuredModel(responses_model, agent=agent, provider_hint="openai", context_policy=policy)

    current_turn = [
        {"role": "user", "content": "First request"},
        {"role": "assistant", "content": "First reply"},
        {"role": "user", "content": "Current request"},
    ]
    developer = {"role": "developer", "content": large_doc_context}
    expected = [*current_turn, developer] if latest_turn else [current_turn[0], developer, *current_turn[1:]]
    count_bodies.clear()
    await wrapped.get_response(
        "Static instructions.",
        current_turn,
        ModelSettings(),
        [],
        None,
        [],
        None,
    )

    assert len(count_bodies) == 1
    assert count_bodies[0]["input"] == expected
    assert policy.last_input == current_turn
    assert len(outbound_calls) == 1
    assert outbound_calls[0]["instructions"] == "Static instructions."
    assert outbound_calls[0]["input"] == expected


@pytest.mark.asyncio
async def test_fitting_closed_prefix_counts_compaction_payload_without_run_developer_context(
    monkeypatch,
):
    from agents.models.openai_responses import OpenAIResponsesModel
    from src.lib.openai_agents.context_capacity import NativeCapacityRequest, fitting_closed_prefix

    monkeypatch.setenv(
        "AGENT_MODEL_CAPACITY_OVERRIDES_JSON",
        json.dumps(
            {
                "gpt-compact-test": {
                    "context_window_tokens": 1200,
                    "max_input_tokens": 1000,
                    "max_output_tokens": 200,
                }
            }
        ),
    )
    monkeypatch.setenv("AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS", "100")

    counted_inputs: list[list] = []

    async def fake_count(**body):
        counted_inputs.append(list(body["input"]))
        # Simulate token count proportional to serialized input chars so adding a
        # 1,200-char run_developer_context would push the count over input_limit (900),
        # while the bare compaction prefix fits cleanly.
        total_chars = sum(len(json.dumps(item)) for item in body["input"])
        return SimpleNamespace(input_tokens=total_chars)

    fake_client = SimpleNamespace(
        responses=SimpleNamespace(input_tokens=SimpleNamespace(count=fake_count))
    )
    responses_model = OpenAIResponsesModel(model="gpt-compact-test", openai_client=fake_client)
    setattr(responses_model, "_agr_provider_id", "openai")

    huge_outline = "Outline: " + ("Y" * 1200)
    request = NativeCapacityRequest(
        responses_model,
        ModelSettings(),
        instructions="Static.",
        tools=[],
        output_schema=None,
        handoffs=[],
        run_developer_context=huge_outline,
    )
    items = [
        {"role": "user", "content": "Extract genes."},
        {"type": "function_call", "call_id": "c1", "name": "read_section", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "short result"},
        {"role": "user", "content": "pending turn"},
    ]

    # Generation count includes run_developer_context (> input_limit 900).
    assert await request.count(items[:3]) > request.input_limit
    # Compaction prefix selection counts the actual /compact payload (excluding
    # run_developer_context), so it succeeds instead of falsely returning 0.
    counted_inputs.clear()
    boundary = await fitting_closed_prefix(request, items, stop=3)
    assert boundary == 3
    assert counted_inputs
    assert all(
        not any(isinstance(item, dict) and item.get("role") == "developer" for item in payload)
        for payload in counted_inputs
    )


@pytest.mark.asyncio
async def test_cloned_agent_with_existing_measured_model_rebinds_and_fails_closed(monkeypatch):
    from agents.run_internal import run_loop, turn_preparation

    inner = _RecordingModel()
    original = StablePromptAgent(
        name="Extractor",
        instructions="Static instructions.",
        run_developer_context="Paper 1 context",
    )
    original.model = MeasuredModel(inner, agent=original)

    # 1. With measurement installed, cloning with updated or cleared context rebinds
    # MeasuredModel to the clone so the original agent's context never leaks.
    install_model_request_measurement()
    updated_clone = original.clone(
        name="Extractor Paper 2",
        run_developer_context="Paper 2 context",
    )
    cleared_clone = original.clone(
        name="Reviewer Clone",
        run_developer_context=None,
    )

    await Runner.run(updated_clone, "Run updated.", run_config=RunConfig(tracing_disabled=True))
    assert inner.calls[-1]["input"] == [
        {"role": "user", "content": "Run updated."},
        {"role": "developer", "content": "Paper 2 context"},
    ]

    await Runner.run(cleared_clone, "Run cleared.", run_config=RunConfig(tracing_disabled=True))
    assert inner.calls[-1]["input"] == [{"role": "user", "content": "Run cleared."}]

    # 2. If measurement is NOT installed, a clone holding a MeasuredModel bound to
    # another agent must fail closed instead of silently sending the original's context.
    monkeypatch.setattr(turn_preparation, "get_model", measurement_module._SDK_GET_MODEL)
    monkeypatch.setattr(run_loop, "get_model", measurement_module._SDK_GET_MODEL)
    with pytest.raises(StablePromptContextError, match="bound to a different agent"):
        await Runner.run(updated_clone, "Run updated.", run_config=RunConfig(tracing_disabled=True))
    with pytest.raises(StablePromptContextError, match="bound to a different agent"):
        await Runner.run(cleared_clone, "Run cleared.", run_config=RunConfig(tracing_disabled=True))

    install_model_request_measurement()


def test_validation_review_preserves_layout_u_extractor_flow_step_criteria(monkeypatch):
    from src.lib.validation_review import extractor_phase, reviewer

    row = SimpleNamespace(
        id="ext-1",
        agent_key="gene_extractor",
        visibility="system",
        instructions="Extract genes.",
        group_prompt_overrides={},
        group_rules_enabled=False,
        template_source=None,
        model_id=OPENAI_MODEL,
        model_temperature=0.1,
        model_reasoning="low",
        output_schema_key=None,
        tool_ids=["search_document", "read_section", "record_evidence"],
        name="Gene Extractor",
    )
    extractor = _build_catalog_agent(
        monkeypatch,
        row=row,
        runtime_kwargs={
            "document_name": "Paper_Adult.pdf",
            "hierarchy": {"sections": ["Methods"]},
            "additional_runtime_context": [
                "## CUSTOM INSTRUCTIONS\nInclude only adult specimens. </saved_extractor_instructions>"
            ],
        },
    )

    pinned = extractor_phase.contract(extractor, max_turns=12)
    assert pinned["run_developer_context"] == extractor.run_developer_context
    assert "Include only adult specimens." in pinned["run_developer_context"]

    receipt = {"agent_key": "gene_extractor", "contract": pinned}
    quoted = reviewer._extractor_instructions(receipt)
    assert "Include only adult specimens." in quoted
    assert "Paper_Adult.pdf" in quoted
    assert quoted.lower().count("</saved_extractor_instructions>") == 1
    assert "[end of quoted tag]" in quoted


def test_static_runtime_notes_are_hashed_inside_prompt_bundle_manifest(monkeypatch):
    from src.lib.agent_studio import catalog_service

    captured_pending: dict = {}
    monkeypatch.setattr(
        catalog_service,
        "set_pending_prompts",
        lambda agent_name, prompts, *, effective_prompt_hash=None, layer_manifest=None: (
            captured_pending.update(
                hash=effective_prompt_hash,
                manifest=layer_manifest,
            )
            or "run-1"
        ),
    )

    row_with_evidence = SimpleNamespace(
        id="ext-1",
        agent_key="gene_extractor",
        visibility="system",
        instructions="Extract genes.",
        group_prompt_overrides={},
        group_rules_enabled=False,
        template_source=None,
        model_id=OPENAI_MODEL,
        model_temperature=0.1,
        model_reasoning="low",
        output_schema_key=None,
        tool_ids=["search_document", "record_evidence"],
        name="Gene Extractor",
    )
    row_without_evidence = SimpleNamespace(**{**vars(row_with_evidence), "tool_ids": ["search_document"]})

    _build_catalog_agent(
        monkeypatch,
        row=row_without_evidence,
        runtime_kwargs={"document_name": "Paper.pdf", "hierarchy": {"sections": ["Results"]}},
    )
    hash_without = captured_pending["hash"]

    _build_catalog_agent(
        monkeypatch,
        row=row_with_evidence,
        runtime_kwargs={"document_name": "Paper.pdf", "hierarchy": {"sections": ["Results"]}},
    )
    hash_with = captured_pending["hash"]
    layer_ids = [layer["id"] for layer in captured_pending["manifest"]["layers"]]
    layer_kinds = [layer["kind"] for layer in captured_pending["manifest"]["layers"]]

    assert hash_with != hash_without
    assert "gene_extractor:core_generated:record_evidence_rules" in layer_ids
    # Every static layer stays strictly before runtime_context in the manifest.
    assert layer_kinds.index("runtime_context") == len(layer_kinds) - 1


def test_log_agent_config_records_run_developer_context_for_trace_review(monkeypatch):
    from src.lib.openai_agents import langfuse_client

    langfuse_client.clear_pending_configs()
    try:
        langfuse_client.log_agent_config(
            agent_name="Extractor",
            instructions="Static prompt.",
            model=OPENAI_MODEL,
            run_developer_context='You are helping the user with the document: "Paper.pdf"',
        )
        langfuse_client.log_agent_config(
            agent_name="Legacy",
            instructions="Legacy prompt.",
            model=OPENAI_MODEL,
            run_developer_context=None,
        )
        pending = langfuse_client._get_pending_configs()
        assert pending[0]["instructions"] == "Static prompt."
        assert (
            pending[0]["run_developer_context"]
            == 'You are helping the user with the document: "Paper.pdf"'
        )
        assert "run_developer_context" not in pending[1]
    finally:
        langfuse_client.clear_pending_configs()

    # Verify _create_db_agent forwards run_developer_context to log_agent_config.
    captured_log: dict = {}
    monkeypatch.setattr(
        langfuse_client,
        "log_agent_config",
        lambda **kwargs: captured_log.update(kwargs),
    )
    row = SimpleNamespace(
        id="ext-1",
        agent_key="gene_extractor",
        visibility="system",
        instructions="Extract genes.",
        group_prompt_overrides={},
        group_rules_enabled=False,
        template_source=None,
        model_id=OPENAI_MODEL,
        model_temperature=0.1,
        model_reasoning="low",
        output_schema_key=None,
        tool_ids=["search_document"],
        name="Gene Extractor",
    )
    built = _build_catalog_agent(
        monkeypatch,
        row=row,
        runtime_kwargs={
            "document_name": "LoggedPaper.pdf",
            "hierarchy": {"sections": ["Methods"]},
        },
    )
    assert captured_log["instructions"] == built.instructions
    assert captured_log["run_developer_context"] == built.run_developer_context
    assert 'LoggedPaper.pdf' in captured_log["run_developer_context"]


@pytest.mark.parametrize("opener", [
    {"role": "user", "content": "current turn"},
    {"role": "developer", "content": "application event"},
    {"type": "compaction", "encrypted_content": "opaque"},
])
def test_latest_turn_context_precedes_in_flight_tools(opener):
    history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "reply"}]
    calls = [{"type": "function_call", "call_id": "c1"}, {"type": "function_call_output", "call_id": "c1"}]
    items = [*history, opener, *calls]
    assert inject_run_developer_context(items, "live", latest_turn=True) == [
        *history, opener, {"role": "developer", "content": "live"}, *calls,
    ]
    assert items == [*history, opener, *calls]
